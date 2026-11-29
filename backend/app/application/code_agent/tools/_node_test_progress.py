"""Observe test cases without depending on the command's stdout or exit status."""
from __future__ import annotations

import json
import re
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
_DISPLAY_PYTEST_FAILURES = 8
_MAX_PYTEST_CASES = 64
_MAX_GUI_ACTIONS = 8
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # Do not let test names/errors alter the tool's line structure or terminal.
    return "".join(c if c.isprintable() else " " for c in value[:limit]).strip()


def _gui_actions(value: Any) -> list[dict[str, str]]:
    """Accept exact GUI proof fields without truncating a caption or visible text."""
    if not isinstance(value, list) or len(value) > _MAX_GUI_ACTIONS:
        return []
    actions = []
    for row in value:
        if not isinstance(row, dict) or row.keys() != {"action", "result_kind", "result"}:
            continue
        action, kind, result = row["action"], row["result_kind"], row["result"]
        if not isinstance(action, str) or len(action) > 256 or not action.strip() or not action.isprintable():
            continue
        if kind == "canvas" and result == "canvas":
            actions.append(row)
        elif (kind == "text" and isinstance(result, str) and len(result) <= 512 and result.strip()
              and all(c.isprintable() or c in "\r\n\t" for c in result)):
            actions.append(row)
    return actions


def _atomic_checks(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > _MAX_GUI_ACTIONS:
        return []
    return [row for row in value if isinstance(row, dict)
            and row.keys() == {"kind", "table", "operation"}
            and row["kind"] == "sqlite_rollback_retry"
            and isinstance(row["table"], str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", row["table"])
            and row["operation"] in ("INSERT", "UPDATE", "DELETE")]


def _artifact_runs(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > _MAX_GUI_ACTIONS:
        return []
    return [row for row in value if isinstance(row, dict)
            and row.keys() == {"path", "sha256", "pid", "action", "visible"}
            and isinstance(row["path"], str) and 1 <= len(row["path"]) <= 1024 and row["path"].isprintable()
            and isinstance(row["sha256"], str) and _SHA256_RE.fullmatch(row["sha256"])
            and type(row["pid"]) is int and 0 < row["pid"] < 2**32
            and all(isinstance(row[field], str) and 1 <= len(row[field]) <= limit and row[field].strip()
                    and all(char.isprintable() or char in "\r\n\t" for char in row[field])
                    for field, limit in (("action", 256), ("visible", 512)))]


def read_test_progress(events_path: Path) -> dict[str, Any]:
    """Return a bounded snapshot, including overlapping cases in concurrent workers."""
    active: dict[tuple[int, int], dict[str, Any]] = {}
    last = first_failure = None
    completed_count = failed_count = 0
    pytest_outcomes: dict[str, int] = {}
    pytest_failures: list[dict[str, Any]] = []
    pytest_cases: list[dict[str, Any]] = []
    pytest_collection: dict[str, dict[str, Any]] = {}
    pytest_cases_truncated = False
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
                if type(pid) is not int or type(at) is not int or not (0 < pid < 2**63 and 0 < at < 2**63):
                    continue
                kind = event.get("kind")
                if kind == "pytest_collection":
                    selected, filtered = event.get("selected"), event.get("filtered")
                    runner = str(pid)
                    if type(selected) is int and 0 <= selected < 2**31 and type(filtered) is bool:
                        if runner in pytest_collection or len(pytest_collection) < _MAX_PYTEST_CASES:
                            pytest_collection[runner] = {"selected": selected,
                                                         "filtered": filtered or runner in pytest_collection}
                    continue
                if type(number) is not int or not 0 < number < 2**63:
                    continue
                key = (pid, number)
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
                    status = event.get("status")
                    if case["runner"] == "pytest" and status in (
                        "passed", "failed", "skipped", "xfailed", "xpassed", "unconfirmed",
                    ):
                        last["status"] = status
                        phase = event.get("phase")
                        outcome = "collection_error" if phase == "collect" else status
                        pytest_outcomes[outcome] = pytest_outcomes.get(outcome, 0) + 1
                        if status == "failed":
                            last["phase"] = _text(phase, 32)
                            last["failure_file"] = _text(event.get("failure_file"), 1024)
                            line_number = event.get("failure_line")
                            if type(line_number) is int and 0 < line_number < 2**31:
                                last["failure_line"] = line_number
                            error = error or "pytest reported a failure"
                            if len(pytest_failures) < _DISPLAY_PYTEST_FAILURES:
                                pytest_failures.append({**last, "message": error})
                        if len(pytest_cases) < _MAX_PYTEST_CASES:
                            finished = {"pid": pid, "name": case["name"], "status": status,
                                        "started_at_ms": case["started_at_ms"],
                                        "phase": _text(phase, 32), "message": error[:240]}
                            if (phase != "collect" and at >= case["started_at_ms"]
                                    and _text(event.get("name"), 512) == case["name"]):
                                for field, read in (("gui_actions", _gui_actions), ("atomic_checks", _atomic_checks),
                                                    ("artifact_runs", _artifact_runs)):
                                    proofs = read(event.get(field))
                                    if proofs:
                                        finished[field] = proofs
                                fingerprint = event.get("test_sha256")
                                if isinstance(fingerprint, str) and _SHA256_RE.fullmatch(fingerprint):
                                    finished["test_sha256"] = fingerprint
                                    if status == "failed" and phase == "call" and event.get("assertion_failed") is True:
                                        finished["assertion_failed"] = True
                            pytest_cases.append(finished)
                        else:
                            pytest_cases_truncated = True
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
    if pytest_outcomes:
        snapshot["pytest_outcomes"] = pytest_outcomes
        snapshot["pytest_failures"] = pytest_failures
        snapshot["pytest_cases"] = pytest_cases
        if pytest_collection:
            snapshot["pytest_collection"] = pytest_collection
        if pytest_cases_truncated:
            snapshot["pytest_cases_truncated"] = True
    if partial:
        snapshot["partial"] = True
    return snapshot
