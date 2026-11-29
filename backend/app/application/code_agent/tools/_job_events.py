"""Stateless, per-attempt cursors for useful events from a local command."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Callable

from ._node_test_progress import _MAX_LINE, _text
from ._process_activity import read_tree_activity
from ._test_receipt import test_events_path


_MAX_WAIT_SECONDS = 30.0
_MAX_REPLAY_BYTES = 8 * 1024 * 1024
_POLL_SECONDS = 0.25


def _test_event(line: bytes) -> tuple[str, dict] | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or not all(
        type(row.get(k)) is int and 0 < row[k] < 2**63 for k in ("pid", "id", "at_ms")
    ):
        return None
    detail = {key: row[key] for key in ("pid", "id", "at_ms")}
    if row.get("kind") == "test_start":
        name = _text(row.get("name"), 512)
        if name:
            return "test_started", {**detail, "name": name, "file": _text(row.get("file"), 1024)}
    if row.get("kind") == "test_finish":
        message = _text(row.get("message"), 1024)
        if message:
            result = {**detail, "message": message}
            for key, limit in (("name", 512), ("phase", 32), ("failure_file", 1024)):
                value = _text(row.get(key), limit)
                if value:
                    result[key] = value
            line_number = row.get("failure_line")
            if type(line_number) is int and 0 < line_number < 2**31:
                result["failure_line"] = line_number
            return "test_error", result
    return None


class CommandEvents:
    def __init__(self, attempt: str, result_path: Path | None, stderr: Path | None = None):
        self.attempt = attempt
        self.tag = hashlib.sha256(attempt.encode("utf-8")).hexdigest()[:20]
        self.result_path = result_path
        self.tests = test_events_path(result_path) if result_path else None
        self.stderr = stderr

    def _cursor(self, offset: int, seq: int, sample: int, stderr: int) -> str:
        return f"v1.{self.tag}.{offset}.{seq}.{sample}.{stderr}"

    def _stderr_size(self) -> int:
        if self.stderr is not None:
            try:
                return self.stderr.stat().st_size
            except OSError:
                pass
        return 0

    def _activity(self, sample: int | None = None) -> dict:
        if self.result_path is None:
            return {}
        return read_tree_activity(self.result_path, self.attempt, after_sample=sample)

    @staticmethod
    def _exits(activity: dict) -> list[dict]:
        exits = activity.get("child_exits")
        if not isinstance(exits, list):
            return []
        return [e for e in exits if isinstance(e, dict) and type(e.get("seq")) is int
                and e["seq"] > 0 and type(e.get("pid")) is int
                and isinstance(e.get("at"), (int, float)) and math.isfinite(e["at"])]

    def _end(self) -> int:
        if self.tests:
            try:
                with self.tests.open("rb") as stream:
                    end = stream.seek(0, 2)
                    start = max(0, end - _MAX_LINE)
                    stream.seek(start)
                    # A concurrent writer may still be finishing the last record.
                    tail = stream.read(end - start)
                    newline = tail.rfind(b"\n")
                    if newline >= 0:
                        return start + newline + 1
                    return end if start else 0  # oversized/malformed record
            except OSError:
                pass
        return 0

    def snapshot(self) -> dict:
        activity = self._activity()
        exits = self._exits(activity)
        return {"event_cursor": self._cursor(self._end(), exits[-1]["seq"] if exits else 0,
                                             activity.get("sample_seq", 0), self._stderr_size()),
                **({"tree_activity": activity} if activity else {})}

    def _next_test(self, offset: int) -> tuple[int, tuple[str, dict] | None, bool]:
        if not self.tests:
            return 0, None, bool(offset)
        try:
            with self.tests.open("rb") as stream:
                end = stream.seek(0, 2)
                if offset > end or end - offset > _MAX_REPLAY_BYTES:
                    return offset, None, True
                if offset == end:
                    return offset, None, False
                if offset:
                    stream.seek(offset - 1)
                    if stream.read(1) != b"\n":
                        return offset, None, True
                else:
                    stream.seek(0)
                while offset < end:
                    line = stream.readline(min(end - offset, _MAX_LINE + 1))
                    if not line.endswith(b"\n"):
                        if len(line) > _MAX_LINE:
                            return offset, None, True
                        break
                    offset += len(line)
                    event = _test_event(line)
                    if event:
                        return offset, event, False
        except OSError:
            return offset, None, bool(offset)
        return offset, None, False

    def wait(self, after: Any, seconds: Any, finished: Callable[[], bool]) -> tuple[float, dict]:
        started = time.monotonic()
        try:
            seconds = float(seconds or 0)
            limit = min(max(0.0, seconds), _MAX_WAIT_SECONDS) if not math.isnan(seconds) else 0.0
        except (ValueError, TypeError, OverflowError):
            limit = 0.0
        match = re.fullmatch(r"v1\.([0-9a-f]{20})" + r"\.([0-9]{1,20})" * 4, after) if (
            isinstance(after, str) and len(after) <= 108
        ) else None
        if not match or match[1] != self.tag:
            return 0.0, {**self.snapshot(), "wake_reason": "resync"}
        offset, seq, sample, stderr = map(int, match.groups()[1:])
        while True:
            activity = self._activity(sample)
            newest_sample = activity.get("sample_seq", sample)
            exits = self._exits(activity)
            test_offset, test, gap = self._next_test(offset)
            stderr_end = self._stderr_size()
            expired = exits and (seq < exits[0]["seq"] - 1 or seq > exits[-1]["seq"])
            if gap or expired or sample > newest_sample or stderr > stderr_end:
                return time.monotonic() - started, {**self.snapshot(), "wake_reason": "resync"}
            child = next((e for e in exits if e["seq"] > seq), None)
            if child and (not test or child.get("at", 0) * 1000 < test[1]["at_ms"]):
                # Leave a pending test available to the next cursor.
                if not test:
                    offset = test_offset
                info = {"event_cursor": self._cursor(offset, child["seq"], newest_sample, stderr),
                        "wake_reason": "process_exited", "wake_event": child}
            elif test:
                info = {"event_cursor": self._cursor(test_offset, seq, newest_sample, stderr),
                        "wake_reason": test[0], "wake_event": test[1]}
            elif stderr_end > stderr:
                # The capture has no timestamp per write. Group available writes
                # and deliver typed events first when both arrived between calls.
                info = {"event_cursor": self._cursor(test_offset, seq, newest_sample, stderr_end),
                        "wake_reason": "stderr_output",
                        "wake_event": {"bytes_added": stderr_end - stderr, "end_offset": stderr_end}}
            else:
                offset = test_offset
                terminal = finished()
                remaining = started + limit - time.monotonic()
                if not terminal and remaining > 0:
                    time.sleep(min(_POLL_SECONDS, remaining))
                    continue
                info = {"event_cursor": self._cursor(offset, seq, newest_sample, stderr),
                        "wake_reason": "command_finished" if terminal else "timeout"}
            if activity:
                info["tree_activity"] = activity
            return time.monotonic() - started, info
