"""Operator code freshness and the on-demand restart button (owner's decision 2026-12-01)."""
import json
import os
from pathlib import Path

import pytest

from app.infrastructure.it_ops import operator_code as oc


def tree(tmp_path: Path) -> Path:
    (tmp_path / "backend/app/pkg/__pycache__").mkdir(parents=True)
    (tmp_path / "shared/elira_common").mkdir(parents=True)
    (tmp_path / "backend/app/pkg/module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "shared/elira_common/common.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "backend/app/pkg/__pycache__/module.cpython-310.py").write_text("cache", encoding="utf-8")
    return tmp_path


def test_fingerprint_follows_content_not_timestamps_or_caches(tmp_path):
    root = tree(tmp_path)
    fingerprint = oc.CodeFingerprint(root)
    first = fingerprint()
    module = root / "backend/app/pkg/module.py"
    os.utime(module, (1, 1))
    assert fingerprint() == first
    (root / "backend/app/pkg/__pycache__/module.cpython-310.py").write_text("other", encoding="utf-8")
    (root / "frontend").mkdir()
    (root / "frontend/ui.py").write_text("not backend", encoding="utf-8")
    assert fingerprint() == first
    module.write_text("VALUE = 2\n", encoding="utf-8")
    assert fingerprint() != first
    module.write_text("VALUE = 1\n", encoding="utf-8")
    assert fingerprint() == first
    (root / "backend/.env.local").write_text("LLAMA_SERVER_ENABLED=true\n", encoding="utf-8")
    assert fingerprint() != first


def test_fingerprint_sees_a_same_size_rewrite_inside_one_clock_tick(tmp_path):
    # Windows keeps mtime in ~15 ms ticks: two same-size writes may share it (flaky before 2026-12-02).
    root = tree(tmp_path)
    module = root / "backend/app/pkg/module.py"
    fingerprint = oc.CodeFingerprint(root)
    first = fingerprint()
    stamp = module.stat().st_mtime_ns
    module.write_text("VALUE = 9\n", encoding="utf-8")
    os.utime(module, ns=(stamp, stamp))
    assert fingerprint() != first
    module.write_text("VALUE = 1\n", encoding="utf-8")
    os.utime(module, ns=(stamp, stamp))
    assert fingerprint() == first


@pytest.fixture
def code(tmp_path, monkeypatch):
    root = tree(tmp_path / "repo")
    data = tmp_path / "data"
    data.mkdir()
    state = {"dirty": 0, "installed": True, "runs": 0}
    monkeypatch.setattr(oc, "git_commit", lambda root=None: "abc1234")
    monkeypatch.setattr(oc, "uncommitted_code", lambda root=None: state["dirty"])
    monkeypatch.setattr(oc, "task_installed", lambda: state["installed"])
    monkeypatch.setattr(oc, "run_task", lambda: state.__setitem__("runs", state["runs"] + 1))
    operator = oc.OperatorCode(data, root)
    operator._spawn = lambda target, *args: state.setdefault("confirm", (target, args))
    operator.start_wait_s = 0.05
    return operator, root, data, state


def test_status_reports_fresh_then_stale_after_a_backend_change(code):
    operator, root, data, state = code
    status = operator.status()
    assert status["stale"] is False
    assert status["loaded_commit"] == "abc1234"
    assert status["restart"] == {"task_installed": True, "last": None}
    (root / "backend/app/pkg/module.py").write_text("VALUE = 3\n", encoding="utf-8")
    assert operator.status()["stale"] is True


