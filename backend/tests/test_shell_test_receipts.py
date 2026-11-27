"""The shell-level result presented to the agent must survive a masking wrapper."""
import shutil
import sys
import time

import pytest

from app.application.code_agent.tools import _run, _shell


pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not shutil.which("node"), reason="Windows Node/PowerShell integration"
)


def write_case(root):
    (root / "case.test.cjs").write_text(
        "const test = require('node:test');\n"
        "const fs = require('node:fs');\n"
        "test('warmup', () => {});\n"
        "test('gate', async () => {\n"
        "  const deadline = Date.now() + 12000;\n"
        "  while (!fs.existsSync('release') && Date.now() < deadline)\n"
        "    await new Promise(resolve => setTimeout(resolve, 25));\n"
        "  throw new Error('expected failure');\n"
        "});\n", encoding="utf-8",
    )
    (root / "invoke.ps1").write_text(
        "$captured = & node case.test.cjs 2>&1\nWrite-Output 'wrapper done'\nexit 0\n",
        encoding="utf-8",
    )
    return r"powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\invoke.ps1"


def test_standalone_shell_reports_masked_exit(tmp_path):
    command = write_case(tmp_path)
    (tmp_path / "release").touch()
    result = _run.tool_run_bash(tmp_path, command=command)
    assert result["ok"] is False
    assert (result["exit_code"], result["test_exit_code"], result["shell_exit_code"]) == (1, 1, 0)
    assert "wrapper done" in result["text"]


def test_background_receipt_survives_handle_recovery(tmp_path):
    command = write_case(tmp_path)
    owner = "receipt-recovery"
    token = _shell.set_current_run_id(owner)
    try:
        job = _run.tool_run_server(tmp_path, action="start", command=command, kind="job")
        pid = job["pid"]
        for _ in range(50):
            result = _run.tool_run_server(tmp_path, action="logs", pid=pid, wait_seconds=0.1)
            tests = result.get("test_progress", {}).get("current_tests", [])
            if any(test["name"] == "gate" for test in tests):
                break
        assert result["test_progress"]["last_completed"]["name"] == "warmup"
        assert "Выполняется тест: gate" in result["text"]
        with _run._SERVERS_LOCK:
            _run._LIVE_SERVERS.pop(pid)
        _run.recover_background_jobs()
        (tmp_path / "release").touch()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = _run.tool_run_server(tmp_path, action="logs", pid=pid, wait_seconds=0.2)
            if result["status"] != "running":
                break
        assert result["recovered"] and result["status"] == "failed"
        assert result["test_exit_code"] == result["exit_code"] == 1
        assert result["shell_exit_code"] == 0
        assert result["test_progress"]["first_failure"]["name"] == "gate"
    finally:
        (tmp_path / "release").touch()
        _run.stop_run_servers(owner)
        _shell.reset_current_run_id(token)
