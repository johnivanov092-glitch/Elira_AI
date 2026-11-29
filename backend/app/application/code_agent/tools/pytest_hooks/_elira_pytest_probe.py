"""Emit pytest observations for the shell attempt that enabled this plugin."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

if __package__:
    from ._elira_exe_smoke import exe_smoke
    from ._elira_regression_probe import native_case_fields, test_source_sha256
    from ._elira_sqlite_atomic import sqlite_rollback_retry
else:
    from _elira_exe_smoke import exe_smoke
    from _elira_regression_probe import native_case_fields, test_source_sha256
    from _elira_sqlite_atomic import sqlite_rollback_retry


_MAX_GUI_ACTIONS = 8
_MAX_GUI_PAYLOAD = 4096
_GUI_WAIT_SECONDS = 1.0
_CANVAS_PAINT = {
    "arc": ("fill", "outline"), "line": ("fill",), "oval": ("fill", "outline"),
    "polygon": ("fill", "outline"), "rectangle": ("fill", "outline"), "text": ("fill",),
}


def _viewport_content(canvas) -> tuple | None:
    """Compare drawn content, ignoring item IDs created by an unchanged redraw."""
    inset = sum(canvas.winfo_pixels(canvas.cget(option)) for option in
                ("borderwidth", "highlightthickness"))
    left, top = canvas.canvasx(inset), canvas.canvasy(inset)
    right = canvas.canvasx(canvas.winfo_width() - inset)
    bottom = canvas.canvasy(canvas.winfo_height() - inset)
    content = []
    for item in canvas.find_all():
        kind = canvas.type(item)
        options = _CANVAS_PAINT.get(kind)
        if not options or canvas.itemcget(item, "state") == "hidden":
            continue
        paint = tuple(canvas.itemcget(item, option) for option in options)
        label = canvas.itemcget(item, "text") if kind == "text" else ""
        if not any(paint) or (kind == "text" and not label.strip()):
            continue
        bounds = canvas.bbox(item)
        if not bounds:
            continue
        x1, y1, x2, y2 = bounds
        if not (left <= x1 < x2 <= right and top <= y1 < y2 <= bottom):
            return None
        content.append((kind, tuple(canvas.coords(item)), paint, label))
    return tuple(dict.fromkeys(content))


def _label_text(widget) -> str:
    from tkinter import ttk

    textvariable = widget.cget("textvariable")
    text = str(widget.getvar(textvariable) if textvariable else widget.cget("text"))
    font = widget.cget("font")
    if not font and isinstance(widget, ttk.Label):
        font = ttk.Style(widget).lookup(widget.cget("style") or widget.winfo_class(), "font")
    font = font or "TkDefaultFont"
    lines = text.splitlines() or [""]
    linespace = widget.tk.call("font", "metrics", font, "-linespace")
    if (len(lines) * int(linespace) > widget.winfo_height()
            or any(int(widget.tk.call("font", "measure", font, line)) > widget.winfo_width() for line in lines)):
        return ""
    return text


def _text_key(text: str) -> str:
    return " ".join(text.split()).casefold()


def _tk_action(button, result_widget, *, expected: str | None = None) -> dict[str, str]:
    """Invoke a real Tk button and observe a changed, displayed result in its window."""
    import tkinter as tk
    from tkinter import ttk
    from unittest.mock import patch

    if not isinstance(button, (tk.Button, ttk.Button)):
        raise AssertionError("GUI proof requires a Tk or ttk Button")
    canvas = isinstance(result_widget, tk.Canvas)
    text = isinstance(result_widget, (tk.Label, ttk.Label))
    if (canvas and expected is not None) or (
        not canvas and (not text or not isinstance(expected, str) or not expected.strip())
    ):
        raise AssertionError("GUI proof requires a Canvas or a Label with expected text")
    root = button._root()
    root.update_idletasks()
    if (button.winfo_toplevel() is not result_widget.winfo_toplevel()
            or not button.winfo_viewable()):
        raise AssertionError("GUI action must be visible in the result window")
    if button.cget("state") == "disabled" or (
        isinstance(button, ttk.Button) and button.instate(("disabled",))
    ):
        raise AssertionError("GUI button is disabled")
    title = str(button.cget("text")).strip()
    if not (title.isprintable() and len(title) <= 256):
        raise AssertionError("GUI button requires a printable title of at most 256 characters")
    observe = _viewport_content if canvas else _label_text
    before = observe(result_widget) if result_widget.winfo_viewable() else None
    expected_text = _text_key(expected) if expected is not None else ""
    before_text = _text_key(before) if isinstance(before, str) else ""
    callback_errors = []
    with patch.object(root, "report_callback_exception", lambda _kind, error, _traceback: callback_errors.append(error)):
        button.invoke()
        deadline = time.monotonic() + _GUI_WAIT_SECONDS
        while True:
            root.update()
            if callback_errors:
                raise AssertionError("GUI callback raised an exception") from callback_errors[0]
            if result_widget.winfo_viewable():
                after = observe(result_widget)
                if after and after != before:
                    if canvas:
                        return {"action": title, "result_kind": "canvas", "result": "canvas"}
                    if _text_key(after) == expected_text != before_text and len(after) <= 512 and all(
                        char.isprintable() or char in "\r\n\t" for char in after
                    ):
                        return {"action": title, "result_kind": "text", "result": after}
            if time.monotonic() >= deadline:
                raise AssertionError("GUI action produced no matching visible change")
            time.sleep(0.01)


def enable_pytest_observer(env: dict[str, str]) -> dict[str, str]:
    """Enable this adapter in child pytest without changing existing plugin options."""
    child = dict(env)
    module = Path(__file__)
    names = child.get("PYTEST_PLUGINS", "")
    if module.stem not in names.split(","):
        child["PYTEST_PLUGINS"] = f"{names},{module.stem}" if names else module.stem
    paths = child.get("PYTHONPATH", "")
    directory = str(module.resolve().parent)
    if directory not in paths.split(os.pathsep):
        child["PYTHONPATH"] = f"{directory}{os.pathsep}{paths}" if paths else directory
    return child


class _Observer:
    def __init__(self, events: Path | None) -> None:
        self.events = events
        self.runners = events.with_name(events.name + ".runners") if events is not None else None
        self.sequence = 0
        self.active: dict[str, tuple[int, dict]] = {}
        self.deselected = False

    def _emit(self, path: Path | None, kind: str, **fields) -> None:
        if path is None:
            return
        row = {"kind": kind, "pid": os.getpid(), "at_ms": time.time_ns() // 1_000_000, **fields}
        try:
            with path.open("ab") as stream:
                stream.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", errors="replace"))
        except OSError:
            pass  # The observer does not change the test outcome.

    def pytest_sessionstart(self, session) -> None:
        self._emit(self.runners, "runner_start")

    def pytest_sessionfinish(self, session, exitstatus):
        yield
        self._emit(self.runners, "runner_exit", exit_code=int(session.exitstatus))

    def pytest_deselected(self, items) -> None:
        self.deselected |= bool(items)

    def pytest_collection_finish(self, session) -> None:
        # A node selector prunes collection before pytest_deselected is called.
        filtered = self.deselected or any("::" in arg for arg in session.config.args)
        self._emit(self.events, "pytest_collection", selected=len(session.items), filtered=filtered)

    def _start(self, nodeid: str, file: str) -> int:
        self.sequence += 1
        self._emit(self.events, "test_start", id=self.sequence, name=nodeid[:512], file=file[:1024],
                   runner="pytest")
        return self.sequence

    def pytest_runtest_logstart(self, nodeid, location) -> None:
        self.active[nodeid] = (self._start(nodeid, location[0]), {"status": "unconfirmed"})

    def pytest_runtest_setup(self, item) -> None:
        if self.events is not None:
            item._elira_test_sha256 = test_source_sha256(item.path)

    def pytest_runtest_makereport(self, item, call):
        outcome = yield
        if self.events is not None and call.when == "call":
            outcome.get_result().elira_regression = native_case_fields(item, call)

    @staticmethod
    def _failure(report) -> dict:
        crash = getattr(report.longrepr, "reprcrash", None)
        message = getattr(crash, "message", None) or report.longreprtext or "pytest reported a failure"
        file = str(getattr(crash, "path", "") or "")[:1024]
        line = getattr(crash, "lineno", None)
        return {"status": "failed", "message": str(message)[:1024],
                **({"failure_file": file} if file else {}),
                **({"failure_line": line} if type(line) is int and line > 0 else {})}

    def pytest_runtest_logreport(self, report) -> None:
        case = self.active.get(report.nodeid)
        if case is None:
            return
        _, result = case
        if result["status"] == "failed":
            return  # Keep the first failure, including when teardown also fails.
        if report.when == "call":
            result.update(getattr(report, "elira_regression", {}))
        if report.failed:
            result.update(**self._failure(report), phase=report.when)
        elif report.skipped:
            result["status"] = "xfailed" if hasattr(report, "wasxfail") else "skipped"
        elif report.when == "call" and report.passed:
            result["status"] = "xpassed" if hasattr(report, "wasxfail") else "passed"

    def pytest_runtest_logfinish(self, nodeid, location) -> None:
        case = self.active.pop(nodeid, None)
        if case is not None:
            number, result = case
            self._emit(self.events, "test_finish", id=number, name=nodeid[:512], **result)

    def pytest_collectreport(self, report) -> None:
        if report.failed:
            nodeid = report.nodeid or "<pytest collection>"
            number = self._start(nodeid, report.nodeid)
            self._emit(self.events, "test_finish", id=number, name=nodeid[:512], phase="collect",
                       **self._failure(report))


def pytest_configure(config) -> None:
    events = os.getenv("ELIRA_TEST_EVENTS")
    # xdist sends its worker reports to the controller; observing both would
    # duplicate cases and mistake a worker's status for the suite outcome.
    from pytest import fixture, hookimpl

    class PytestObserver(_Observer):
        def _record_proof(self, nodeid, field, proof):
            if self.events is None:
                return proof
            _, case = self.active[nodeid]
            proofs = case.setdefault(field, [])
            size = len(json.dumps([*proofs, proof], ensure_ascii=False).encode("utf-8"))
            if len(proofs) >= _MAX_GUI_ACTIONS or size > _MAX_GUI_PAYLOAD:
                raise AssertionError("Too much verification evidence in one pytest case")
            proofs.append(proof)
            return proof

        @fixture
        def elira_gui(self, request):
            def verify(button, result_widget, *, expected=None):
                proof = _tk_action(button, result_widget, expected=expected)
                return self._record_proof(request.node.nodeid, "gui_actions", proof)
            return verify

        @fixture
        def elira_sqlite_atomic(self, request, tmp_path):
            def verify(connection, action, *, table, snapshot, expected, operation="INSERT"):
                proof = sqlite_rollback_retry(tmp_path, connection, action, table=table, snapshot=snapshot,
                                              expected=expected, operation=operation)
                return self._record_proof(request.node.nodeid, "atomic_checks", proof)
            return verify

        @fixture
        def elira_exe(self, request):
            def verify(executable, action, visible, *, args=(), prepare=None, timeout=12,
                       click=None, setup_clicks=(), foreground=False):
                proof = exe_smoke(executable, action, visible, args=args, prepare=prepare,
                                  timeout=timeout, click=click, setup_clicks=setup_clicks, foreground=foreground)
                return self._record_proof(request.node.nodeid, "artifact_runs", proof)
            return verify

    observer = PytestObserver(Path(events) if events and not hasattr(config, "workerinput") else None)
    hookimpl(hookwrapper=True, tryfirst=True)(_Observer.pytest_sessionfinish)
    hookimpl(hookwrapper=True, tryfirst=True)(_Observer.pytest_runtest_makereport)
    hookimpl(tryfirst=True)(_Observer.pytest_runtest_setup)
    config.pluginmanager.register(observer, "elira-test-receipts")
