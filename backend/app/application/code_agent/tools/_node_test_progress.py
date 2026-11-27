"""Observe test cases without depending on the command's stdout or exit status."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def node_test_env(env: dict[str, str], events_path: Path) -> dict[str, str]:
    """Preserve user Node flags and pass the probe through wrappers to their children."""
    result = dict(env)
    probe_path = Path(__file__).with_name("_node_test_probe.cjs").resolve().as_posix()
    quoted_path = probe_path.replace("\\", "\\\\").replace('"', '\\"')
    probe_option = f'--require="{quoted_path}"'
    options = result.get("NODE_OPTIONS", "")
    if probe_option not in options:
        result["NODE_OPTIONS"] = f"{probe_option} {options}".rstrip()
    result["ELIRA_TEST_EVENTS"] = str(events_path.resolve())
    return result


_MAX_SNAPSHOT = 8 * 1024 * 1024
_MAX_LINE = 16 * 1024
_MAX_ACTIVE = 256
_DISPLAY_ACTIVE = 16


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # Do not let test names/errors alter the tool's line structure or terminal.
    return "".join(c if c.isprintable() else " " for c in value[:limit]).strip()


def read_test_progress(events_path: Path) -> dict[str, Any]:
    """Return a bounded snapshot, including overlapping cases in concurrent workers."""
    active: dict[tuple[int, int], dict[str, Any]] = {}
    last = first_failure = None
    completed_count = failed_count = 0
    partial = False
    try:
        with events_path.open("rb") as stream:
            end = stream.seek(0, 2)
            start = max(0, end - _MAX_SNAPSHOT)
            stream.seek(start)
            partial = bool(start)
            discard_line = bool(start)
            while stream.tell() < end:
                line = stream.readline(min(_MAX_LINE, end - stream.tell()))
                if not line:
                    break
                if not line.endswith(b"\n"):
                    discard_line = True
                    continue
                if discard_line:
                    discard_line = False
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                pid, number, at = (event.get(k) for k in ("pid", "id", "at_ms"))
                if type(pid) is not int or type(number) is not int or type(at) is not int:
                    continue
                if not all(0 < v < 2**63 for v in (pid, number, at)):
                    continue
                key = (pid, number)
                kind = event.get("kind")
                if kind == "test_start":
                    name = _text(event.get("name"), 512)
                    if not name:
                        continue
                    if len(active) >= _MAX_ACTIVE and key not in active:
                        partial = True
                        continue
                    active[key] = {"pid": pid, "name": name, "file": _text(event.get("file"), 1024),
                                   "runner": _text(event.get("runner"), 64) or "node:test",
                                   "started_at_ms": at}
                elif kind == "test_finish":
                    case = active.pop(key, None)
                    if case is None:
                        continue
                    completed_count += 1
                    last = {**case, "finished_at_ms": at}
                    error = _text(event.get("message"), 1024)
                    if error:
                        failed_count += 1
                        if first_failure is None:
                            first_failure = {**last, "message": error}
    except OSError:
        return {}
    if not (active or last or partial):
        return {}
    snapshot = {"current_tests": list(active.values())[:_DISPLAY_ACTIVE], "current_count": len(active),
                "completed_count": completed_count, "failed_count": failed_count,
                "last_completed": last, "first_failure": first_failure}
    if partial:
        snapshot["partial"] = True
    return snapshot
