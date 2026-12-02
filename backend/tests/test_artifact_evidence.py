"""Focused evidence tests for actual EXE identity and observable UI."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.application.code_agent import artifact_evidence
from app.application.code_agent.artifact_evidence import ArtifactEvidence


def _build(evidence, root, path, attempt, status, digest=None):
    action = "start" if status == "running" else "logs"
    receipt = {"attempt_id": attempt, "status": "pending", "expected_artifacts": [str(path)]}
    if digest is not None:
        receipt = {
            "attempt_id": attempt,
            "status": "observed",
            "artifacts": [{"path": str(path), "status": "new",
                           "after": {"status": "present", "sha256": digest}}],
        }
    return evidence.observe_job(
        "run_server", {"action": action, "kind": "job", "expected_artifacts": [path.name]},
        {"kind": "job", "status": status, "attempt_id": attempt,
         "exit_code": None if status == "running" else (0 if status == "completed" else 9),
         "artifact_receipt": receipt}, root,
    )


def test_succeeded_exe_smoke_requires_current_build_and_expected_visible_result(tmp_path, monkeypatch):
    time = [100]
    monkeypatch.setattr(artifact_evidence.time, "time_ns", lambda: time[0] * 1_000_000)
    artifact = tmp_path / "tool.exe"
    artifact.write_bytes(b"program")
    sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
    first, rebuilt = "a" * 32, "b" * 32
    ledger = ArtifactEvidence()
    case = {"status": "passed", "started_at_ms": 101,
            "artifact_runs": [{"path": str(artifact), "sha256": sha, "pid": 125,
                               "action": "Пуск", "visible": "Готово"}]}
    assert not _build(ledger, tmp_path, artifact, first, "completed", sha)
    assert ledger.match(tmp_path, artifact.name, "Пуск", "Готово", case) is None
    assert _build(ledger, tmp_path, artifact, first, "running")
    assert _build(ledger, tmp_path, artifact, first, "completed", sha)
    recorded = ledger.match(tmp_path, artifact.name, "Пуск", "Готово", case)
    assert recorded and recorded["attempt_id"] == first and recorded["sha256"] == sha
    assert ledger.match(tmp_path, artifact.name, "Пуск", "Не готово", case) is None
    assert ledger.match(tmp_path, artifact.name, "Открыть", "Готово", case) is None
    assert ledger.match(tmp_path, artifact.name, "Пуск", "Готово", {**case, "status": "failed"}) is None
    assert ledger.match(tmp_path, artifact.name, "Пуск", "Готово",
                        {**case, "artifact_runs": []}) is None

    restored = ArtifactEvidence(ledger.snapshot())
    assert restored.current(tmp_path, artifact.name, recorded)
    time[0] += 2
    assert not _build(restored, tmp_path, artifact, first, "completed", sha)
    assert restored.match(tmp_path, artifact.name, "Пуск", "Готово", case) == recorded
    assert _build(restored, tmp_path, artifact, rebuilt, "running")
    assert not restored.current(tmp_path, artifact.name, recorded)
    assert not _build(restored, tmp_path, artifact, first, "completed", sha)
    assert _build(restored, tmp_path, artifact, rebuilt, "completed", sha)
    assert restored.match(tmp_path, artifact.name, "Пуск", "Готово", case) is None
    current = restored.match(tmp_path, artifact.name, "Пуск", "Готово", {**case, "started_at_ms": 103})
    assert current and current["attempt_id"] == rebuilt
    artifact.write_bytes(b"changed after testing")
    assert not restored.current(tmp_path, artifact.name, current)


def test_failed_build_with_artifact_bytes_cannot_satisfy_release_test(tmp_path):
    artifact = tmp_path / "tool.exe"
    artifact.write_bytes(b"old executable")
    sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
    failed = "c" * 32
    ledger = ArtifactEvidence()
    assert _build(ledger, tmp_path, artifact, failed, "running")
    assert _build(ledger, tmp_path, artifact, failed, "failed", sha)
    assert not _build(ledger, tmp_path, artifact, failed, "completed", sha)
    assert ledger.match(tmp_path, artifact.name, "Start", "Done",
                        {"status": "passed", "started_at_ms": 10**15,
                         "artifact_runs": [{"path": str(artifact), "sha256": sha, "pid": 13,
                                            "action": "Start", "visible": "Done"}]}) is None


@pytest.mark.skipif(os.name != "nt", reason="Foreground EXE actions require Windows")
@pytest.mark.parametrize("foreground,click", [(True, None), ("true", (25, 25))])
def test_foreground_input_requires_an_explicit_coordinate_action(tmp_path, foreground, click):
    from app.application.code_agent.tools.pytest_hooks._elira_exe_smoke import exe_smoke

    with pytest.raises(ValueError, match="foreground input requires an explicit client-coordinate action"):
        exe_smoke(tmp_path / "never-launch.exe", "Start", "Done", foreground=foreground, click=click)


@pytest.mark.skipif(os.name != "nt", reason="Windows UI Automation is used for an actual EXE")
# Owner 2026-12-02: the run shows a real window on his working desktop and clicks screen
# coordinates there, so it runs only on request: ELIRA_DESKTOP_UI_TESTS=1.
@pytest.mark.skipif(os.environ.get("ELIRA_DESKTOP_UI_TESTS") != "1",
                    reason="opens and clicks a real window on the desktop; set ELIRA_DESKTOP_UI_TESTS=1")
@pytest.mark.parametrize("coordinates", [False, True], ids=["named", "coordinates"])
def test_exe_smoke_invokes_an_actual_packaged_button_and_observes_new_text(tmp_path, monkeypatch, coordinates):
    import ctypes
    from ctypes import wintypes

    from app.application.code_agent.run_evidence import RunEvidence
    from app.application.code_agent.taskspec import TaskSpec, requirement_id
    from app.application.code_agent.tools import _run, _shell
    from app.core import data_files

    csc = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    session = wintypes.DWORD()
    in_user_session = ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
    if not csc.is_file() or not in_user_session or session.value == 0:
        pytest.skip("A user desktop and Windows .NET compiler are required")
    source = tmp_path / "Fixture.cs"
    source.write_text("""using System;
