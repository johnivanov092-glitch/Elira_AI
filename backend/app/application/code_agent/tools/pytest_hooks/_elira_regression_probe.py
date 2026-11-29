"""Record the actual assertion type and test source for an observed pytest case."""
from __future__ import annotations

import hashlib
from pathlib import Path


_MAX_TEST_BYTES = 2 * 1024 * 1024


def test_source_sha256(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            source = stream.read(_MAX_TEST_BYTES + 1)
    except (OSError, ValueError):
        return ""
    if len(source) > _MAX_TEST_BYTES:
        return ""
    return hashlib.sha256(source).hexdigest()


def native_case_fields(item, call) -> dict:
    """Compare before/after test bytes and identify a pytest call-phase assertion."""
    if call.when != "call":
        return {}
    fingerprint = getattr(item, "_elira_test_sha256", "")
    if not fingerprint or fingerprint != test_source_sha256(item.path):
        return {}
    fields = {"test_sha256": fingerprint}
    if call.excinfo is not None and call.excinfo.errisinstance(AssertionError):
        fields["assertion_failed"] = True
    return fields
