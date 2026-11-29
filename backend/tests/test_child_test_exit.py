"""A successful wrapper must not hide its registered test process's status."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

import pytest

from app.application.code_agent.run_evidence import RunEvidence
from app.application.code_agent.taskspec import TaskSpec
from app.application.code_agent.tools._test_process_exit import TestExitObserver as ExitObserver
from app.application.code_agent.tools import _background_jobs, _job_worker, _run, _shell
from app.application.code_agent.tools._test_receipt import may_run_tests, runner_env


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


def test_observer_only_wraps_potential_test_commands(tmp_path):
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
        "pytest -q", "python -m pytest -q", r'"C:\venv path\Scripts\python.exe" -m pytest -q',
        'powershell.exe -NoProfile -NonInteractive -Command "$env:NODE_ENV=\'test\'; '
        'try { $out = node C:\\SolarLab\\test\\core.test.mjs 2>&1; $code=$LASTEXITCODE; $out; '
        "Write-Host ('EXCODE=' + $code) } catch { Write-Host 'ERR' }\"",
    )
    for command in commands:
        assert may_run_tests(command, tmp_path), command
    ordinary = ("electron .", "npm run dev", "npm start", "npm run self", "npm ci", "git status",
                'pwsh -Command "Get-Process"', "node --version", "node -e \"console.log('node tests failed')\"",
                'echo "node --test"', 'echo "pytest -q"', "python -m pip show pytest", "pnpm run nonexistent")
    for command in ordinary:
        assert not may_run_tests(command, tmp_path), command


def _pytest_command(*args, mask_exit=False):
    invocation = [sys.executable, "-m", "pytest", "-q", "test_checks.py", *args]
    command = subprocess.list2cmdline(invocation) if os.name == "nt" else shlex.join(invocation)
    if mask_exit:
        command += " & exit /b 0" if os.name == "nt" else "; exit 0"
    return command


def _write_pytest_cases(tmp_path):
    (tmp_path / "test_checks.py").write_text(
        "import pytest\n\n"
        "def test_passed():\n    assert True\n\n"
        "def test_assertion():\n    assert False, 'квитанция pytest'\n\n"
        "def test_skipped():\n    pytest.skip('not configured')\n\n"
        "@pytest.fixture\ndef unavailable():\n    raise RuntimeError('fixture unavailable')\n\n"
        "def test_cannot_start(unavailable):\n    pass\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("mask_exit", [False, True])
def test_real_pytest_reports_native_outcomes_independent_of_stdout(tmp_path, mask_exit):
    _write_pytest_cases(tmp_path)
    result = _run.tool_run_bash(tmp_path, command=_pytest_command(mask_exit=mask_exit))
    assert not result["ok"], result
    assert (result["exit_code"], result["test_exit_code"], result["shell_exit_code"]) == (1, 1, 0 if mask_exit else 1), result["text"]
    progress = result["test_progress"]
    assert progress["pytest_outcomes"] == {"passed": 1, "failed": 2, "skipped": 1}
    assert progress["current_count"] == 0 and progress["completed_count"] == 4
    assertion, fixture = progress["pytest_failures"]
    assert assertion["name"] == "test_checks.py::test_assertion" and assertion["phase"] == "call"
    assert assertion["failure_file"].endswith("test_checks.py") and assertion["failure_line"] == 7
    assert "квитанция pytest" in assertion["message"] and "квитанция pytest" in result["text"]
    assert fixture["name"] == "test_checks.py::test_cannot_start" and fixture["phase"] == "setup"
    assert "fixture unavailable" in fixture["message"] and "test_cannot_start" in result["text"]


def test_real_pytest_proves_passing_child_even_with_skip(tmp_path):
    _write_pytest_cases(tmp_path)
    result = _run.tool_run_bash(tmp_path, command=_pytest_command("-k", "passed or skipped"))
    assert result["ok"] and result["test_exit_code"] == result["shell_exit_code"] == 0, result["text"]
    assert result["test_progress"]["pytest_outcomes"] == {"passed": 1, "skipped": 1}


@pytest.mark.parametrize(("args", "expected", "selected", "filtered", "finished"), [
    (["{tagged}"], "failed", 2, False, 2),
    (["{tagged}"], "confirmed", 2, False, 2),
    (["{tagged}", "-k", "good"], "unverified", 1, True, 1),
    (["{tagged}", "-m", "skipif"], "unverified", 1, True, 1),
    (["{tagged}::test_1_good"], "unverified", 1, True, 1),
    (["{tagged}", "test_other.py", "-x"], "unverified", 3, False, 2),
], ids=["failed", "passed", "keyword", "marker", "nodeid", "maxfail"])
def test_real_pytest_collection_scope_controls_module_verdict(tmp_path, args, expected, selected, filtered, finished):
    evidence = RunEvidence(task_spec=TaskSpec(goal="Проверить", success_criteria=["Импортирует TIFF"]))
    tag = evidence.criteria.items[0]["requirement_id"].removeprefix("req-")
    tagged = f"test_elira_requirement_{tag}.py"
    (tmp_path / tagged).write_text(
        "import pytest\n"
        "@pytest.mark.skipif(False, reason='selection fixture')\n"
        "def test_1_good():\n    assert True\n"
        f"def test_3_other():\n    assert {expected == 'confirmed'}\n",
        encoding="utf-8",
    )
    (tmp_path / "test_other.py").write_text("def test_2_other():\n    assert False\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n    items.sort(key=lambda item: item.name)\n",
        encoding="utf-8",
    )
    invocation = [sys.executable, "-m", "pytest", "-q", *(arg.format(tagged=tagged) for arg in args)]
    command = subprocess.list2cmdline(invocation) if os.name == "nt" else shlex.join(invocation)
    result = _run.tool_run_bash(tmp_path, command=command)
    progress = result["test_progress"]
    assert progress["pytest_collection"] == {str(result["test_pid"]): {"selected": selected, "filtered": filtered}}
    assert len(progress["pytest_cases"]) == finished
    evidence.record_criterion_check("run_bash", {"command": command}, result, result["text"], result["ok"])
    assert evidence.criteria.completion_status() == expected


def test_pytest_receipts_survive_managed_job_recovery(tmp_path, monkeypatch):
    _write_pytest_cases(tmp_path)
    state = tmp_path / "job-state"
    state.mkdir()
    monkeypatch.setattr(_background_jobs, "_state_dir", lambda: state)
    owner = "agent-pytest-receipt"
    token = _shell.set_current_run_id(owner)
    try:
        started = _run.tool_run_server(tmp_path, action="start", kind="job", command=_pytest_command())
        pid = started["pid"]
        with _run._SERVERS_LOCK:
            _run._LIVE_SERVERS.pop(pid)
        _run.recover_background_jobs()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = _run.tool_run_server(tmp_path, action="logs", pid=pid, wait_seconds=0.2)
            if result.get("status") != "running":
                break
        assert result["recovered"] and result["attempt_id"] == started["attempt_id"]
        assert result["status"] == "failed" and result["test_exit_code"] == 1
        assert result["test_progress"]["pytest_failures"][0]["name"] == "test_checks.py::test_assertion"
    finally:
        _run.stop_run_servers(owner)
        _shell.reset_current_run_id(token)


def test_pytest_environment_keeps_user_plugin_and_python_path(tmp_path):
    existing = {"PYTEST_PLUGINS": "one,two", "PYTHONPATH": str(tmp_path), "NODE_OPTIONS": "--no-warnings"}
    environment = runner_env(existing, tmp_path / "events.jsonl")
    assert environment["PYTEST_PLUGINS"].split(",") == ["one", "two", "_elira_pytest_probe"]
    assert environment["PYTHONPATH"].split(os.pathsep)[-1] == str(tmp_path)
    assert environment == runner_env(environment, tmp_path / "events.jsonl")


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
