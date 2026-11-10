"""Restore an owned installed Elira window after canonical Foundation open."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import uuid

MAGIC = 'EliraDesktopActivation'
VERSION = 1
EXECUTABLE = 'src-tauri/target/release/elira-desktop.exe'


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


def bindings() -> dict[str, Path]:
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Elira\EliraFoundation',
                       0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        result = {name: Path(winreg.QueryValueEx(key, name)[0])
                  for name in ('InstallRoot', 'StateRoot', 'Published', 'Data')}
    for value in result.values():
        plain(value)
    return result


def foundation_status(paths):
    result = subprocess.run([str(paths['InstallRoot'] / 'python/python.exe'), '-I', '-S', '-B',
                             str(paths['InstallRoot'] / 'host/foundation_client.py'),
                             '--service', 'EliraFoundation', 'status'], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=8, check=False,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if result.returncode:
        raise ActivationError('Installed Foundation status is unavailable')
    try:
        status = json.loads(result.stdout)
        if not isinstance(status, dict):
            raise ValueError('Invalid status envelope')
        return status
    except ValueError as error:
        raise ActivationError('Invalid Foundation status response') from error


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


def activation_plan(paths, status, image_reader=process_image):
    active, pid = status.get('active'), status.get('ui_pid')
    if (not isinstance(active, str) or active in ('.', '..')
            or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', active)
            or status.get('running') is not True or status.get('desired_running') is not True
            or type(pid) is not int or pid <= 0):
        raise ActivationError('Foundation has no running owned UI to restore')
    root = paths['Published'] / active
    record = read_json(paths['StateRoot'] / 'records' / (active + '.json'))
    if (not isinstance(record, dict) or not isinstance(record.get('root'), str)
            or record.get('status') != 'verified' or record.get('release_id') != active
            or Path(record.get('root', '')).resolve() != root.resolve()
            or record.get('executable') != EXECUTABLE
            or not re.fullmatch(r'[a-f0-9]{64}', str(record.get('sha256', '')))):
        raise ActivationError('Owned UI does not have its exact verified Published receipt')
    marker_path = root / 'src-tauri/activation.json'
    plain(marker_path)
    if not marker_path.is_file():
        raise ActivationError('This installed release has no supported activation protocol')
    marker = read_json(marker_path, 256)
    if (not isinstance(marker, dict) or type(marker.get('version')) is not int
            or marker != {'magic': MAGIC, 'version': VERSION}):
        raise ActivationError('This installed release has no supported activation protocol')
    executable = root / EXECUTABLE
    plain(executable)
    if not executable.is_file() or image_reader(pid).resolve() != executable.resolve():
        raise ActivationError('UI PID is outside the exact active Published executable')
    plain(paths['Data'])
    if not paths['Data'].is_dir():
        raise ActivationError('Registered activation data directory is unavailable')
    return executable, pid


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


def activate(paths, status, target):
    if target not in ('main', 'helpnet'):
        raise ActivationError('Activation target must be main or helpnet')
    executable, pid = activation_plan(paths, status)
    nonce = uuid.uuid4().hex
    directory = paths['Data'] / '.activation'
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
        if child.returncode:
            raise ActivationError(f'Activation receiver unavailable (exit {child.returncode})')
        ack = validate_ack(read_json(response, 4096), nonce, target, pid, started_ms, int(time.time() * 1000))
        validated = True
        if not ack['ok']:
            raise ActivationError('The existing UI could not restore the requested window')
    finally:
        if validated:
            response.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', choices=('main', 'helpnet'), default='main')
    args = parser.parse_args()
    try:
        paths = bindings()
        activate(paths, foundation_status(paths), args.target)
    except (ActivationError, OSError, subprocess.TimeoutExpired) as error:
        print(f'Elira activation: {error}', file=sys.stderr)
        return 3
    print('Elira window restored.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
