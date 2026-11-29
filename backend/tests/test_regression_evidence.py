"""A regression requires the same native test before and after a source change."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from app.application.code_agent.regression_evidence import RegressionEvidence
from app.application.code_agent.tools import _run


_NODEID = "tests/test_layout.py::test_preview[narrow]"
_CRITERION = "В узком окне контур пластины виден целиком"
_REQUIREMENT = "layout"
_BASELINE = "a" * 64
_FIXED = "b" * 64
_TEST = "c" * 64


def _failed(**changes) -> dict:
    return {"name": _NODEID, "status": "failed", "phase": "call", "assertion_failed": True,
            "test_sha256": _TEST, "started_at_ms": 100, **changes}


def _passed(**changes) -> dict:
    return {"name": _NODEID, "status": "passed", "test_sha256": _TEST, "started_at_ms": 200, **changes}


@pytest.mark.parametrize(("case_changes", "exit_code"), [
    ({"phase": "setup"}, 1),
    ({"phase": "teardown"}, 1),
    ({"assertion_failed": False, "message": "AssertionError: fabricated text"}, 1),
    ({"assertion_failed": 1}, 1),
    ({"status": "xfailed"}, 1),
    ({"test_sha256": "not a digest"}, 1),
    ({"name": "tests/test_layout.py::test_preview[wide]"}, 1),
    ({}, 2),
    ({}, True),
])
def test_red_requires_bound_native_call_assertion(case_changes, exit_code):
    evidence = RegressionEvidence()
    assert not evidence.observe_failure(_REQUIREMENT, _CRITERION, _NODEID, _failed(**case_changes),
                                        source_sha256=_BASELINE, exit_code=exit_code)
    assert evidence.snapshot() == []


def test_regression_pair_survives_restore_and_requires_distinct_source_bytes():
    evidence = RegressionEvidence()
    assert evidence.observe_failure(_REQUIREMENT, _CRITERION, _NODEID, _failed(),
                                    source_sha256=_BASELINE, exit_code=1)
    evidence = RegressionEvidence(evidence.snapshot())
    assert evidence.matching_failure(_REQUIREMENT, _CRITERION, _NODEID, _passed(),
                                     source_sha256=_BASELINE) is None
    assert evidence.matching_failure(_REQUIREMENT, _CRITERION, _NODEID, _passed(test_sha256="d" * 64),
                                     source_sha256=_FIXED) is None
    changed_nodeid = _NODEID.replace("narrow", "wide")
    assert evidence.matching_failure(_REQUIREMENT, _CRITERION, changed_nodeid, _passed(name=changed_nodeid),
                                     source_sha256=_FIXED) is None
    assert evidence.matching_failure(_REQUIREMENT, "Другое требование", _NODEID, _passed(),
                                     source_sha256=_FIXED) is None
    assert evidence.matching_failure(_REQUIREMENT, _CRITERION, _NODEID, _passed(started_at_ms=100),
                                     source_sha256=_FIXED) is None
    red = evidence.matching_failure(_REQUIREMENT, _CRITERION, _NODEID, _passed(), source_sha256=_FIXED)
    assert red is not None
    assert red["source_sha256"] == _BASELINE
    assert red["test_sha256"] == _TEST


def test_observed_red_on_current_source_rejects_reuse_of_other_red():
    evidence = RegressionEvidence()
    assert evidence.observe_failure(_REQUIREMENT, _CRITERION, _NODEID, _failed(),
                                    source_sha256=_BASELINE, exit_code=1)
    assert evidence.observe_failure(_REQUIREMENT, _CRITERION, _NODEID, _failed(started_at_ms=103),
                                    source_sha256=_FIXED, exit_code=1)
    assert evidence.matching_failure(_REQUIREMENT, _CRITERION, _NODEID, _passed(),
                                     source_sha256=_BASELINE) is None
    assert evidence.matching_failure(_REQUIREMENT, _CRITERION, _NODEID, _passed(),
                                     source_sha256=_FIXED) is None


def _native_pytest(root: Path) -> dict:
    invocation = [sys.executable, "-B", "-m", "pytest", "-q", "test_preview.py"]
    command = subprocess.list2cmdline(invocation) if os.name == "nt" else shlex.join(invocation)
    return _run.tool_run_bash(root, command=command)


def test_native_assertion_and_pass_carry_the_same_test_sha256(tmp_path):
    source = tmp_path / "preview.py"
    test_file = tmp_path / "test_preview.py"
    source.write_text("def visible():\n    return False\n", encoding="utf-8")
    test_file.write_text("from preview import visible\n\ndef test_preview():\n    assert visible()\n", encoding="utf-8")
    baseline = hashlib.sha256(source.read_bytes()).hexdigest()
    test_digest = hashlib.sha256(test_file.read_bytes()).hexdigest()
    red = _native_pytest(tmp_path)
    assert red["test_exit_code"] == 1, red["text"]
    failing, = red["test_progress"]["pytest_cases"]
    assert failing["assertion_failed"] is True
    assert failing["test_sha256"] == test_digest

    evidence = RegressionEvidence()
    nodeid = failing["name"].replace("\\", "/")
    assert evidence.observe_failure(_REQUIREMENT, _CRITERION, nodeid, failing,
                                    source_sha256=baseline, exit_code=red["test_exit_code"])

    source.write_text("def visible():\n    return True\n", encoding="utf-8")
    fixed = hashlib.sha256(source.read_bytes()).hexdigest()
    green = _native_pytest(tmp_path)
    assert green["test_exit_code"] == 0, green["text"]
    passing, = green["test_progress"]["pytest_cases"]
    assert passing["test_sha256"] == test_digest
    assert "assertion_failed" not in passing
    assert evidence.matching_failure(_REQUIREMENT, _CRITERION, nodeid, passing, source_sha256=fixed)


def test_native_error_cannot_forge_assertion_by_message(tmp_path):
    test_file = tmp_path / "test_preview.py"
    test_file.write_text("def test_preview():\n    raise RuntimeError('AssertionError: false report')\n",
                         encoding="utf-8")
    output = _native_pytest(tmp_path)
    assert output["test_exit_code"] == 1, output["text"]
    case, = output["test_progress"]["pytest_cases"]
    assert case["phase"] == "call"
    assert "test_sha256" in case
    assert "assertion_failed" not in case