def test_restart_refuses_unchanged_uncommitted_or_uninstalled_and_runs_the_task_otherwise(code):
    operator, root, data, state = code
    with pytest.raises(oc.RestartRefused, match="не менялся"):
        operator.request_restart()
    (root / "backend/app/pkg/module.py").write_text("VALUE = 4\n", encoding="utf-8")
    state["dirty"] = 2
    with pytest.raises(oc.RestartRefused, match="незакоммиченные"):
        operator.request_restart()
    state["dirty"] = None
    with pytest.raises(oc.RestartRefused, match="git"):
        operator.request_restart()
    state["dirty"], state["installed"] = 0, False
    with pytest.raises(oc.RestartRefused, match="не установлена"):
        operator.request_restart()
    assert state["runs"] == 0
    assert not (data / oc.STATUS_FILE).exists()
    state["installed"] = True
    assert operator.request_restart()["status"] == "requested"
    assert state["runs"] == 1
    assert json.loads((data / oc.STATUS_FILE).read_text(encoding="utf-8"))["status"] == "requested"


def test_last_restart_exposes_only_the_outcome_fields(tmp_path):
    (tmp_path / oc.STATUS_FILE).write_text(json.dumps({
        "status": "refused", "reason": "the runtime is not quiet", "operation": "op",
        "backup_folder": "C:/secret/place", "databases_backed_up": ["a.db"]}), encoding="utf-8")
    assert oc.last_restart(tmp_path) == {"status": "refused", "reason": "the runtime is not quiet", "operation": "op"}
    (tmp_path / oc.STATUS_FILE).write_text("not json", encoding="utf-8")
    assert oc.last_restart(tmp_path) is None


def test_routes_answer_only_in_the_operator_process_and_in_russian(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from app.api.helpnet_runtime import operator_app
    from app.api.routes.helpnet_operator_code import router
    from app.api.routes.registry import ALL_ROUTERS
    from test_helpnet_support import call
    assert router in ALL_ROUTERS
    monkeypatch.setattr(oc, "task_installed", lambda: False)
    app = operator_app(tmp_path)
    headers = {"Host": "127.0.0.1:8742"}
    status = call(app, "GET", "/api/helpnet/runtime/code", address="127.0.0.1", tls=False, headers=headers)
    assert status.status_code == 200
    assert status.json()["stale"] is False
    assert status.json()["restart"]["task_installed"] is False
    refused = call(app, "POST", "/api/helpnet/runtime/restart", address="127.0.0.1", tls=False, headers=headers)
    assert refused.status_code == 409
    assert "не менялся" in refused.json()["detail"]
    assert call(app, "GET", "/api/helpnet/runtime/code", address="10.203.77.131", tls=False, headers=headers).status_code == 403
    desktop = FastAPI()
    desktop.include_router(router)
    for method, path in (("GET", "/api/helpnet/runtime/code"), ("POST", "/api/helpnet/runtime/restart")):
        assert call(desktop, method, path, address="127.0.0.1", tls=False, headers=headers).status_code == 404


def test_a_restart_task_that_never_starts_is_run_again_then_reported_at_once(code, monkeypatch):
    # 2026-12-02 22:14: schtasks /Run said «SUCCESS» but the task never ran; the button waited 3 minutes.
    operator, root, data, state = code
    (root / "backend/app/pkg/module.py").write_text("VALUE = 5\n", encoding="utf-8")
    status = data / oc.STATUS_FILE

    def starts_on(call: int):
        def run() -> None:
            state["runs"] += 1
            if state["runs"] == call:  # the restart script marks itself first thing
                status.write_text(json.dumps({"status": "running", "started": "now"}), encoding="utf-8")
        return run

    for starting_call, runs, outcome in ((1, 1, "running"), (2, 2, "running"), (99, 2, "failed")):
        state["runs"] = 0
        state.pop("confirm", None)
        monkeypatch.setattr(oc, "run_task", starts_on(starting_call))
        requested = operator.request_restart()
        target, args = state["confirm"]
        target(*args)  # the background check, run here
        last = json.loads(status.read_text(encoding="utf-8"))
        assert (state["runs"], last["status"]) == (runs, outcome)
        if outcome == "failed":
            assert last["reason"] == "restart task did not start"
            assert last["requested_at"] == requested["requested_at"]
