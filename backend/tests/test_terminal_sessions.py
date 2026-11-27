"""Shell tabs of the console panel on a real pseudo-console (John 2026-10-12: Elira has full control)."""
from __future__ import annotations

import os
import shutil
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="ConPTY terminal tabs are Windows-only")

from app.application.terminal.sessions import TerminalManager, profiles  # noqa: E402


@pytest.fixture
def manager(tmp_path):
    owner = TerminalManager()
    yield owner
    owner.close_all()


def test_powershell_command_output_and_exit_code_come_back_clean(manager, tmp_path):
    session = manager.create("powershell", tmp_path)
    first = session.run("echo 'Привет, терминал'")
    assert first == {"ok": True, "text": "Привет, терминал", "exit_code": 0}
    failed = session.run("Get-Item C:\\definitely-not-here")
    assert failed["ok"] is False and failed["exit_code"] == 1 and "definitely-not-here" in failed["text"]
    long = session.run("Write-Output ('x' * 10); " + "echo " + "'" + "долгая команда " * 12 + "'")
    assert long["text"].splitlines()[0] == "xxxxxxxxxx"  # the wrapped echo is not part of the output
    assert "Привет, терминал" in session.read()


@pytest.mark.parametrize("profile", ["powershell", "cmd", "bash"])
def test_capital_cyrillic_is_typed_whatever_the_keyboard_layout(manager, tmp_path, profile):
    # Release verify 2026-10-12: with an English layout the console dropped capital
    # Cyrillic ("Привет" → "ривет", "ПРИВЕТ" → "Т"); keys now go as key events.
    if profile not in profiles():
        pytest.skip(f"{profile} is not installed")
    session = manager.create(profile, tmp_path)
    words = session.run("echo Ёлка Привет МИР")["text"].split()  # PowerShell prints a word per line
    assert words == ["Ёлка", "Привет", "МИР"]


def test_cmd_tab_runs_without_exit_codes(manager, tmp_path):
    session = manager.create("cmd", tmp_path)
    result = session.run("echo Привет & ping -n 1 127.0.0.1")
    assert result["ok"] is True and result["exit_code"] is None
    assert result["text"].startswith("Привет") and "127.0.0.1" in result["text"]


def test_stop_sends_ctrl_c_and_the_shell_stays(manager, tmp_path):
    session = manager.create("powershell", tmp_path)
    started = time.monotonic()
    result = session.run("ping -t 127.0.0.1", should_stop=lambda: time.monotonic() - started > 2)
    assert result["error"] == "cancelled" and "127.0.0.1" in result["text"]
    assert session.run("echo still-here")["text"] == "still-here"


def test_a_running_command_makes_the_tab_busy(manager, tmp_path):
    session = manager.create("powershell", tmp_path)
    session.run("echo ready")
    session.write("Start-Sleep -Seconds 3\r")
    busy = session.run("echo other")
    assert busy["error"] == "terminal_busy"
    time.sleep(3.5)
    assert session.run("echo free")["text"] == "free"


def test_listeners_get_a_replay_then_live_output(manager, tmp_path):
    session = manager.create("powershell", tmp_path)
    session.run("echo before")
    chunks: list[str] = []
    seen = threading.Event()

    def listen(data):
        if data:
            chunks.append(data)
            if "after" in "".join(chunks):
                seen.set()
    replay, unsubscribe = session.subscribe(listen)
    assert "before" in replay
    session.run("echo after")
    assert seen.wait(5)
    unsubscribe()


def test_manager_tracks_the_active_tab(manager, tmp_path):
    first = manager.create("powershell", tmp_path)
    second = manager.create("cmd", tmp_path)
    assert manager.get("active") is second
    assert manager.set_active(first.id) and manager.get() is first
    assert {item["id"] for item in manager.list()} == {first.id, second.id}
    assert manager.close(second.id) and manager.get(second.id) is None
    assert "powershell" in profiles() and "cmd" in profiles()


@pytest.mark.parametrize("profile", ["powershell", "pwsh"])
def test_attached_node_runner_keeps_original_shell_exit_and_restores_environment(manager, tmp_path, profile):
    if profile not in profiles() or not shutil.which("node"):
        pytest.skip("Node and the selected PowerShell are required")
    (tmp_path / "suite.test.cjs").write_text(
        "const test=require('node:test'), fs=require('node:fs');\n"
        "test('first case', ()=>{});\n"
        "test('blocked case', async ()=>{"
        "while(!fs.existsSync('release')) await new Promise(r=>setTimeout(r,40));"
        "throw Error('expected problem')});", encoding="utf-8")
    (tmp_path / "invoke.ps1").write_text(
        "$captured = @(node suite.test.cjs 2>&1)\nWrite-Output 'wrapper done'\nexit 0\n", encoding="utf-8")
    session = manager.create(profile, tmp_path)
    session.run("$env:NODE_OPTIONS='--no-warnings'; $env:ELIRA_TEST_EVENTS='original'")
    session.observe_command("powershell.exe -NoProfile -File .\\invoke.ps1", "run-1", lambda: False, 0.1)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        pending = session.observe_command("", "run-1", lambda: False, 0)
        progress = (pending or {}).get("test_progress", {})
        if any(c["name"] == "blocked case" for c in progress.get("current_tests", [])):
            break
        time.sleep(0.1)
    (tmp_path / "release").touch()
    assert (progress.get("last_completed") or {}).get("name") == "first case", pending
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        final = session.observe_command("", "run-1", lambda: False, 0)
        if final and final["status"] != "running":
            break
        time.sleep(0.1)
    assert final["ok"] is False and final["exit_code"] == final["test_exit_code"] == 1, final
    assert final["shell_exit_code"] == 0 and final["test_exit_source"] == "windows_process", final
    assert "wrapper done" in final["text"]
    env = session.run('Write-Output ("env=" + $env:NODE_OPTIONS + "," + $env:ELIRA_TEST_EVENTS '
                      '+ "," + (Test-Path Env:ELIRA_TEST_EXIT_WATCH))')
    assert env["text"].strip() == "env=--no-warnings,original,False"
