"""Replayable observations from a running command, including a buffered PowerShell test."""
import json
import os
import shutil
import sys
import time

import pytest

from app.application.code_agent.tools import _background_jobs, _job_events, _run


def _line(kind, **fields):
    return (json.dumps(dict(kind=kind, pid=123, id=1, at_ms=1000, **fields)) + "\n").encode()


def test_cursor_replays_across_readers_and_handles_partial_lines(tmp_path):
    job = _job_events.CommandEvents("attempt", tmp_path / "result")
    cursor = job.snapshot()["event_cursor"]
    start = _line("test_start", name="Earth")
    job.tests.write_bytes(start[:-1])
    assert job.snapshot()["event_cursor"] == cursor
    assert job.wait(cursor, 0, lambda: False)[1]["wake_reason"] == "timeout"
    with job.tests.open("ab") as stream:
        stream.write(b"\n" + _line("test_finish", message="Moon"))
    another = _job_events.CommandEvents("attempt", tmp_path / "result")
    first = another.wait(cursor, 30, lambda: False)[1]
    assert first == job.wait(cursor, 0, lambda: True)[1]
    assert first["wake_reason"] == "test_started" and first["wake_event"]["name"] == "Earth"
    second = another.wait(first["event_cursor"], 30, lambda: True)[1]
    assert second["wake_reason"] == "test_error" and second["wake_event"]["message"] == "Moon"
    assert another.wait(second["event_cursor"], 30, lambda: True)[1]["wake_reason"] == "command_finished"
    job.tests.write_bytes(b"")
    assert another.wait(second["event_cursor"], 30, lambda: False)[1]["wake_reason"] == "resync"
    for bad in (123, "v1", cursor + "1" * 100, _job_events.CommandEvents("other", None).snapshot()["event_cursor"]):
        assert another.wait(bad, 30, lambda: False)[1]["wake_reason"] == "resync"


def test_exit_backlog_resync_and_idle_samples(monkeypatch, tmp_path):
    job = _job_events.CommandEvents("attempt", tmp_path / "result")
    activity = {"sample_seq": 3, "child_exits": []}
    comparisons = []

    def sample(path, attempt, *, after_sample=None):
        comparisons.append(after_sample)
        return dict(activity)

    monkeypatch.setattr(_job_events, "read_tree_activity", sample)
    cursor = job.snapshot()["event_cursor"]
    activity["sample_seq"] = 5
    monkeypatch.setattr(_job_events, "_MAX_WAIT_SECONDS", 0.3)
    elapsed, idle = job.wait(cursor, 600, lambda: False)
    assert 0.25 <= elapsed < 2
    assert idle["wake_reason"] == "timeout" and idle["tree_activity"]["sample_seq"] == 5
    assert comparisons[0] is None and all(value == 3 for value in comparisons[1:])
    child = {"seq": 1, "pid": 456, "at": 0.5, "name": "node", "exit_code": 9, "process_identity": "win:42"}
    activity["child_exits"] = [child]
    job.tests.write_bytes(_line("test_start", name="Earth"))
    exited = job.wait(idle["event_cursor"], 5, lambda: False)[1]
    assert exited["wake_reason"] == "process_exited" and exited["wake_event"] == child
    assert comparisons[-1] == 5
    assert job.wait(exited["event_cursor"], 5, lambda: False)[1]["wake_reason"] == "test_started"
    activity["child_exits"] = [dict(child, seq=19)]
    assert job.wait(cursor, 5, lambda: False)[1]["wake_reason"] == "resync"


def test_stderr_is_delivered_once_after_timestamped_events_and_before_exit(tmp_path):
    stderr = tmp_path / "shell.stderr"
    job = _job_events.CommandEvents("attempt", tmp_path / "result", stderr)
    cursor = job.snapshot()["event_cursor"]
    stderr.write_bytes(b"warning\n")
    job.tests.write_bytes(_line("test_start", name="Earth"))
    first = job.wait(cursor, 0, lambda: True)[1]
    assert first["wake_reason"] == "test_started"
    reading = job.wait(first["event_cursor"], 0, lambda: True)[1]
    assert reading["wake_reason"] == "stderr_output" and reading["wake_event"]["bytes_added"] == 8
    assert reading == job.wait(first["event_cursor"], 0, lambda: True)[1]
    assert job.wait(reading["event_cursor"], 0, lambda: False)[1]["wake_reason"] == "timeout"
    assert job.wait(reading["event_cursor"], 0, lambda: True)[1]["wake_reason"] == "command_finished"
    stderr.write_bytes(b"")
    assert job.wait(reading["event_cursor"], 0, lambda: False)[1]["wake_reason"] == "resync"


