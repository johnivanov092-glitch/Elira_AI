"""Real Tk widgets prove a GUI postcondition through the native pytest receipt."""

import os
import shlex
import subprocess
import sys
from textwrap import dedent

import pytest

from app.application.code_agent import run_evidence, taskspec
from app.application.code_agent.tools import _run


_WINDOW_FIXTURE = """
    import pytest

    @pytest.fixture
    def window():
        tk = pytest.importorskip("tkinter")
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            pytest.skip(str(exc))
        root.geometry(f"320x180+{root.winfo_screenwidth() + 16}+0")
        try:
            yield root
        finally:
            root.destroy()
    """


def _run_pytest_case(tmp_path, filename, source):
    script = tmp_path / filename
    script.write_text(source, encoding="utf-8")
    invocation = [sys.executable, "-m", "pytest", "-q", script.name]
    command = subprocess.list2cmdline(invocation) if os.name == "nt" else shlex.join(invocation)
    result = _run.tool_run_bash(tmp_path, command=command)
    assert result["test_exit_code"] == 0, result["text"]
    return command, result


def test_tk_widget_probe_observes_actual_visibility_and_callback_safety(tmp_path):
    # Tk must live in the child only. The parent also owns a native exit
    # witness thread, whose garbage collection cannot finalize Tcl objects.
    source = dedent(_WINDOW_FIXTURE) + dedent("""
        from _elira_pytest_probe import _tk_action

        @pytest.mark.parametrize("starts_hidden", [False, True])
        def test_real_button_proves_visible_label_change(window, starts_hidden):
            import tkinter as tk
            from tkinter import ttk

            message = tk.StringVar(window, "Waiting")
            result = ttk.Label(window, textvariable=message)
            if not starts_hidden:
                result.pack(fill="x")

            def show_result():
                message.set("Layout is ready")
                if starts_hidden:
                    result.pack(fill="x")

            button = ttk.Button(window, text="Start", command=show_result)
            button.pack()
            window.update()
            proof = _tk_action(button, result, expected="  LAYOUT is   ready ")
            assert proof == {"action": "Start", "result_kind": "text", "result": "Layout is ready"}

        @pytest.mark.parametrize("defect", ["hidden", "disabled", "clipped", "stale", "callback"])
        def test_probe_rejects_unobserved_gui_effect(window, monkeypatch, defect):
            import tkinter as tk
            from tkinter import ttk

            canvas = tk.Canvas(window, width=120, height=60)
            if defect != "hidden":
                canvas.pack()

            def draw():
                canvas.delete("all")
                right = 140 if defect == "clipped" else 70
                canvas.create_rectangle(12, 14, right, 45, fill="blue")
                if defect == "callback":
                    raise RuntimeError("callback failed")

            if defect == "stale":
                draw()
            button = ttk.Button(window, text="Lay out", command=draw)
            if defect == "disabled":
                button.state(("disabled",))
            button.pack()
            window.update()
            monkeypatch.setattr("_elira_pytest_probe._GUI_WAIT_SECONDS", 0.02)
            reason = {"disabled": "disabled", "callback": "callback raised"}.get(defect, "no matching visible change")
            with pytest.raises(AssertionError, match=reason):
                _tk_action(button, canvas)
        """)
    _, result = _run_pytest_case(tmp_path, "test_tk_widgets.py", source)
    outcomes = result["test_progress"]["pytest_outcomes"]
    if outcomes == {"skipped": 7}:
        pytest.skip("Child pytest had no Tk display")
    assert outcomes == {"passed": 7}, result["text"]


@pytest.mark.parametrize("real_gui", [False, True], ids=["database-only", "real-canvas"])
def test_runtime_requires_native_gui_proof_for_the_tagged_criterion(tmp_path, real_gui):
    criterion = "GUI `Разложить` → canvas"
    evidence = run_evidence.RunEvidence(task_spec=taskspec.TaskSpec(success_criteria=[criterion]))
    tag = taskspec.requirement_id(criterion).removeprefix("req-")
    if real_gui:
        source = dedent(_WINDOW_FIXTURE) + dedent("""
            def test_visual_layout(elira_gui, window):
                import tkinter as tk
                from tkinter import ttk

                canvas = tk.Canvas(window, width=160, height=90)
                canvas.pack()
                button = ttk.Button(window, text="Разложить", command=lambda:
                                    canvas.create_rectangle(20, 20, 130, 70, fill="blue"))
                button.pack()
                window.update()
                elira_gui(button, canvas)
            """)
    else:
        source = dedent("""
            from contextlib import closing
            import sqlite3

            def test_visual_layout():
                with closing(sqlite3.connect(":memory:")) as db:
                    db.execute("CREATE TABLE layout (placed INTEGER)")
                    db.execute("INSERT INTO layout VALUES (1)")
                    assert db.execute("SELECT placed FROM layout").fetchone() == (1,)
            """)
    command, result = _run_pytest_case(tmp_path, f"test_elira_requirement_{tag}.py", source)
    case, = result["test_progress"]["pytest_cases"]
    if real_gui and case["status"] == "skipped":
        pytest.skip("Child pytest had no Tk display")
    assert case["status"] == "passed", result["text"]
    proof = [{"action": "Разложить", "result_kind": "canvas", "result": "canvas"}]
    assert case.get("gui_actions", []) == (proof if real_gui else [])
    evidence.record_criterion_check("run_bash", {"command": command}, result, result["text"], result["ok"])
    assert evidence.criteria.completion_status() == ("confirmed" if real_gui else "unverified")
