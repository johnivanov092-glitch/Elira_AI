"""Agent-owned shell commands yield one observable process, with a real exit receipt."""
import subprocess
import sys
import time

import pytest

from app.application.code_agent.tools import _run, _shell


@pytest.fixture
def owner():
    token = _shell.set_current_run_id("shell-review-test")
    _shell.clear_run_stop_marker("shell-review-test")
    try:
        yield
    finally:
        _run.stop_run_servers("shell-review-test")
        _shell.reset_current_run_id(token)


def gated_command(tmp_path, exit_code=0):
    script = tmp_path / "slow.py"
    script.write_text(
        "import os, sys, time\nfrom pathlib import Path\n"
        "with open('starts', 'a') as f: f.write(str(os.getpid())+'\\n')\n"
        "print('stage-one', flush=True)\n"
        "print('diagnostic-line', file=sys.stderr, flush=True)\n"
        "deadline=time.monotonic()+20\n"
        "while not Path('finish').exists() and time.monotonic()<deadline: time.sleep(.02)\n"
        f"sys.exit({exit_code})\n", encoding="utf-8",
    )
    return subprocess.list2cmdline([sys.executable, str(script)])


@pytest.mark.parametrize("exit_code", [0, 7])
def test_agent_observes_same_process_until_exit(owner, tmp_path, monkeypatch, exit_code):
    monkeypatch.setattr(_run, "_SHELL_REVIEW_SECONDS", 0.3)
    command = gated_command(tmp_path, exit_code)
    yielded = _run.tool_run_bash(tmp_path, command=command)
    assert yielded["backgrounded"] and yielded["status"] == "running"
    assert yielded["exit_code"] is None
    pid = yielded["pid"]

    def inspect():
        return _run.tool_run_server(tmp_path, action="logs", pid=pid, wait_seconds=0.2)

    deadline = time.monotonic() + 10
    observed = inspect()
    while "diagnostic-line" not in observed["text"] and time.monotonic() < deadline:
        observed = inspect()
    assert observed["status"] == "running" and "stage-one" in observed["text"]
    assert "diagnostic-line" in observed["text"]
    (tmp_path / "finish").touch()
    while observed["status"] == "running" and time.monotonic() < deadline:
        observed = inspect()
    assert observed["completed_shell"] and observed["exit_code"] == exit_code
    assert observed["ok"] == (exit_code == 0)
    assert observed["job_id"] == yielded["job_id"]
    assert "STDERR:\ndiagnostic-line" in observed["text"]
    assert len((tmp_path / "starts").read_text().splitlines()) == 1


def test_quick_agent_command_has_final_output_and_no_job(owner, tmp_path):
    result = _run.tool_run_bash(tmp_path, command="echo short-output")
    assert result["ok"] and result["exit_code"] == 0
    assert "STDOUT:\nshort-output" in result["text"]
    assert not _run.tracked_background_processes("shell-review-test")

def test_stop_after_yield_preserves_cancelled_status(owner, tmp_path, monkeypatch):
    monkeypatch.setattr(_run, "_SHELL_REVIEW_SECONDS", 0.3)
    running = _run.tool_run_bash(tmp_path, command=gated_command(tmp_path))
    assert running["status"] == "running"
    _run.stop_run_servers("shell-review-test")
    observed = _run.tool_run_server(tmp_path, action="logs", pid=running["pid"])
    assert observed["status"] == "cancelled" and not observed["ok"]
    assert observed["exit_code"] is None


@pytest.mark.skipif(sys.platform != "win32", reason="Console panel uses Windows ConPTY")
@pytest.mark.parametrize("profile", ["powershell", "cmd"])
def test_terminal_yields_and_reads_same_command(owner, tmp_path, monkeypatch, profile):
    from app.application.terminal.sessions import manager

    session = manager.create(profile, tmp_path)
    try:
        monkeypatch.setattr(_run, "_SHELL_REVIEW_SECONDS", 0.3)
        gated_command(tmp_path)
        prefix = "& " if profile == "powershell" else ""
        command = f'{prefix}"{sys.executable}" slow.py'
        running = _run.tool_run_bash(tmp_path, command=command, terminal=session.id)
        assert running["status"] == "running"
        def inspect():
            return _run.tool_run_bash(tmp_path, command="", terminal=session.id)

        assert inspect()["exit_code"] is None
        (tmp_path / "finish").touch()
        deadline = time.monotonic() + 15
        observed = inspect()
        while observed.get("status") == "running" and time.monotonic() < deadline:
            time.sleep(0.1)
            observed = inspect()
        assert observed["status"] == "completed", observed
        # cmd emits a prompt marker but no exit-code marker.
        assert observed["exit_code"] == (0 if profile == "powershell" else None), observed
        assert "stage-one" in observed["text"]
        assert len((tmp_path / "starts").read_text().splitlines()) == 1
    finally:
        manager.close(session.id)


def test_running_shell_does_not_satisfy_a_test_criterion():
    from unittest.mock import Mock

    from app.application.code_agent.run_observations import _record_criterion_verdict

    criteria = Mock()
    command = {"command": "npm test"}
    pending = {"status": "running", "exit_code": None, "backgrounded": True}
    assert not _record_criterion_verdict(criteria, "run_bash", command, pending, "running", True)
    criteria.record.assert_not_called()
    terminal = {"completed_shell": True, "command": "npm test", "exit_code": 7}
    _record_criterion_verdict(criteria, "run_server", {"action": "logs"}, terminal, "failed", False)
    criteria.record.assert_called_once_with(tool_name="run_bash", args=command, ok=False,
                                            evidence="failed", meta=terminal, auto=False)


def test_short_worker_exit_before_parent_activation(owner, tmp_path, monkeypatch):
    from app.application.code_agent.tools import _background_jobs as jobs

    activate = _run.activate_job
    def activate_after_exit(prepared, *, pid):
        deadline = time.monotonic() + 8
        while not prepared["result_path"].exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert prepared["result_path"].exists()
        with monkeypatch.context() as scope:
            scope.setattr(jobs, "process_identity", lambda _: None)
            return activate(prepared, pid=pid)

    monkeypatch.setattr(_run, "activate_job", activate_after_exit)
    result = _run.tool_run_bash(tmp_path, command="echo finished")
    assert result["ok"] and result["exit_code"] == 0
    assert "STDOUT:\nfinished" in result["text"]
