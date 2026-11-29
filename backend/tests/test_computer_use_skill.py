"""Standalone desktop skill and removal of its native entry point."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "skills/computer-use/computer.py"

@pytest.fixture
def computer():
    spec = importlib.util.spec_from_file_location("standalone_computer", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

def test_computer_type_sends_unicode_and_reports_partial_input(computer) -> None:
    # Review defect 8a30d2a3f717: pyautogui.write dropped Cyrillic but reported success.
    from unittest.mock import MagicMock

    gui = MagicMock()
    module = computer.__name__
    with (
        patch(f"{module}._load_pyautogui", return_value=(gui, None)),
        patch(f"{module}.os.name", "nt"),
        patch(f"{module}._send_unicode_text", return_value=(12, 12)) as send,
    ):
        ok = computer.run_action( action="type", text="Привет")
    send.assert_called_once_with("Привет")
    gui.write.assert_not_called()
    assert ok["ok"] is True

    with (
        patch(f"{module}._load_pyautogui", return_value=(gui, None)),
        patch(f"{module}.os.name", "nt"),
        patch(f"{module}._send_unicode_text", return_value=(4, 12)),
    ):
        partial = computer.run_action( action="type", text="Привет")
    assert partial["ok"] is False and partial["error"] == "input_rejected"

    with patch(f"{module}._load_pyautogui", return_value=(gui, None)), patch(f"{module}.os.name", "posix"):
        unsupported = computer.run_action( action="type", text="Привет")
    assert unsupported["ok"] is False and unsupported["error"] == "unsupported_text"
    gui.write.assert_not_called()



def test_screenshot_is_written_without_a_backend_import(computer, tmp_path):
    output = tmp_path / "screen.png"
    with patch.object(computer, "_grab_png", return_value=(b"png", (1280, 720), None)):
        result = computer.run_action(action="screenshot", output=str(output))
    assert result["ok"] and output.read_bytes() == b"png"
    assert (result["width"], result["height"]) == (1280, 720)
    assert "read_image" in result["text"]

def test_capture_failure_and_output_errors_are_explicit(computer, tmp_path):
    with patch.object(computer, "_grab_png", return_value=(None, None, "no desktop")):
        result = computer.run_action(action="screenshot", output=str(tmp_path / "screen.png"))
    assert not result["ok"] and result["error"] == "capture_failed"
    assert not (tmp_path / "screen.png").exists()
    with patch.object(computer, "_grab_png") as capture:
        assert computer.run_action(action="screenshot")["error"] == "output_required"
        assert computer.run_action(action="screenshot", output="bad.txt")["error"] == "invalid_output"
        capture.assert_not_called()


@pytest.mark.parametrize("capture_ok", [True, False])
def test_input_dispatch_and_post_action_observation_are_independent(computer, tmp_path, capture_ok):
    from unittest.mock import MagicMock

    output = tmp_path / "after.png"
    gui = MagicMock()
    before = {"hwnd": 10, "pid": 100, "title": "Before"}
    after = {"hwnd": 20, "pid": 200, "title": "After"}

    def capture():
        gui.click.assert_called_once_with(x=11, y=22, clicks=1, button="left")
        return (b"fresh", (100, 100), None) if capture_ok else (None, None, "no access")

    with (
        patch.object(computer, "_load_pyautogui", return_value=(gui, None)),
        patch.object(computer, "_foreground_window", side_effect=(before, after)),
        patch.object(computer, "_grab_png", side_effect=capture),
    ):
        result = computer.run_action(action="left_click", x=11, y=22, observe_output=str(output))
    assert result["ok"] and result["input_dispatched"] and not result["effect_verified"]
    observation = result["post_action_observation"]
    assert observation["window_before"] == before and observation["window_after"] == after
    assert observation["ok"] is capture_ok
    if capture_ok:
        assert output.read_bytes() == b"fresh"
    else:
        assert observation["error"] == "capture_failed" and not output.exists()


def test_real_cli_missing_output_returns_json_without_desktop_input():
    result = subprocess.run([sys.executable, str(SCRIPT), "screenshot"], capture_output=True,
                            text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 1 and not result.stderr
    assert json.loads(result.stdout)["error"] == "output_required"


@pytest.mark.parametrize("effect", ["created", "changed", "unchanged", "missing", "wrong_bytes"])
def test_save_verification_compares_the_declared_file_after_input(computer, tmp_path, effect):
    from hashlib import sha256
    from unittest.mock import MagicMock

    target = tmp_path / "save-target.txt"
    if effect in {"changed", "unchanged"}:
        target.write_bytes(b"before")
    saved = b"wrong" if effect == "wrong_bytes" else b"saved document"
    gui = MagicMock()
    if effect in {"created", "changed", "wrong_bytes"}:
        gui.hotkey.side_effect = lambda *_: target.write_bytes(saved)
    expected = sha256(b"saved document").hexdigest() if effect in {"created", "wrong_bytes"} else ""
    with patch.object(computer, "_load_pyautogui", return_value=(gui, None)):
        result = computer.run_action(action="key", keys=["ctrl", "s"], verify_file=str(target),
                                     expected_file_sha256=expected, verify_timeout=0)
    gui.hotkey.assert_called_once_with("ctrl", "s")
    assert result["ok"] and result["input_dispatched"]
    assert result["effect_verified"] is (effect in {"created", "changed"})
    observed = result["saved_file"]
    assert observed["path"] == str(target)
    assert observed["status"] == ("checksum_mismatch" if effect == "wrong_bytes" else effect)
    if effect != "missing":
        file_bytes = target.read_bytes()
        assert observed["size"] == len(file_bytes)
        assert observed["sha256"] == sha256(file_bytes).hexdigest()


def test_save_verification_cannot_use_screenshot_output_as_evidence(computer, tmp_path):
    target = tmp_path / "save-target.png"
    with patch.object(computer, "_load_pyautogui") as load:
        result = computer.run_action(action="key", keys=["ctrl", "s"],
                                     observe_output=str(target), verify_file=str(target))
    assert not result["ok"] and result["error"] == "invalid_file_verification"
    load.assert_not_called()

def test_catalog_and_no_desktop_group():
    from app.application.code_agent.task_skills import read_package
    from app.application.code_agent.capabilities import CAPABILITY_GROUPS
    assert read_package("computer-use", SCRIPT.parent)["name"] == "computer-use"
    assert "desktop" not in CAPABILITY_GROUPS
    assert "from app." not in SCRIPT.read_text(encoding="utf-8")
