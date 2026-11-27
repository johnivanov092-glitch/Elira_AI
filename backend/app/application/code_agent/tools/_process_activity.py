"""Passive, bounded samples of a durable command's local process tree."""
from __future__ import annotations

from collections import defaultdict, deque
import ctypes
from dataclasses import dataclass
from functools import cache
import json
import math
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, TypeGuard

_SAMPLE_S = 1.0
_WINDOW_S = 30.0
_TICKS_PER_S = 10_000_000
_UNIX_EPOCH = 116444736000000000
_MAX_OPEN = 256


def activity_path(result_path: Path) -> Path:
    return Path(f"{result_path}.activity.json")


def _nonnegative(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1e19 and math.isfinite(value)


def _process_row(row: Any) -> bool:
    return (isinstance(row, dict) and type(row.get("pid")) is int and 0 < row["pid"] <= 0xffffffff
            and isinstance(row.get("name"), str) and 0 < len(row["name"]) <= 260
            and row["name"].isprintable())


def _valid_activity(row: Any) -> TypeGuard[dict[str, Any]]:
    if not isinstance(row, dict):
        return False
    if type(row.get("sample_seq")) is not int or row["sample_seq"] < 1:
        return False
    if not all(_nonnegative(row.get(key)) for key in ("sampled_at", "window_s")):
        return False
    if row.get("coverage") not in ("sampled", "partial", "unavailable"):
        return False
    if row.get("observed_cpu_s") is None:
        if row["coverage"] != "unavailable":
            return False
    elif not _nonnegative(row["observed_cpu_s"]):
        return False
    size = row["output_bytes_delta"]
    if size is not None and (type(size) is not int or size < 0):
        return False
    top, exits = row["top_processes"], row["child_exits"]
    if not isinstance(top, list) or len(top) > 5 or not isinstance(exits, list) or len(exits) > 16:
        return False
    if not all(_process_row(p) and _nonnegative(p.get("cpu_s")) for p in top):
        return False
    previous = 0
    for p in exits:
        if not _process_row(p) or type(p.get("seq")) is not int or p["seq"] <= previous:
            return False
        identity, code = p.get("process_identity"), p["exit_code"]
        if not isinstance(identity, str) or not identity.startswith("win:") or not identity[4:].isascii() or not identity[4:].isdecimal():
            return False
        if not _nonnegative(p.get("at")) or (code is not None and (type(code) is not int or not 0 <= code <= 0xffffffff)):
            return False
        previous = p["seq"]
    return True


def _cursor_window(activity: dict, spans: list, after: int) -> dict:
    """Summarize complete sample intervals newer than the caller's receipt."""
    result = dict(activity, window_basis="expired")
    count = activity["sample_seq"] - after
    if not 0 <= count <= len(spans):
        return result
    selected = spans[-count:] if count else []
    # CPU/output availability for a zero-length interval is inherited from
    # the latest measurement. Zero new samples means zero measured change.
    coverage = {s["coverage"] for s in selected} or {spans[-1]["coverage"]}
    cpu_known = coverage != {"unavailable"}
    output_known = all(s["output"] is not None for s in selected or spans[-1:])
    ticks = sum(s["cpu"] for s in selected)
    top = []
    for i, proc in enumerate(activity["top_processes"]):
        process_ticks = sum(span["by_top"][i] for span in selected)
        if process_ticks:
            top.append({**proc, "cpu_s": round(process_ticks / _TICKS_PER_S, 3)})
    top.sort(key=lambda p: -p["cpu_s"])
    return {
        **activity, "window_basis": "after_sample", "window_s": round(sum(s["duration"] for s in selected), 2),
        "observed_cpu_s": round(ticks / _TICKS_PER_S, 3) if cpu_known else None,
        "output_bytes_delta": sum(s["output"] for s in selected) if output_known else None,
        "top_processes": top, "top_processes_complete": sum(sum(s["by_top"]) for s in selected) == ticks,
        "coverage": next(iter(coverage)) if len(coverage) == 1 else "partial",
    }


def _valid_spans(spans: Any, activity: dict) -> bool:
    if not isinstance(spans, list) or not 1 <= len(spans) <= min(64, activity["sample_seq"]):
        return False
    for span in spans:
        if not isinstance(span, dict) or not _nonnegative(span.get("duration")):
            return False
        if span.get("coverage") not in ("sampled", "partial", "unavailable"):
            return False
        cpu, output, by_top = span["cpu"], span["output"], span["by_top"]
        if type(cpu) is not int or not 0 <= cpu <= 10**20:
            return False
        if output is not None and (type(output) is not int or not 0 <= output <= 2**63):
            return False
        if not isinstance(by_top, list) or len(by_top) != len(activity["top_processes"]):
            return False
        if not all(type(n) is int and 0 <= n <= cpu for n in by_top) or sum(by_top) > cpu:
            return False
    return True


def read_tree_activity(result_path: Path, job_id: str, *, after_sample: int | None = None) -> dict[str, Any]:
    try:
        with activity_path(result_path).open("rb") as stream:
            raw = stream.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return {}
        payload = json.loads(raw)
        if isinstance(payload, dict) and payload.get("job_id") == job_id:
            activity = payload.get("tree_activity")
            if _valid_activity(activity):
                if "spans" in payload and not _valid_spans(payload["spans"], activity):
                    return {}
                if type(after_sample) is int and after_sample >= 0:
                    if "spans" not in payload:
                        return dict(activity, window_basis="expired")
                    return _cursor_window(activity, payload["spans"], after_sample)
                return activity
    except (OSError, UnicodeError, KeyError, ValueError, RecursionError):
        pass
    return {}


def _log_size(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        size = path.stat().st_size
        stderr = path.with_suffix(".stderr")
        if stderr != path:
            try:
                size += stderr.stat().st_size
            except FileNotFoundError:
                pass  # Ordinary jobs already merge stderr into the main log.
        return size
    except OSError:
        return None


def activity_baseline(log: Path | None) -> tuple[float, int, int | None]:
    return time.monotonic(), time.time_ns() // 100 + _UNIX_EPOCH, _log_size(log)


@cache
def _windows_api():
    from ctypes import wintypes as win

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", win.DWORD), ("usage", win.DWORD), ("pid", win.DWORD),
            ("heap", ctypes.c_size_t), ("module", win.DWORD), ("threads", win.DWORD),
            ("parent", win.DWORD), ("priority", win.LONG), ("flags", win.DWORD),
            ("exe", win.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [win.DWORD, win.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = win.HANDLE
    for fn in (kernel.Process32FirstW, kernel.Process32NextW):
        fn.argtypes = [win.HANDLE, ctypes.POINTER(Entry)]
        fn.restype = win.BOOL
    kernel.GetProcessTimes.argtypes = [win.HANDLE, *([ctypes.POINTER(ctypes.c_uint64)] * 4)]
    kernel.GetProcessTimes.restype = win.BOOL
    return kernel, Entry


def windows_process_table() -> dict[int, tuple[int, str]]:
    """Use one Toolhelp snapshot; never open unrelated processes."""
    import _winapi

    kernel, entry_type = _windows_api()
    handle = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = entry_type()
        entry.size = ctypes.sizeof(entry)
        more = kernel.Process32FirstW(handle, ctypes.byref(entry))
        rows = {}
        while more:
            rows[entry.pid] = (entry.parent, entry.exe)
            more = kernel.Process32NextW(handle, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
        return rows
    finally:
        _winapi.CloseHandle(handle)


def _times(handle: int) -> tuple[int, int, int]:
    created, exited, kernel, user = (ctypes.c_uint64() for _ in range(4))
    api, _ = _windows_api()
    if not api.GetProcessTimes(handle, *(ctypes.byref(t) for t in (created, exited, kernel, user))):
        raise ctypes.WinError(ctypes.get_last_error())
    return created.value, exited.value, kernel.value + user.value


@dataclass
class _Process:
    handle: int
    name: str
    created: int
    cpu: int | None = 0


class _WindowsTree:
    def __init__(self, child: subprocess.Popen):
        self.root = child.pid
        handle = int(getattr(child, "_handle"))  # Windows Popen pins the process until wait finishes.
        self.live = {child.pid: _Process(handle, f"PID {child.pid}", _times(handle)[0])}
        self.finished: dict[int, int] = {}
        self.exit_seq = 0
        self.exits = deque(maxlen=16)

    def sample(self, since: int):
        import _winapi

        # A PID captured by Toolhelp must not designate a younger replacement
        # when we open it. Held handles prevent reuse for known tree members.
        cutoff = time.time_ns() // 100 + _UNIX_EPOCH
        partial = False
        try:
            table = windows_process_table()
        except OSError:
            table, partial = {}, True
        if self.root in table:
            self.live[self.root].name = table[self.root][1]
        self.finished = {pid: created for pid, created in self.finished.items() if pid in table}
        children = defaultdict(list)
        for pid, (parent, name) in table.items():
            children[parent].append((pid, name))
        deltas = {}
        observed = False
        pending = list(self.live)
        while pending:
            pid = pending.pop()
            process = self.live[pid]
            try:
                _, exited, cpu = _times(process.handle)
            except OSError:
                partial = True
                process.cpu = None
                continue
            observed = True
            if process.cpu is None:
                partial = True  # No baseline: older CPU cannot be charged to this interval.
            else:
                deltas[pid, process.created, process.name] = max(0, cpu - process.cpu)
            process.cpu = cpu
            for child_pid, name in children.get(pid, ()):
                if child_pid in self.live:
                    continue
                if len(self.live) >= _MAX_OPEN:
                    partial = True
                    break
                try:
                    handle = _winapi.OpenProcess(0x1000 | _winapi.SYNCHRONIZE, False, child_pid)
                    try:
                        created, _, child_cpu = _times(handle)
                        if self.finished.get(child_pid) == created:
                            continue
                        if not (process.created <= created <= (exited or cutoff) and created <= cutoff):
                            continue
                        # An older process first seen after a missed sample has
                        # an unknown starting counter for this interval.
                        first_cpu = 0 if created >= since else child_cpu
                        partial |= created < since
                        self.live[child_pid] = _Process(handle, name, created, first_cpu)
                        handle = None  # ownership transferred
                        pending.append(child_pid)
                    finally:
                        if handle is not None:
                            _winapi.CloseHandle(handle)
                except OSError:
                    partial = True
            if exited and pid != self.root:
                try:
                    if _winapi.WaitForSingleObject(process.handle, 0) != _winapi.WAIT_OBJECT_0:
                        continue
                    code = _winapi.GetExitCodeProcess(process.handle)
                except OSError:
                    code = None
                self.exit_seq += 1
                self.exits.append({
                    "seq": self.exit_seq, "pid": pid, "process_identity": f"win:{process.created}",
                    "name": process.name, "exit_code": code, "at": (exited - _UNIX_EPOCH) / _TICKS_PER_S,
                })
                _winapi.CloseHandle(process.handle)
                self.finished[pid] = process.created
                del self.live[pid]
        coverage = ("partial" if partial else "sampled") if observed else "unavailable"
        return deltas, coverage

    def close(self):
        import _winapi

        for pid, process in self.live.items():
            if pid != self.root:
                _winapi.CloseHandle(process.handle)
        self.live.clear()


@dataclass
class _Interval:
    start: float
    end: float
    output: int | None
    deltas: dict[tuple[int, int, str], int]
    coverage: str


class _Window:
    def __init__(self, start: float, output: int | None):
        self.at, self.output = start, output
        self.intervals: deque[_Interval] = deque(maxlen=64)
        self.top_keys = []
        self.seq = 0

    def add(self, at, size, deltas, coverage, exits):
        output = size - self.output if self.output is not None and size is not None and size >= self.output else None
        self.intervals.append(_Interval(self.at, at, output, deltas, coverage))
        self.at, self.output = at, size
        while len(self.intervals) > 1 and self.intervals[0].end <= at - _WINDOW_S:
            self.intervals.popleft()
        cpu = defaultdict(int)
        bytes_out = 0
        coverage_set = set()
        for span in self.intervals:
            coverage_set.add(span.coverage)
            for key, delta in span.deltas.items():
                cpu[key] += delta
            if span.output is None:
                bytes_out = None
            elif bytes_out is not None:
                bytes_out += span.output
        observed = coverage_set != {"unavailable"}
        self.seq += 1
        self.top_keys = sorted(cpu, key=cpu.__getitem__, reverse=True)[:5]
        return {
            "sample_seq": self.seq, "sampled_at": time.time(),
            "window_basis": "rolling", "top_processes_complete": len(cpu) <= 5,
            "window_s": round(at - self.intervals[0].start, 2),
            "observed_cpu_s": round(sum(cpu.values()) / _TICKS_PER_S, 3) if observed else None,
            "output_bytes_delta": bytes_out,
            "top_processes": [
                {"pid": key[0], "name": key[2], "cpu_s": round(cpu[key] / _TICKS_PER_S, 3)}
                for key in self.top_keys
            ],
            "coverage": next(iter(coverage_set)) if len(coverage_set) == 1 else "partial",
            "child_exits": list(exits),
        }

    def spans(self) -> list[dict]:
        # Keep all CPU in the total, and the window's top five identities for
        # breakouts. Size is bounded even for builds spawning many processes.
        return [{
            "duration": span.end - span.start, "coverage": span.coverage, "cpu": sum(span.deltas.values()),
            "output": span.output, "by_top": [span.deltas.get(key, 0) for key in self.top_keys],
        } for span in self.intervals]


def wait_with_tree_activity(
    child: subprocess.Popen, result_path: Path, job_id: str, log: Path | None,
    baseline: tuple[float, int, int | None], write_json: Callable[[Path, dict], None],
) -> int:
    """Return the shell's wait status. Telemetry can never cancel or fail the job."""
    try:
        return child.wait(timeout=_SAMPLE_S)
    except subprocess.TimeoutExpired:
        pass
    start, since, output = baseline
    window = _Window(start, output)
    tree = None
    if os.name == "nt":
        try:
            tree = _WindowsTree(child)
        except OSError:
            pass
    try:
        while True:
            finished = child.poll() is not None
            next_since = time.time_ns() // 100 + _UNIX_EPOCH
            deltas, coverage = tree.sample(since) if tree else ({}, "unavailable")
            payload = window.add(time.monotonic(), _log_size(log), deltas, coverage, tree.exits if tree else ())
            try:
                write_json(activity_path(result_path), {"job_id": job_id, "tree_activity": payload, "spans": window.spans()})
            except OSError:
                pass  # An inaccessible sidecar does not affect the job's exit status.
            if finished:
                return child.returncode
            since = next_since
            try:
                child.wait(timeout=_SAMPLE_S)
            except subprocess.TimeoutExpired:
                pass
    finally:
        if tree is not None:
            tree.close()
