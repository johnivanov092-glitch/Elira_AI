"""The ordinary Workflow control plane must preserve Helpnet run ownership."""
import hashlib

import pytest
from fastapi import FastAPI

from app.api.routes import workflow_routes as routes
from app.application.event_bus import runtime as event_bus
from app.application.workflows import db_path as workflow_db
from app.application.workflows.request_lifecycle import (
    code_agent_workflow_root_run_id,
    pause_workflow_for_request,
    start_code_agent_workflow_run,
)
from app.application.workflows.step_results import WorkflowRequestSpec
from app.application.workflows.store import create_runtime_workflow_run_record, get_workflow_run, init_db
from app.infrastructure.it_ops import support
from test_helpnet_support import call

DEVICE = "client-" + "a" * 24
OTHER = "client-" + "b" * 24
ROOT = "1" * 32
OTHER_ROOT = "2" * 32
CHILD = "sub-" + "3" * 32


@pytest.fixture
def scene(tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    database = tmp_path / "workflow.db"
    monkeypatch.setattr(workflow_db, "_WORKFLOW_DB_PATH", database)
    init_db(db_path=database)
    monkeypatch.setattr(event_bus, "DB_PATH", tmp_path / "events.db")
    event_bus._init_db()
    for device, address in ((DEVICE, "10.203.77.131"), (OTHER, "10.203.77.132")):
        support.issue(device, device, address, hashlib.sha256(b"token").hexdigest())
        support.register(device, "token", address, "a" * 32, device, "ssh-ed25519 fixture")
    support.bind_agent_run(ROOT, DEVICE, "diagnose A")
    support.bind_agent_run(OTHER_ROOT, OTHER, "diagnose B")
    support.bind_child_agent_run(CHILD, ROOT)
    app = FastAPI()
    app.include_router(routes.router)

    def request(code_run, *, attempt=1, workflow_run=None):
        root = code_agent_workflow_root_run_id(code_run)
        run_id = workflow_run or (root if attempt == 1 else f"{root}-a{attempt}-deadbeef")
        run = start_code_agent_workflow_run(
            db_path=database, workflow_run_id=run_id, code_agent_run_id=code_run,
            permission_mode="ask", workflow_root_run_id=root, attempt_number=attempt,
        )
        pause_workflow_for_request(
            db_path=database, run=run, step_id="agent",
            request_spec=WorkflowRequestSpec(kind="approval", message=code_run, schema={}, sensitive=False,
                                             provider_ref="response-" + run_id),
        )
        rows, _ = routes._app_list_workflow_requests(db_path=database, run_id=run_id)
        return rows[0]

    ordinary = create_runtime_workflow_run_record(
        db_path=database, run_id="ordinary-run", workflow_id="ordinary-workflow",
        context={}, trigger_source="api", permission_mode="ask",
    )
    pause_workflow_for_request(
        db_path=database, run=ordinary, step_id="ordinary-step",
        request_spec=WorkflowRequestSpec(kind="approval", message="ordinary", schema={}, sensitive=False),
    )
    return app, database, request


def scope(device=DEVICE, root=ROOT):
    return {"helpnet_device": device, "code_agent_run_id": root}


def test_lists_filter_server_side_before_pagination_and_include_children(scene):
    app, _, request = scene
    own = [request(ROOT), request(ROOT, attempt=2), request(CHILD)]
    request(OTHER_ROOT)
    root = code_agent_workflow_root_run_id(ROOT)
    request(ROOT, attempt=3, workflow_run=root + "-a4-feedface")
    endpoint = "/api/agent-os/workflow-requests"
    for query in ({"helpnet_device": DEVICE}, scope(OTHER, ROOT), scope(DEVICE, OTHER_ROOT)):
        assert call(app, "GET", endpoint, params=query).status_code == 403
    rows = call(app, "GET", endpoint, params={**scope(), "limit": 1, "offset": 1}).json()
    assert rows["total"] == 3
    assert rows["requests"][0]["request_id"] == own[1]["request_id"]
    unscoped = call(app, "GET", endpoint).json()
    assert unscoped["total"] == 1
    assert unscoped["requests"][0]["message"] == "ordinary"
    runs = call(app, "GET", "/api/agent-os/workflow-runs", params=scope()).json()
    assert runs["total"] == 3
    assert {run["context"]["code_agent_run_id"] for run in runs["runs"]} == {ROOT, CHILD}
    assert call(app, "GET", "/api/agent-os/workflow-runs").json()["total"] == 1


@pytest.mark.parametrize("action", ["accept", "decline"])
def test_resolution_requires_device_and_root_and_keeps_the_stored_response(scene, monkeypatch, action):
    app, database, request = scene
    pending = request(CHILD)
    endpoint = f"/api/agent-os/workflow-requests/{pending['request_id']}"
    submitted = []
    monkeypatch.setattr("app.application.code_agent.agent_loop.submit_workflow_response",
                        lambda *args: submitted.append(args) or True)
    for supplied in ({}, {"helpnet_device": DEVICE}, scope(OTHER, ROOT), scope(DEVICE, OTHER_ROOT)):
        assert call(app, "GET", endpoint, params=supplied).status_code == 403
        response = call(app, "POST", endpoint + "/resolve", json={"action": action, **supplied})
        assert response.status_code == 403, response.text
    assert submitted == []
    assert call(app, "GET", endpoint, params=scope()).status_code == 200
    resolved = call(app, "POST", endpoint + "/resolve", json={"action": action, **scope()})
    assert resolved.status_code == 200, resolved.text
    assert submitted == [("response-" + pending["run_id"], action, {})]
    assert resolved.json()["request"]["status"] == ("resolved" if action == "accept" else "declined")
    assert get_workflow_run(db_path=database, run_id=pending["run_id"])["context"]["code_agent_run_id"] == CHILD


def test_revocation_and_generic_workflow_execution_cannot_bypass_the_chat(scene, monkeypatch):
    app, database, request = scene
    pending = request(ROOT)
    base = f"/api/agent-os/workflow-runs/{pending['run_id']}"
    assert call(app, "GET", base).status_code == 403
    assert call(app, "GET", base + "/requests").status_code == 403
    assert call(app, "GET", base, params=scope()).status_code == 200
    assert call(app, "GET", base + "/requests", params=scope()).status_code == 200
    monkeypatch.setattr(routes, "_app_resume_workflow_run", lambda *a, **k: pytest.fail("wrong executor"))
    monkeypatch.setattr(routes, "_app_cancel_workflow_run", lambda *a, **k: pytest.fail("wrong cancel target"))
    assert call(app, "POST", base + "/resume", json={}).status_code == 403
    assert call(app, "POST", base + "/resume", json={**scope(), "context_patch": {"code_agent_run_id": OTHER_ROOT}}).status_code == 409
    assert call(app, "POST", base + "/cancel").status_code == 403
    assert call(app, "POST", base + "/cancel", params=scope()).status_code == 409
    assert get_workflow_run(db_path=database, run_id=pending["run_id"])["context"]["code_agent_run_id"] == ROOT
    forged = call(app, "POST", "/api/agent-os/workflow-runs", json={
        "workflow_id": "forged", "trigger_source": "code_agent_stream", "context": {"code_agent_run_id": ROOT}})
    assert forged.status_code == 403
    support.revoke(DEVICE)
    denied = call(app, "POST", f"/api/agent-os/workflow-requests/{pending['request_id']}/resolve",
                  json={"action": "accept", **scope()})
    assert denied.status_code == 410
