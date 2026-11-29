"""Keep the native failing assertion needed to confirm a regression test."""
from __future__ import annotations

import hashlib
import re


_MAX_FAILURES = 128
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FAILURE_FIELDS = (
    "requirement_id", "criterion_sha256", "nodeid", "test_sha256", "source_sha256", "started_at_ms",
)


def _digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _case_identity(requirement_id: str, criterion: str, nodeid: str, case: dict) -> dict | None:
    name = case.get("name")
    started = case.get("started_at_ms")
    test_sha256 = case.get("test_sha256")
    if (not isinstance(name, str) or name.replace("\\", "/") != nodeid
            or not _digest(test_sha256) or type(started) is not int or not 0 < started < 2**63):
        return None
    return {
        "requirement_id": requirement_id,
        "criterion_sha256": hashlib.sha256(criterion.encode("utf-8")).hexdigest(),
        "nodeid": nodeid,
        "test_sha256": test_sha256,
        "started_at_ms": started,
    }


class RegressionEvidence:
    """Pair an assertion failure with a later pass of the unchanged, bound test."""

    def __init__(self, saved: list[dict] | None = None) -> None:
        self._failures: dict[tuple[str, str, str, str, str], dict] = {}
        if isinstance(saved, list):
            for row in saved[-_MAX_FAILURES:]:
                self._remember(row)

    @staticmethod
    def _key(row: dict) -> tuple[str, str, str, str, str]:
        return (row["requirement_id"], row["criterion_sha256"], row["nodeid"], row["test_sha256"],
                row["source_sha256"])

    def _remember(self, row: object) -> bool:
        if (not isinstance(row, dict)
                or not isinstance(row.get("requirement_id"), str)
                or not 0 < len(row["requirement_id"]) <= 100
                or not isinstance(row.get("nodeid"), str)
                or not 0 < len(row["nodeid"]) <= 512
                or not _digest(row.get("criterion_sha256")) or not _digest(row.get("test_sha256"))
                or not _digest(row.get("source_sha256"))
                or type(row.get("started_at_ms")) is not int or not 0 < row["started_at_ms"] < 2**63):
            return False
        key = self._key(row)
        previous = self._failures.get(key)
        if previous and row["started_at_ms"] <= previous["started_at_ms"]:
            return False
        self._failures.pop(key, None)
        self._failures[key] = {field: row[field] for field in _FAILURE_FIELDS}
        if len(self._failures) > _MAX_FAILURES:
            del self._failures[next(iter(self._failures))]
        return True

    def observe_failure(self, requirement_id: str, criterion: str, nodeid: str, case: dict,
                        *, source_sha256: str, exit_code: int) -> bool:
        if (type(exit_code) is not int or exit_code != 1 or case.get("status") != "failed"
                or case.get("phase") != "call" or case.get("assertion_failed") is not True):
            return False
        identity = _case_identity(requirement_id, criterion, nodeid, case)
        return identity is not None and self._remember({**identity, "source_sha256": source_sha256})

    def matching_failure(self, requirement_id: str, criterion: str, nodeid: str, case: dict,
                         *, source_sha256: str) -> dict | None:
        if case.get("status") != "passed" or not _digest(source_sha256):
            return None
        identity = _case_identity(requirement_id, criterion, nodeid, case)
        if identity is None:
            return None
        key = self._key({**identity, "source_sha256": source_sha256})
        if key in self._failures:
            return None
        failure = max(
            (row for stored_key, row in self._failures.items()
             if stored_key[:-1] == key[:-1] and row["started_at_ms"] < identity["started_at_ms"]),
            key=lambda row: row["started_at_ms"], default=None,
        )
        if failure is None:
            return None
        return dict(failure)

    def snapshot(self) -> list[dict]:
        return [dict(failure) for failure in self._failures.values()]
