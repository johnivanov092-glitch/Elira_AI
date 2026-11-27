"""Capture the status of registered test processes independently of their shell."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading

if os.name == "nt":
    import _winapi


def _windows_descendant(pid: int, owner: int) -> bool:
    """Read one process snapshot when a runner registers, never while it is idle."""
    from ._process_activity import windows_process_table

    parents = {child: parent for child, (parent, _name) in windows_process_table().items()}
    # A vanished ancestor or a recycled PID must not create a cycle.
    while pid in parents and pid != owner:
        pid = parents.pop(pid)
    return pid == owner


def _pin_windows_runner(pid: int, at_ms: int, owner: int) -> int | None:
    from ._background_jobs import process_identity

    handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 0x1000, False, pid)
    try:
        identity = process_identity(pid)
        if identity and identity.startswith("win:"):
            # Creation time is in 100ns since 1601; the receipt is in Unix ms.
            created_ms = (int(identity[4:]) - 116444736000000000) // 10000
            if created_ms <= at_ms and _windows_descendant(pid, owner):
                return handle
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    _winapi.CloseHandle(handle)
    return None


@dataclass
class _Runner:
    pid: int
    started: int
    handle: int | None = None
    reported: int | None = None


class TestExitObserver:
    """Use the real Windows exit DWORD, including fatal exits without a JS hook.

    Each invocation has its own lifecycle stream. Only runner adapters write
    into it; ordinary output and shell text cannot register a process.
    """

    def __init__(self, events_path: Path, *, owner_pid: int | None = None):
        self.events = events_path
        self.lifecycle = Path(str(events_path) + ".runners")
        self.owner = owner_pid or os.getpid()
        self.offset = 0
        self.runners: dict[int, _Runner] = {}
        self._result: tuple[int, int | None, str] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if os.name == "nt":
            self._thread = threading.Thread(target=self._observe, name="test-exit-observer", daemon=True)
            self._thread.start()

    def _observe(self) -> None:
        while not self._stop.wait(0.06):
            self._poll()

    def _register(self, pid: int, at_ms: int) -> None:
        previous = self.runners.get(pid)
        if previous is not None:
            if previous.started == at_ms:
                return
            self._collect(previous, final=True)
        runner = self.runners[pid] = _Runner(pid, at_ms)
        if os.name == "nt":
            try:
                runner.handle = _pin_windows_runner(pid, at_ms, self.owner)
                if runner.handle is not None:
                    Path(f"{self.events}.watch-{pid}").touch()
            except OSError:
                pass  # runner_exit remains usable when a handle cannot be opened

    def _accept(self, row: object) -> None:
        if not isinstance(row, dict):
            return
        pid = row.get("pid")
        if type(pid) is not int or not 0 < pid <= 0xffffffff:
            return
        if row.get("kind") == "runner_start" and type(row.get("at_ms")) is int:
            self._register(pid, row["at_ms"])
        elif row.get("kind") == "runner_exit" and pid in self.runners:
            code = row.get("exit_code")
            if type(code) is int and -0x80000000 <= code <= 0xffffffff:
                self.runners[pid].reported = code

    def _read_lifecycle(self) -> None:
        try:
            with self.lifecycle.open("rb") as stream:
                stream.seek(self.offset)
                end = os.fstat(stream.fileno()).st_size
                while self.offset < end:
                    raw = stream.readline(min(8192, end - self.offset))
                    if not raw.endswith(b"\n") and len(raw) < 8192:
                        break  # last append in progress
                    self.offset += len(raw)
                    try:
                        self._accept(json.loads(raw))
                    except (UnicodeError, ValueError, RecursionError):
                        continue
        except OSError:
            pass

    def _release(self, runner: _Runner) -> None:
        if runner.handle is not None:
            _winapi.CloseHandle(runner.handle)
            try:
                Path(f"{self.events}.watch-{runner.pid}").unlink(missing_ok=True)
            except OSError:
                pass
        self.runners.pop(runner.pid, None)

    def _collect(self, runner: _Runner, *, final: bool) -> None:
        code = runner.reported
        source = "runner" if code is not None else "unverified"
        if runner.handle is not None:
            try:
                if _winapi.WaitForSingleObject(runner.handle, 0) == _winapi.WAIT_OBJECT_0:
                    code = _winapi.GetExitCodeProcess(runner.handle)
                    source = "windows_process"
                elif not final:
                    return
                else:
                    code, source = None, "unverified"  # wrapper left a live runner
            except OSError:
                if not final:
                    return
        elif not final and code is None:
            return
        # Keep one representative outcome: a known failure dominates an
        # incomplete result, which dominates a success in a multi-run command.
        old = self._result
        if old is None or old[1] == 0 or (old[1] is None and code not in (0, None)):
            self._result = (runner.pid, code, source)
        self._release(runner)

    def _poll(self) -> None:
        self._read_lifecycle()
        for runner in list(self.runners.values()):
            self._collect(runner, final=False)

    def _join(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def finish(self, shell_code: int) -> dict:
        self._join()
        self._read_lifecycle()
        for runner in list(self.runners.values()):
            self._collect(runner, final=True)
        if self._result is None:
            return {}
        pid, code, source = self._result
        effective = code if code not in (0, None) else (shell_code or code)
        return dict(exit_code=effective, shell_exit_code=shell_code, test_exit_code=code,
                    test_exit_source=source, test_pid=pid)

    def close(self) -> None:
        self._join()
        for runner in list(self.runners.values()):
            self._release(runner)
