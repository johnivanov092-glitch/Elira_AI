"""Bind an observed executable smoke test to the latest build of that path."""
from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from elira_common.files import sha256_file


_MAX_ARTIFACTS = 64
_ATTEMPT_ID = re.compile(r"[a-f0-9]{32}")
_SHA256 = re.compile(r"[a-f0-9]{64}")


def _canonical_exe(root: Path | None, value: object) -> str:
    if root is None or not isinstance(value, str) or not value or "\x00" in value:
        return ""
    try:
        root = root.resolve()
        path = Path(value)
        if path.suffix.casefold() != ".exe":
            return ""
        candidate = path if path.is_absolute() else root / path
        candidate = Path(os.path.normpath(candidate))
        # A symlink is not the artifact observed with lstat by run_server.
        if candidate.is_symlink():
            return ""
        path = candidate.resolve()
        return os.path.normcase(str(path)) if path.is_relative_to(root) else ""
    except (OSError, ValueError, RuntimeError):
        return ""


def _text_key(value: object) -> str:
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def _tracked_row(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    attempt, state = value.get("attempt_id"), value.get("state")
    if not isinstance(attempt, str) or not _ATTEMPT_ID.fullmatch(attempt):
        return None
    if state not in {"pending", "failed", "built"}:
        return None
    row = {"attempt_id": attempt, "state": state}
    if state == "built":
        digest, observed = value.get("sha256"), value.get("observed_at_ms")
        if (not isinstance(digest, str) or not _SHA256.fullmatch(digest)
                or type(observed) is not int or observed <= 0):
            return None
        row.update(sha256=digest, observed_at_ms=observed)
    return row


class ArtifactEvidence:
    """RunEvidence's latest successful build identity per expected executable."""

    def __init__(self, saved: dict | None = None) -> None:
        self._builds: dict[str, dict[str, Any]] = {}
        if not isinstance(saved, dict):
            return
        for path, value in list(saved.items())[:_MAX_ARTIFACTS]:
            row = _tracked_row(value)
            if isinstance(path, str) and Path(path).is_absolute() and row is not None:
                self._builds[path] = row

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {path: dict(record) for path, record in self._builds.items()}

    def observe_job(self, tool: str, args: dict, output: dict, root: Path | None) -> set[str]:
        if tool != "run_server" or output.get("kind") != "job":
            return set()
        action = args.get("action", "start")
        if action not in {"start", "logs", "stop"}:
            return set()
        receipt = output.get("artifact_receipt")
        attempt = output.get("attempt_id")
        if (not isinstance(receipt, dict) or not isinstance(attempt, str)
                or not _ATTEMPT_ID.fullmatch(attempt) or receipt.get("attempt_id") != attempt):
            return set()

        changed: set[str] = set()
        if action == "start":
            requested = args.get("expected_artifacts")
            if not isinstance(requested, list):
                return changed
            expected = receipt.get("expected_artifacts")
            if receipt.get("status") == "observed" and isinstance(receipt.get("artifacts"), list):
                expected = [item.get("path") for item in receipt["artifacts"] if isinstance(item, dict)]
            if not isinstance(expected, list):
                return changed
            requested = {_canonical_exe(root, value) for value in requested[:_MAX_ARTIFACTS]}
            for value in expected[:_MAX_ARTIFACTS]:
                path = _canonical_exe(root, value)
                if path and path in requested and self._builds.get(path, {}).get("attempt_id") != attempt:
                    if path not in self._builds and len(self._builds) >= _MAX_ARTIFACTS:
                        continue
                    self._builds[path] = {"attempt_id": attempt, "state": "pending"}
                    changed.add(path)

        state = output.get("status")
        if state not in {"completed", "failed", "cancelled", "stopped"}:
            return changed
        artifacts = receipt.get("artifacts")
        observed: dict[str, dict] = {}
        if receipt.get("status") == "observed" and isinstance(artifacts, list):
            for item in artifacts[:_MAX_ARTIFACTS]:
                if isinstance(item, dict):
                    path = _canonical_exe(root, item.get("path"))
                    if path:
                        # Duplicated paths provide no unambiguous result.
                        observed[path] = item if path not in observed else {}
        for path, current in self._builds.items():
            if current["attempt_id"] != attempt or current["state"] != "pending":
                continue
            artifact = observed.get(path, {})
            after = artifact.get("after")
            digest = after.get("sha256") if isinstance(after, dict) else None
            if (state == "completed" and type(output.get("exit_code")) is int and output["exit_code"] == 0
                    and artifact.get("status") in {"new", "changed", "unchanged"}
                    and isinstance(after, dict) and after.get("status") == "present"
                    and isinstance(digest, str) and _SHA256.fullmatch(digest)):
                current.update(state="built", sha256=digest, observed_at_ms=time.time_ns() // 1_000_000)
            else:
                current.update(state="failed")
            changed.add(path)
        return changed

    def current(self, root: Path | None, path: str, record: dict) -> bool:
        canonical = _canonical_exe(root, path)
        latest = self._builds.get(canonical, {})
        if (latest.get("state") != "built" or record.get("path") != canonical
                or record.get("attempt_id") != latest["attempt_id"]
                or record.get("sha256") != latest["sha256"]):
            return False
        try:
            executable = Path(canonical)
            before = executable.lstat()
            if not stat.S_ISREG(before.st_mode):
                return False
            digest = sha256_file(executable)
            after = executable.lstat()
            return (
                digest == latest["sha256"]
                and (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            )
        except OSError:
            return False

    def match(self, root: Path | None, path: str, action: str, visible: str, case: dict) -> dict | None:
        canonical = _canonical_exe(root, path)
        latest = self._builds.get(canonical, {})
        started = case.get("started_at_ms")
        if (latest.get("state") != "built" or type(started) is not int or started <= latest["observed_at_ms"]
                or case.get("status") != "passed" or not _text_key(action) or not _text_key(visible)):
            return None
        rows = case.get("artifact_runs")
        if not isinstance(rows, list):
            return None
        for row in rows[:_MAX_ARTIFACTS]:
            if (isinstance(row, dict) and _canonical_exe(root, row.get("path")) == canonical
                    and row.get("sha256") == latest["sha256"]
                    and type(row.get("pid")) is int and row["pid"] > 0
                    and _text_key(row.get("action")) == _text_key(action)
                    and _text_key(row.get("visible")) == _text_key(visible)):
                record = {"path": canonical, "sha256": latest["sha256"],
                          "attempt_id": latest["attempt_id"], "pid": row["pid"]}
                return record if self.current(root, path, record) else None
        return None