using System.Drawing;
using System.Windows.Forms;
public static class Fixture {
    [STAThread]
    public static void Main(string[] args) {
        using (Form form = new Form()) {
            form.Text = "Elira executable smoke fixture";
            form.Size = new Size(390, 160);
            form.StartPosition = FormStartPosition.CenterScreen;
            Label result = new Label() { Text = "Waiting", AutoSize = true, Top = 58, Left = 12 };
            Button start = new Button() { Text = "Start proof", Top = 14, Left = 12, Width = 140 };
            Button prepare = new Button() { Text = "Prepare proof", Top = 14, Left = 156, Width = 140 };
            bool ready = args.Length == 0;
            prepare.Click += delegate { ready = true; };
            start.Click += delegate { if (ready) result.Text = "Operation complete"; };
            form.Controls.Add(start);
            form.Controls.Add(prepare);
            form.Controls.Add(result);
            Application.Run(form);
        }
    }
}""", encoding="utf-8")
    template = tmp_path / "fixture-template.exe"
    compiled = subprocess.run(
        [str(csc), "/nologo", "/target:winexe", "/reference:System.Windows.Forms.dll",
         "/reference:System.Drawing.dll", f"/out:{template}", str(source)],
        capture_output=True, timeout=20,
    )
    assert compiled.returncode == 0, (compiled.stdout, compiled.stderr)

    artifact = tmp_path / "fixture.exe"
    criterion = "EXE `fixture.exe` → GUI `Start proof` → `Operation complete`"
    requirement = requirement_id(criterion)
    test_file = tmp_path / f"test_elira_requirement_{requirement.removeprefix('req-')}.py"
    options = ', args=("needs-setup",), click=(55, 25), setup_clicks=((211, 25),)' if coordinates else ""
    test_file.write_text(
        'def test_actual_release_action(elira_exe):\n'
        f'    elira_exe("fixture.exe", "Start proof", "Operation complete"{options})\n',
        encoding="utf-8",
    )
    evidence = RunEvidence(task_spec=TaskSpec(success_criteria=[criterion]), project_root=tmp_path)
    monkeypatch.setattr(data_files, "DATA_DIR", tmp_path / "job-data")
    build_command = subprocess.list2cmdline(
        [sys.executable, "-c", "import shutil; shutil.copyfile('fixture-template.exe', 'fixture.exe')"]
    )
    smoke_command = subprocess.list2cmdline([sys.executable, "-m", "pytest", "-q", test_file.name])

    def pack():
        args = {"action": "start", "kind": "job", "command": build_command, "expected_artifacts": [artifact.name]}
        started = _run.tool_run_server(tmp_path, **args)
        assert started["ok"], started["text"]
        evidence.observe_build("run_server", args, started)
        assert evidence.criteria.completion_status() == "unverified"
        deadline = time.monotonic() + 15
        args = {"action": "logs", "pid": started["pid"], "wait_seconds": 0.2}
        result = started
        while result["status"] == "running" and time.monotonic() < deadline:
            result = _run.tool_run_server(tmp_path, **args)
            evidence.observe_build("run_server", args, result)
        assert result["exit_code"] == 0 and result["status"] == "completed", result["text"]
        assert result["artifact_receipt"]["status"] == "observed"
        return result["attempt_id"], result["artifact_receipt"]["artifacts"][0]["after"]["sha256"]

    def smoke():
        result = _run.tool_run_bash(tmp_path, command=smoke_command)
        assert result["test_exit_code"] == 0, result["text"]
        case, = result["test_progress"]["pytest_cases"]
        proof, = case["artifact_runs"]
        assert proof["path"] == str(artifact.resolve())
        assert proof["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
        assert proof["action"] == "Start proof" and proof["visible"] == "Operation complete" and proof["pid"] > 0
        assert evidence.record_criterion_check("run_bash", {"command": smoke_command}, result, result["text"], True)
        assert evidence.criteria.completion_status() == "confirmed"
        return result

    run_id = "exe-evidence-release-fixture"
    token = _shell.set_current_run_id(run_id)
    try:
        first_attempt, sha = pack()
        old_test = smoke()
        rebuilt_attempt, rebuilt_sha = pack()
        assert rebuilt_sha == sha and rebuilt_attempt != first_attempt
        assert not evidence.record_criterion_check("run_bash", {"command": smoke_command},
                                                    old_test, old_test["text"], True)
        assert evidence.criteria.completion_status() == "unverified"
        smoke()
    finally:
        _run.stop_run_servers(run_id)
        _shell.reset_current_run_id(token)