def test_foreground_shell_recovery_reads_stderr_and_keeps_child_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(_background_jobs, "_state_dir", lambda: tmp_path / "jobs")
    monkeypatch.setattr(_run, "_LIVE_SERVERS", {})
    monkeypatch.setattr(_run, "_SHELL_REVIEW_SECONDS", 0.1)
    script = tmp_path / "example.py"
    script.write_text(
        "from pathlib import Path\nimport sys, time\n"
        "for _ in range(100):\n"
        "    if Path('go').exists(): break\n"
        "    time.sleep(.05)\n"
        "print('example diagnostic', file=sys.stderr, flush=True)\n"
        "time.sleep(1.2)\n", encoding="utf-8",
    )
    run_id = _run._CURRENT_RUN_ID.set("stderr-recovery")
    try:
        start = _run.tool_run_bash(tmp_path, command=f'"{sys.executable}" "{script}"')
        pid = start["pid"]
        assert start["backgrounded"]
        # Discard the in-memory handle just as a new backend process would.
        with _run._SERVERS_LOCK:
            _run._LIVE_SERVERS.pop(pid)
        _run.recover_background_jobs()
        (tmp_path / "go").touch()
        result = _run.tool_run_server(tmp_path, action="logs", pid=pid,
                                      after_event=start["event_cursor"], wait_seconds=8)
        assert result["wake_reason"] == "stderr_output" and result["recovered"], result
        assert result["status"] == "running" and "example diagnostic" in result["text"]
        quick = _run.tool_run_server(tmp_path, action="logs", pid=pid,
                                     after_event=result["event_cursor"], wait_seconds=0)
        assert quick["wake_reason"] == "timeout" and quick["status"] == "running"
    finally:
        if "pid" in locals():
            _run.tool_run_server(tmp_path, action="stop", pid=pid)
        _run._CURRENT_RUN_ID.reset(run_id)


@pytest.mark.skipif(os.name != "nt" or not shutil.which("node"), reason="Windows PowerShell/Node integration")
def test_real_buffered_powershell_wakes_on_case_error_and_child_while_shell_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(_background_jobs, "_state_dir", lambda: tmp_path / "jobs")
    monkeypatch.setattr(_run, "_LIVE_SERVERS", {})
    # Emit unrelated output while the model waits; the test's native stdout
    # stays inside PowerShell's array until after Node exits.
    (tmp_path / "run.ps1").write_text(
        "param([string]$dir)\nSet-Location -LiteralPath $dir\n"
        "1..8 | ForEach-Object { Write-Output 'noise'; Start-Sleep -Milliseconds 100 }\n"
        "$capture = @(& node case.test.cjs 2>&1)\n"
        "Start-Sleep -Milliseconds 1800\nexit 0\n", encoding="utf-8",
    )
    (tmp_path / "case.test.cjs").write_text(
        "require('node:test')('Earth and Moon', async () => {\n"
        " await new Promise(resolve => setTimeout(resolve, 1600));\n"
        " throw new Error('planet-failure');\n});\n", encoding="utf-8",
    )
    started = _run.start_background_argv_job(
        tmp_path, argv=["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                        str(tmp_path / "run.ps1"), str(tmp_path)],
        display_command="powershell.exe -NoProfile -NonInteractive -File run.ps1",
    )
    assert started["status"] == "running", started
    pid = started["pid"]

    def logs(cursor, seconds=12):
        return _run.tool_run_server(tmp_path, action="logs", pid=pid, after_event=cursor, wait_seconds=seconds)

    try:
        first = logs(started["event_cursor"])
        assert first["wake_reason"] == "test_started", first
        assert first["status"] == "running" and first["wake_event"]["name"] == "Earth and Moon"
        assert "noise" in first["text"] and first["event_cursor"] in first["text"]
        runner_pid = first["wake_event"]["pid"]
        assert logs(started["event_cursor"], 0)["wake_event"] == first["wake_event"]
        failure = logs(first["event_cursor"])
        assert failure["wake_reason"] == "test_error", failure
        assert "planet-failure" in failure["wake_event"]["message"]
        exited = logs(failure["event_cursor"])
        assert exited["wake_reason"] == "process_exited", exited
        assert exited["status"] == "running" and exited["wake_event"]["pid"] == runner_pid
        assert exited["wake_event"]["exit_code"] == 1
        assert exited["tree_activity"]["window_basis"] == "after_sample"
        # Windows can report its console host exiting after Node. Each such exit
        # has its own cursor, before the terminal command observation.
        child_pids = {runner_pid}
        deadline = time.monotonic() + 12
        ended = logs(exited["event_cursor"])
        while ended["wake_reason"] == "process_exited":
            event = ended["wake_event"]
            assert event["name"].casefold() == "conhost.exe" and event["exit_code"] == 0, event
            assert event["pid"] > 0 and event["pid"] not in child_pids, event
            child_pids.add(event["pid"])
            remaining = deadline - time.monotonic()
            assert remaining > 0, ended
            ended = logs(ended["event_cursor"], remaining)
        assert ended["wake_reason"] == "command_finished" and ended["status"] == "failed", ended
        assert ended["test_pid"] == runner_pid
        assert ended["exit_code"] == ended["test_exit_code"] == 1 and ended["shell_exit_code"] == 0
        assert "Команда завершена" in ended["text"]
    finally:
        _run.tool_run_server(tmp_path, action="stop", pid=pid)
