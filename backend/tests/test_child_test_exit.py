"""A successful wrapper must not hide its registered test process's status."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from app.application.code_agent.tools._test_process_exit import TestExitObserver as ExitObserver
from app.application.code_agent.tools import _job_worker
from app.application.code_agent.tools._test_receipt import may_run_tests


def lifecycle(path, *rows):
    Path(str(path) + ".runners").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def test_unobserved_shell_and_missing_final_receipt(tmp_path):
    events = tmp_path / "events.jsonl"
    assert ExitObserver(events).finish(0) == {}
    lifecycle(events, {"kind": "runner_start", "pid": 100000001, "at_ms": 1})
    result = ExitObserver(events).finish(0)
    assert result["exit_code"] is None
    assert result["test_exit_code"] is None
    assert result["test_exit_source"] == "unverified"
    assert result["shell_exit_code"] == 0


@pytest.mark.parametrize(("codes", "shell", "expected"), [
    ([7, 0], 0, 7), ([0, 4, 9], 2, 4), ([0], 11, 11), ([0], 0, 0),
])
def test_effective_code_preserves_first_test_failure_and_wrapper_failure(tmp_path, codes, shell, expected):
    events = tmp_path / "events.jsonl"
    rows = []
    for index, code in enumerate(codes):
        pid = 100000001 + index
        rows.extend([
            {"kind": "runner_start", "pid": pid, "at_ms": 1},
            {"kind": "runner_exit", "pid": pid, "exit_code": code},
        ])
    lifecycle(events, *rows)
    result = ExitObserver(events).finish(shell)
    assert result["test_exit_code"] == next((c for c in codes if c), 0)
    assert result["test_exit_source"] == "runner"
    assert result["shell_exit_code"] == shell
    assert result["exit_code"] == expected


def test_observer_only_wraps_potential_node_test_commands(tmp_path):
    (tmp_path / "server.js").write_text("console.log('dev')", encoding="utf-8")
    (tmp_path / "smoke.mjs").write_text("import test from 'node:test'", encoding="utf-8")
    scripts = {"check": "node --test", "ci": "npm run check", "dev": "node server.js",
               "start": "electron .", "build": "node smoke.mjs", "self": "npm run self"}
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")
    commands = (
        "node --test", "node arbitrary-entry.cjs", "npm test", "npm run ci", "yarn check",
        "pnpm run ci", "npm --prefix . run check", "npm run build", "cd . && npm test",
        'pwsh -Command "node --test"', "powershell.exe -NoProfile -File wrapper.ps1",
        "bash ./smoke.sh", 'cmd /c "opaque.cmd"', "node -e \"require('node:test')\"",
        'powershell.exe -NoProfile -NonInteractive -Command "$env:NODE_ENV=\'test\'; '
        'try { $out = node C:\\SolarLab\\test\\core.test.mjs 2>&1; $code=$LASTEXITCODE; $out; '
        "Write-Host ('EXCODE=' + $code) } catch { Write-Host 'ERR' }\"",
    )
    for command in commands:
        assert may_run_tests(command, tmp_path), command
    ordinary = ("electron .", "npm run dev", "npm start", "npm run self", "npm ci", "git status",
                'pwsh -Command "Get-Process"', "node --version", "node -e \"console.log('node tests failed')\"",
                'echo "node --test"', "pnpm run nonexistent")
    for command in ordinary:
        assert not may_run_tests(command, tmp_path), command


def test_transparent_worker_job_inherits_original_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("NODE_OPTIONS", "--no-warnings")
    monkeypatch.delenv("ELIRA_TEST_EVENTS", raising=False)
    code = ("from pathlib import Path;import os;"
            "Path('seen').write_text(os.environ['NODE_OPTIONS']+' '+str(os.getenv('ELIRA_TEST_EVENTS')))")
    spec = tmp_path / "plain.json"
    spec.write_text(json.dumps({
        "job_id": "plain", "command": "python plain.py", "cwd": str(tmp_path),
        "command_argv": [sys.executable, "-c", code],
        "launch_path": str(tmp_path / "launch.json"), "result_path": str(tmp_path / "result.json"),
    }), encoding="utf-8")
    assert _job_worker.main([str(spec)]) == 0
    assert (tmp_path / "seen").read_text() == "--no-warnings None"
    assert not list(tmp_path.glob("*.tests*"))


@pytest.mark.skipif(os.name != "nt", reason="native Windows exit handle")
@pytest.mark.parametrize("reported", [False, True])
def test_windows_handle_captures_hard_exit_through_successful_powershell(tmp_path, reported):
    events = tmp_path / "test.events"
    script = tmp_path / "runner.py"
    script.write_text(
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "base=os.environ['TEST_EXIT_PROBE_EVENTS']; pid=os.getpid()\n"
        "def send(kind, **fields):\n"
        "    with open(base+'.runners','a',encoding='utf-8') as f:\n"
        "        f.write(json.dumps(dict(kind=kind,pid=pid,at_ms=time.time_ns()//1000000,**fields))+'\\n')\n"
        "send('runner_start')\n"
        "deadline=time.monotonic()+4\n"
        "while not Path(base+'.watch-'+str(pid)).exists():\n"
        "    if time.monotonic() >= deadline: sys.exit(75)\n"
        "    time.sleep(.01)\n"
        "if os.environ['TEST_EXIT_PROBE_HOOK']=='1': send('runner_exit',exit_code=0)\n"
        "os._exit(37)\n",
        encoding="utf-8",
    )
    env = dict(os.environ, TEST_EXIT_PROBE_PYTHON=sys.executable,
               TEST_EXIT_PROBE_SCRIPT=str(script), TEST_EXIT_PROBE_EVENTS=str(events),
               TEST_EXIT_PROBE_HOOK=str(int(reported)))
    observer = ExitObserver(events)
    observer.start()
    try:
        shell = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "& $env:TEST_EXIT_PROBE_PYTHON $env:TEST_EXIT_PROBE_SCRIPT; exit 0"],
            cwd=tmp_path, env=env, capture_output=True, timeout=15,
        )
        result = observer.finish(shell.returncode)
    finally:
        observer.close()
    assert result["shell_exit_code"] == 0
    assert result["test_exit_code"] == result["exit_code"] == 37
    assert result["test_exit_source"] == "windows_process"
    assert not list(tmp_path.glob("*.watch-*"))


@pytest.mark.skipif(not shutil.which("node") or os.name != "nt", reason="Node and native PowerShell fixture")
def test_durable_worker_publishes_actual_node_status_when_stdout_is_captured(tmp_path):
    test_file = tmp_path / "evidence.test.cjs"
    test_file.write_text(
        "const test = require('node:test');\n"
        "test('broken orbit', () => { throw new Error('planet mismatch') });\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "wrapper.ps1"
    wrapper.write_text("& node --test .\\evidence.test.cjs *> $null\nexit 0\n", encoding="utf-8")
    result_path = tmp_path / "result.json"
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "job_id": "masked-test", "command": "powershell -File wrapper.ps1", "cwd": str(tmp_path),
        "command_argv": ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                         "-File", str(wrapper)],
        "launch_path": str(tmp_path / "launch.json"), "result_path": str(result_path),
    }), encoding="utf-8")
    assert _job_worker.main([str(spec)]) == 1
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["shell_exit_code"] == 0
    assert result["test_exit_code"] == result["exit_code"] == 1
    assert result["test_exit_source"] == "windows_process"
    assert result["test_progress"]["first_failure"]["name"] == "broken orbit"
