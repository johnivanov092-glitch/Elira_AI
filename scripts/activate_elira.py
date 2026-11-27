"""Restore the desktop in this checkout, or launch the built app without a console."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
import uuid

MAGIC = 'EliraDesktopActivation'
VERSION = 1
NO_RECEIVER = 3


class ActivationError(RuntimeError):
    pass


def plain(path: Path) -> None:
    if not path.is_absolute() or str(path).startswith('\\\\'):
        raise ActivationError('Activation requires a local absolute path')
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ActivationError('Activation path contains a link/reparse point')


def read_json(path: Path, limit: int = 65536):
    plain(path)
    if not path.is_file() or path.stat().st_size > limit:
        raise ActivationError('Activation metadata is missing or too large')
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (ValueError, OSError) as error:
        raise ActivationError('Activation metadata cannot be read') from error


def process_image(pid: int) -> Path:
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ActivationError('Owned UI process cannot be inspected')
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            raise ActivationError('Owned UI executable cannot be inspected')
        return Path(buffer.value)
    finally:
        kernel.CloseHandle(handle)


def validate_ack(ack, nonce, target, pid, started_ms, now_ms):
    expected = {'magic', 'version', 'nonce', 'target', 'ui_pid', 'created_unix_ms', 'ok', 'error'}
    if (not isinstance(ack, dict) or set(ack) != expected or ack['magic'] != MAGIC
            or type(ack['version']) is not int or ack['version'] != VERSION
            or ack['nonce'] != nonce or ack['target'] != target or ack['ui_pid'] != pid
            or type(ack['ui_pid']) is not int or type(ack['ok']) is not bool
            or type(ack['created_unix_ms']) is not int
            or not started_ms - 1000 <= ack['created_unix_ms'] <= now_ms + 1000
            or not 0 <= now_ms - ack['created_unix_ms'] <= 10000):
        raise ActivationError('Activation acknowledgement is stale or belongs to another UI/request')
    return ack


def activate(executable: Path, data: Path, target: str) -> bool:
    if target not in ('main', 'helpnet'):
        raise ActivationError('Activation target must be main or helpnet')
    plain(executable)
    if not executable.is_file():
        return False
    nonce = uuid.uuid4().hex
    directory = data / '.activation'
    plain(directory)
    directory.mkdir(exist_ok=True)
    plain(directory)
    response = directory / (nonce + '.json')
    if response.exists():
        raise ActivationError('Activation nonce response already exists')
    started_ms = int(time.time() * 1000)
    validated = False
    try:
        # This is our new headless child only. subprocess.run times out/kills its
        # own child; it never discovers or terminates the existing UI process.
        child = subprocess.run([str(executable), '--activate-only', '--target', target, '--nonce', nonce],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               timeout=10, check=False,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        if child.returncode == NO_RECEIVER:
            return False
        if child.returncode:
            raise ActivationError(f'Activation receiver unavailable (exit {child.returncode})')
        ack = read_json(response, 4096)
        pid = ack.get('ui_pid') if isinstance(ack, dict) else None
        if type(pid) is not int or pid <= 0 or process_image(pid).resolve() != executable.resolve():
            raise ActivationError('Activation response did not come from this checkout')
        ack = validate_ack(ack, nonce, target, pid, started_ms, int(time.time() * 1000))
        validated = True
        if not ack['ok']:
            raise ActivationError('The existing UI could not restore the requested window')
        return True
    finally:
        if validated:
            response.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', choices=('main', 'helpnet'), default='main')
    parser.add_argument('--start', action='store_true', help='Launch the built desktop after a cold build')
    args = parser.parse_args()
    try:
        checkout = Path(__file__).resolve().parents[1]
        target_dir = Path(os.environ.get('CARGO_TARGET_DIR') or checkout / 'src-tauri/target').absolute()
        executable = target_dir / 'debug/elira-desktop.exe'
        data = Path(os.environ.get('ELIRA_DATA_DIR') or checkout / 'data').absolute()
        if args.start:
            plain(executable)
            log_path = data / 'desktop.log'
            plain(log_path)
            data.mkdir(parents=True, exist_ok=True)
            with log_path.open('ab') as log:
                subprocess.Popen(
                    [str(executable)], cwd=checkout,
                    env={**os.environ, 'ELIRA_START_WINDOW': args.target},
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                )
            return 0
        if not activate(executable, data, args.target):
            return NO_RECEIVER
    except (ActivationError, OSError, subprocess.TimeoutExpired) as error:
        print(f'Elira launcher: {error}', file=sys.stderr)
        return 1
    print('Elira window restored.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
