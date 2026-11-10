"""Shared skill children inherit PC context without changing operator state."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest

from app.application.agent_kernel.runtime_context import bind_runtime_context
from app.application.code_agent.tools import _background_jobs, _run


_CONTEXT_ENV = (
    "ELIRA_DATA_DIR", "ELIRA_HELPNET_DEVICE", "ELIRA_SHARED_SKILLS_ROOT",
    "ELIRA_AGENT_RUNS_DIR", "ELIRA_SKILLS_ROOT", "HELPNET_TEST_CREDENTIAL",
)


def _context(tmp_path: Path, device: str = "client-" + "a" * 24) -> dict[str, str]:
    workspace = tmp_path / device
    return {
        "helpnet_device": device,
        "helpnet_data_dir": str(workspace / "context-data"),
        "helpnet_workspace": str(workspace),
        "helpnet_shared_skills": str(tmp_path / "shared-skills"),
    }


def test_ordinary_child_environment_preserves_existing_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("ELIRA_DATA_DIR", str(tmp_path / "operator-data"))
    monkeypatch.setenv("ELIRA_SKILLS_ROOT", str(tmp_path / "shared-engines"))
    monkeypatch.setenv("HELPNET_TEST_CREDENTIAL", "fixture-credential")
    monkeypatch.delenv("ELIRA_HELPNET_DEVICE", raising=False)
    before = dict(os.environ)
    with bind_runtime_context({}):
        environment = _run._agent_child_env({"PYTHONPATH": "fixture-path"})
    assert environment["ELIRA_DATA_DIR"] == before["ELIRA_DATA_DIR"]
    assert environment["ELIRA_SKILLS_ROOT"] == before["ELIRA_SKILLS_ROOT"]
    assert environment["HELPNET_TEST_CREDENTIAL"] == "fixture-credential"
    assert environment["PYTHONPATH"] == "fixture-path"
    assert "ELIRA_HELPNET_DEVICE" not in environment
    assert dict(os.environ) == before


def test_helpnet_children_route_separate_state_and_keep_shared_engines(monkeypatch, tmp_path):
    monkeypatch.setenv("ELIRA_DATA_DIR", str(tmp_path / "operator-data"))
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "operator-runs"))
    monkeypatch.setenv("ELIRA_SKILLS_ROOT", str(tmp_path / "shared-engines"))
    monkeypatch.setenv("HELPNET_TEST_CREDENTIAL", "fixture-credential")
    before = dict(os.environ)
    first = _context(tmp_path)
    second = _context(tmp_path, "client-" + "b" * 24)
    for context in (first, second):
        with bind_runtime_context(context):
            environment = _run._agent_child_env({"ELIRA_DATA_DIR": "stale-data"})
        assert environment["ELIRA_DATA_DIR"] == context["helpnet_data_dir"]
        assert environment["ELIRA_HELPNET_DEVICE"] == context["helpnet_device"]
        assert environment["ELIRA_SHARED_SKILLS_ROOT"] == context["helpnet_shared_skills"]
        assert environment["ELIRA_AGENT_RUNS_DIR"] == str(Path(context["helpnet_data_dir"]) / "agent-runs")
        assert environment["ELIRA_SKILLS_ROOT"] == before["ELIRA_SKILLS_ROOT"]
        assert environment["HELPNET_TEST_CREDENTIAL"] == "fixture-credential"
        assert dict(os.environ) == before
    with bind_runtime_context({"helpnet_device": first["helpnet_device"]}):
        with pytest.raises(ValueError, match="Incomplete Helpnet child context"):
            _run._agent_child_env()


def test_durable_job_keeps_helpnet_context_after_dispatch_returns(monkeypatch, tmp_path):
    monkeypatch.setattr(_background_jobs, "_state_dir", lambda: tmp_path / "jobs")
    monkeypatch.setattr(_run, "data_subdir", lambda name: tmp_path / "runtime" / name)
    monkeypatch.setenv("HELPNET_TEST_CREDENTIAL", "fixture-credential")
    before = dict(os.environ)
    context = _context(tmp_path)
    workspace = Path(context["helpnet_workspace"])
    workspace.mkdir()
    output = workspace / "child-environment.json"
    script = (
        "import json,os,sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(json.dumps({k:os.environ.get(k) for k in sys.argv[2:]}),encoding='utf-8')"
    )
    with bind_runtime_context(context):
        started = _run.start_background_argv_job(
            workspace, argv=[sys.executable, "-c", script, str(output), *_CONTEXT_ENV],
            display_command="capture test child context",
        )
    assert started["ok"], started
    pid = int(started["pid"])
    try:
        observed = _run.tool_run_server(workspace, action="logs", kind="job", pid=pid, wait_seconds=5)
        assert output.is_file(), observed
        environment = json.loads(output.read_text(encoding="utf-8"))
        assert environment["ELIRA_DATA_DIR"] == context["helpnet_data_dir"]
        assert environment["ELIRA_HELPNET_DEVICE"] == context["helpnet_device"]
        assert environment["ELIRA_SHARED_SKILLS_ROOT"] == context["helpnet_shared_skills"]
        assert environment["ELIRA_AGENT_RUNS_DIR"] == str(Path(context["helpnet_data_dir"]) / "agent-runs")
        assert environment["ELIRA_SKILLS_ROOT"] == before["ELIRA_SKILLS_ROOT"]
        assert environment["HELPNET_TEST_CREDENTIAL"] == "fixture-credential"
        assert dict(os.environ) == before
    finally:
        _run.tool_run_server(workspace, action="stop", kind="job", pid=pid)
