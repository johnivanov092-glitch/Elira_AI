"""Offline rollout safety: a temporary support DB and inert maintenance handlers only."""
from copy import deepcopy
import hashlib
import json
import sqlite3

from fastapi import FastAPI
import pytest

from app.api.routes import helpnet_updates as routes
from app.application.it_ops import helpnet_updates as updates
from app.core import data_files
from app.infrastructure.it_ops import maintenance, support, update_rollouts as store
from test_helpnet_maintenance import call


LAB, PILOT, GROUP, OUTSIDER = ["client-" + f"{number:024x}" for number in range(1, 5)]
COMPANY, OTHER_COMPANY = "folder-" + "a" * 32, "folder-" + "b" * 32
SOURCE, OTHER_SOURCE = "a" * 64, "b" * 64


@pytest.fixture
def rollout(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(data_files, "DATA_DIR", data)
    monkeypatch.setattr(support, "data_file", lambda name: data / name)
    clock = [1700000000.0]
    monkeypatch.setattr(updates.time, "time", lambda: clock[0])
    for number, identifier in enumerate((LAB, PILOT, GROUP, OUTSIDER), 1):
        support.issue(identifier, "fixture-" + str(number), "10.203.77." + str(130 + number), "f" * 64)
    source = {"source_ready": True, "source_sha256": SOURCE, "release_notes": [], "components": [
        {"component": "module", "operation": "module.update", "available_version": updates.maintenance._PLATFORM_MODULE_VERSION,
         "comparison": "source", "title": "module", "description": "fixture"},
        {"component": "branding", "operation": "branding.repair", "available_version": "20261108.1",
         "comparison": "version", "title": "branding", "description": "fixture"},
    ]}
    saved = {"as_of": clock[0], "devices": [{"id": identifier, "company_id": OTHER_COMPANY if identifier == OUTSIDER else COMPANY,
        "maintenance": {"credential_ready": True, "state": "ready", "inventory_revision": 1, "last_seen": clock[0],
            "components": [{"component": "module", "status": "ok", "ownership": "owned", "version": updates.maintenance._PLATFORM_MODULE_VERSION},
                           {"component": "branding", "status": "ok", "ownership": "owned", "version": "20261108.1"}]}}
        for identifier in (LAB, PILOT, GROUP, OUTSIDER)]}
    monkeypatch.setattr(updates.helpnet_fleet, "project", lambda: deepcopy(saved))
    monkeypatch.setattr(updates, "catalogue", lambda: deepcopy(source))
    calls = {"build": [], "apply": [], "cancel": []}

    def insert_job(identifier, position, *, device=None, operations=None, state="planned", source_sha=SOURCE, receipts=None):
        row = store.get(identifier)
        target = row["targets"][position]
        selected = device or target["device"]
        operations = operations or target["operations"]
        request_id = store.step_request(identifier, position)
        plan = {"mode": "pull", "device": selected, "request_id": request_id, "operations": operations, "inventory_revision": 1,
                "package": {"source_manifest_sha256": source_sha, "sha256": "c" * 64}}
        encoded = maintenance.canonical(plan)
        job_id = "maintenance-" + hashlib.sha256((selected + request_id).encode()).hexdigest()[:32]
        with support._connection(write=True) as conn:
            conn.execute("INSERT INTO maintenance_jobs(id,device,request_id,plan_json,plan_sha,state,created,expires,receipts_json) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (job_id, selected, request_id, encoded, maintenance.digest(encoded), state,
                         clock[0], clock[0] + 600, maintenance.canonical(receipts or [])))
        return job_id

    def plan(device, request_id, operations):
        with support._connection() as conn:
            previous = conn.execute("SELECT 1 FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if not previous:
            candidates = [(row, index) for row in store.list_rollouts() for index, target in enumerate(row["targets"])
                          if target["device"] == device and store.step_request(row["id"], index) == request_id]
            assert len(candidates) == 1
            calls["build"].append((device, request_id, list(operations)))
            insert_job(candidates[0][0]["id"], candidates[0][1])

    def apply(device, request_id, plan_sha):
        calls["apply"].append((device, request_id, plan_sha))
        with support._connection(write=True) as conn:
            cursor = conn.execute("UPDATE maintenance_jobs SET state='queued' WHERE device=? AND request_id=? AND plan_sha=? AND state='planned'",
                                  (device, request_id, plan_sha))
            assert cursor.rowcount == 1

    def cancel(device, *, expected_job_id=None):
        calls["cancel"].append(device)
        with support._connection(write=True) as conn:
            current = conn.execute("SELECT id FROM maintenance_jobs WHERE device=? ORDER BY created DESC,rowid DESC LIMIT 1", (device,)).fetchone()
            assert expected_job_id is None or expected_job_id == current["id"]
            conn.execute("UPDATE maintenance_jobs SET state='cancel_requested' WHERE device=? AND state IN ('planned','queued','running')", (device,))

    monkeypatch.setattr(updates.maintenance, "plan", plan)
    monkeypatch.setattr(updates.maintenance, "apply", apply)
    monkeypatch.setattr(updates.maintenance, "cancel", cancel)
    app = FastAPI()
    app.include_router(routes.router)
    return {"data": data, "clock": clock, "source": source, "saved": saved, "calls": calls, "insert_job": insert_job, "app": app}


def body(**changes):
    return {"request_id": "1" * 32, "source_sha256": SOURCE, "lab_device": LAB, "pilot_device": PILOT,
            "company_id": COMPANY, "group_devices": [GROUP], "operations": ["module.update", "branding.repair"], **changes}


def device(fixture, identifier=LAB):
    return next(item for item in fixture["saved"]["devices"] if item["id"] == identifier)


def set_job(fixture, identifier, **changes):
    row = store.get(identifier)
    request_id = store.step_request(identifier, row["index"])
    allowed = {"state", "expires", "lease_until", "receipts_json", "error"}
    assert set(changes) <= allowed
    with support._connection(write=True) as conn:
        conn.execute("UPDATE maintenance_jobs SET " + ",".join(name + "=?" for name in changes) + " WHERE request_id=?",
                     (*changes.values(), request_id))


def verify_job(fixture, identifier, *, fresh=True):
    row = store.get(identifier)
    receipts = [{"operation": operation, "status": "verified", "code": "verified", "evidence": {
        "identity_preserved": True, "configuration_preserved": True, "task_ready": True}}
        for operation in row["current"]["operations"]]
    set_job(fixture, identifier, state="verified", receipts_json=maintenance.canonical(receipts))
    if fresh:
        observed = updates.advance(identifier, row["index"])
        assert observed["index"] == row["index"] and observed["receipt_observed_at"] == fixture["clock"][0]
        fixture["clock"][0] += 10
        state = device(fixture, row["current"]["device"])["maintenance"]
        state["inventory_revision"] += 1
        state["last_seen"] = fixture["clock"][0]


def prepared(fixture, **changes):
    row = updates.create(body(**changes))
    result = updates.prepare(row["id"], 0)
    return row["id"], result["plan"]["plan_sha"]


def db_snapshot(fixture):
    path = fixture["data"] / "helpnet_support.sqlite3"
    with sqlite3.connect(path) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0], tuple(conn.iterdump())


def test_create_is_durable_idempotent_and_never_dispatches(rollout):
    first = updates.create(body())
    second = updates.create(body())
    assert first["id"] == second["id"] and len(store.list_rollouts()) == 1
    assert [(target["stage"], target["device"], target["operations"]) for target in first["targets"]] == [
        (stage, identifier, [operation]) for stage, identifier in (("lab", LAB), ("pilot", PILOT), ("company", GROUP))
        for operation in ("module.update", "branding.repair")]
    assert rollout["calls"] == {"build": [], "apply": [], "cancel": []}
    with pytest.raises(support.Rejected):
        updates.create(body(operations=["module.update"]))
    assert store.get(first["id"])["index"] == 0


def test_prepare_apply_advance_are_separate_exact_idempotent_steps(rollout):
    identifier, sha = prepared(rollout)
    updates.prepare(identifier, 0)
    assert len(rollout["calls"]["build"]) == 1 and rollout["calls"]["apply"] == []
    with pytest.raises(support.Rejected):
        updates.apply(identifier, 0, "d" * 64)
    updates.apply(identifier, 0, sha)
    updates.apply(identifier, 0, sha)
    assert len(rollout["calls"]["apply"]) == 1
    with pytest.raises(support.Rejected):
        updates.advance(identifier, 0)
    verify_job(rollout, identifier)
    assert updates.get(identifier)["can_advance"] is True
    result = updates.advance(identifier, 0)
    assert result["index"] == 1 and result["current"]["operations"] == ["branding.repair"]
    assert len(rollout["calls"]["build"]) == 1 and len(rollout["calls"]["apply"]) == 1
    with pytest.raises(support.Rejected):
        updates.prepare(identifier, 0)


@pytest.mark.parametrize("state", ["failed", "cancelled", "expired", "unconfirmed", "cancel_requested", "awaiting_receipt", "finalizing"])
def test_failed_or_unknown_outcome_never_advances_or_redispatches(rollout, state):
    identifier, _ = prepared(rollout)
    set_job(rollout, identifier, state=state, error="fixture outcome")
    result = updates.get(identifier)
    assert result["can_advance"] is False and result["state"] == "blocked"
    with pytest.raises(support.Rejected):
        updates.advance(identifier, 0)
    updates.prepare(identifier, 0)
    assert len(rollout["calls"]["build"]) == 1 and rollout["calls"]["apply"] == []


@pytest.mark.parametrize("kind", ["inventory_regression", "old_contact", "wrong_version"])
def test_verified_module_needs_new_inventory_and_current_version(rollout, kind):
    identifier, _ = prepared(rollout)
    verify_job(rollout, identifier)
    state = device(rollout)["maintenance"]
    if kind == "inventory_regression":
        state["inventory_revision"] = 0
    elif kind == "old_contact":
        state["last_seen"] = 1699999999.0
    else:
        state["components"][0]["version"] = "old"
    assert updates.get(identifier)["can_advance"] is False
    with pytest.raises(support.Rejected):
        updates.advance(identifier, 0)


@pytest.mark.parametrize("change", ["source", "operation", "device", "missing_receipt", "failed_receipt", "duplicate_receipt"])
def test_current_step_requires_exact_source_device_operations_and_complete_receipts(rollout, change):
    row = updates.create(body())
    target_operations = ["branding.repair"] if change == "operation" else ["module.update"]
    receipt = {"operation": target_operations[0], "status": "verified", "code": "verified", "evidence": {
        "identity_preserved": True, "configuration_preserved": True, "task_ready": True}}
    receipts = [] if change == "missing_receipt" else [receipt, deepcopy(receipt)] if change == "duplicate_receipt" else [receipt]
    if change == "failed_receipt":
        receipt["status"], receipt["code"] = "failed", "native_failed"
    rollout["insert_job"](row["id"], 0, device=OUTSIDER if change == "device" else LAB,
                          operations=target_operations, source_sha=OTHER_SOURCE if change == "source" else SOURCE,
                          state="verified", receipts=receipts)
    state = device(rollout)["maintenance"]
    state["inventory_revision"], state["last_seen"] = 2, rollout["clock"][0] + 10
    assert updates.get(row["id"])["can_advance"] is False
    with pytest.raises(support.Rejected):
        updates.advance(row["id"], 0)


@pytest.mark.parametrize("method", ["prepare", "apply", "advance"])
def test_source_drift_blocks_every_mutating_step(rollout, method):
    identifier, sha = prepared(rollout)
    verify_job(rollout, identifier)
    rollout["source"]["source_sha256"] = OTHER_SOURCE
    with pytest.raises(support.Rejected):
        getattr(updates, method)(identifier, 0, sha) if method == "apply" else getattr(updates, method)(identifier, 0)
    assert store.get(identifier)["index"] == 0 and rollout["calls"]["apply"] == []


def test_source_drift_disables_projected_advance(rollout):
    identifier, _ = prepared(rollout)
    verify_job(rollout, identifier)
    rollout["source"]["source_sha256"] = OTHER_SOURCE
    assert updates.get(identifier)["can_advance"] is False


@pytest.mark.parametrize("changes", [
    {"group_devices": [OUTSIDER]}, {"group_devices": [LAB]}, {"pilot_device": None},
    {"operations": ["module.update", "module.update"]}, {"operations": ["vpn.repair"]},
])
def test_invalid_or_cross_company_batch_never_builds(rollout, changes):
    with pytest.raises(support.Rejected):
        updates.create(body(**changes))
    assert store.list_rollouts() == [] and rollout["calls"]["build"] == []


def test_company_stage_requires_explicit_company(rollout):
    device(rollout, GROUP)["company_id"] = None
    with pytest.raises(support.Rejected):
        updates.create(body(company_id=None))


def test_company_move_after_create_blocks_planning_that_target(rollout):
    row = updates.create(body(operations=["module.update"]))
    store.change(row["id"], 0, "ready", next_position=2)
    device(rollout, GROUP)["company_id"] = OTHER_COMPANY
    with pytest.raises(support.Rejected):
        updates.prepare(row["id"], 2)
    assert rollout["calls"]["build"] == []


def test_stop_is_durable_even_if_cancel_raises_and_never_resumes(rollout, monkeypatch):
    identifier, sha = prepared(rollout)
    updates.apply(identifier, 0, sha)
    attempts = []

    def fail(device_id, *, expected_job_id=None):
        attempts.append(device_id)
        assert store.get(identifier)["state"] == "stopped"
        assert expected_job_id is not None
        raise RuntimeError("inert cancellation failure")

    monkeypatch.setattr(updates.maintenance, "cancel", fail)
    with pytest.raises(RuntimeError, match="inert cancellation failure"):
        updates.stop(identifier)
    assert store.get(identifier)["state"] == "stopped" and attempts == [LAB]
    with pytest.raises(RuntimeError, match="inert cancellation failure"):
        updates.stop(identifier)
    assert attempts == [LAB, LAB]
    for operation in (updates.prepare, updates.advance):
        with pytest.raises(support.Rejected):
            operation(identifier, 0)
    assert len(rollout["calls"]["build"]) == 1


@pytest.mark.parametrize("method", ["plan", "apply"])
def test_standard_python_errors_propagate_and_preserve_durable_intent(rollout, monkeypatch, method):
    row = updates.create(body())
    sha = None
    if method == "apply":
        sha = updates.prepare(row["id"], 0)["plan"]["plan_sha"]

    def fail(*args):
        raise RuntimeError("inert " + method + " failure")

    monkeypatch.setattr(updates.maintenance, method, fail)
    with pytest.raises(RuntimeError, match="inert " + method + " failure"):
        updates.prepare(row["id"], 0) if method == "plan" else updates.apply(row["id"], 0, sha)
    assert store.get(row["id"])["state"] == ("preparing" if method == "plan" else "applying")
    assert store.get(row["id"])["index"] == 0


@pytest.mark.parametrize("state", ["queued", "running"])
def test_expired_jobs_are_projected_blocked_without_mutating_database(rollout, state):
    identifier, _ = prepared(rollout)
    set_job(rollout, identifier, state=state, expires=rollout["clock"][0] - 1,
            lease_until=rollout["clock"][0] - 1 if state == "running" else None)
    before = db_snapshot(rollout)
    result = updates.get(identifier)
    assert result["state"] == "blocked" and result["can_advance"] is False
    assert db_snapshot(rollout) == before


def test_overview_and_get_are_read_only_before_and_after_rollout(rollout, monkeypatch):
    before = db_snapshot(rollout)
    assert updates.overview()["rollouts"] == []
    assert db_snapshot(rollout) == before
    identifier, _ = prepared(rollout)
    before = db_snapshot(rollout)

    def unexpected_mutation(*args, **kwargs):
        pytest.fail("read path attempted canonical maintenance mutation")

    monkeypatch.setattr(maintenance, "state", unexpected_mutation)
    updates.overview()
    updates.get(identifier)
    assert db_snapshot(rollout) == before


def test_schema4_remains_readable_by_previous_support_after_additive_rollout(rollout):
    before_version, _ = db_snapshot(rollout)
    assert before_version == 4
    row = updates.create(body())
    assert db_snapshot(rollout)[0] == 4
    with support._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 4
        assert conn.execute("SELECT id FROM helpnet_update_rollouts").fetchone()[0] == row["id"]


def test_operator_route_boundary_and_validation_never_dispatch(rollout):
    for port, address in ((8000, "127.0.0.1"), (8742, "10.203.77.131"), (8743, "127.0.0.1")):
        response = call(rollout["app"], "POST", "/api/helpnet/updates/rollouts", port=port,
                        address=address, host="127.0.0.1:8742", json=body())
        assert response.status_code == 403
    response = call(rollout["app"], "POST", "/api/helpnet/updates/rollouts", json=body(operations=["shell.run"]))
    assert response.status_code == 422
    assert store.list_rollouts() == [] and rollout["calls"]["build"] == []


def test_same_module_marker_without_source_receipt_is_unknown(rollout):
    result = updates.overview()
    assert result["devices"][0]["components"][0]["state"] == "unknown"
    device(rollout)["component_deliveries"] = {"module": {"source_sha256": OTHER_SOURCE, "created_at": rollout["clock"][0] - 1}}
    assert updates.overview()["devices"][0]["components"][0]["state"] == "update_available"
    device(rollout)["component_deliveries"]["module"]["source_sha256"] = SOURCE
    assert updates.overview()["devices"][0]["components"][0]["state"] == "current"


def test_first_result_check_only_records_fence_then_requires_later_natural_inventory(rollout):
    identifier, _ = prepared(rollout)
    verify_job(rollout, identifier, fresh=False)
    before = store.get(identifier)
    assert before["receipt_observed_at"] is None
    assert updates.get(identifier)["can_advance"] is True
    first = updates.advance(identifier, 0)
    assert first["index"] == 0 and first["receipt_observed_at"] == rollout["clock"][0]
    assert first["can_advance"] is False
    with pytest.raises(support.Rejected):
        updates.advance(identifier, 0)
    assert len(rollout["calls"]["build"]) == 1 and rollout["calls"]["apply"] == []
    # Canonical inventory revisions increase only when payload bytes change.
    # A byte-identical already-current module must pass with a later heartbeat.
    rollout["clock"][0] += 10
    state = device(rollout)["maintenance"]
    state["last_seen"] = rollout["clock"][0]
    assert state["inventory_revision"] == 1
    assert updates.get(identifier)["can_advance"] is True
    advanced = updates.advance(identifier, 0)
    assert advanced["index"] == 1 and advanced["receipt_observed_at"] is None
    assert len(rollout["calls"]["build"]) == 1 and rollout["calls"]["apply"] == []


def test_last_confirmed_target_completes_without_another_dispatch(rollout):
    identifier, _ = prepared(rollout, pilot_device=None, group_devices=[], operations=["module.update"])
    verify_job(rollout, identifier)
    completed = updates.advance(identifier, 0)
    assert completed["state"] == "completed" and completed["current"] is None
    assert updates.stop(identifier)["state"] == "completed"
    assert len(rollout["calls"]["build"]) == 1 and rollout["calls"]["apply"] == [] and rollout["calls"]["cancel"] == []


@pytest.mark.parametrize("column,value", [("specification", "{"), ("position", -1),
    ("created", float("inf")), ("receipt_observed_at", float("inf")),
    ("specification", json.dumps({"source_sha256": SOURCE, "operations": ["module.update"], "targets": [False]}))])
def test_corrupt_rollout_records_fail_closed_without_writes(rollout, column, value):
    row = updates.create(body())
    with support._connection(write=True) as conn:
        conn.execute("UPDATE helpnet_update_rollouts SET " + column + "=? WHERE id=?", (value, row["id"]))
    before = db_snapshot(rollout)
    for reader in (lambda: store.get(row["id"]), store.list_rollouts):
        with pytest.raises(support.Rejected) as error:
            reader()
        assert error.value.status == 503
    assert db_snapshot(rollout) == before


@pytest.mark.parametrize("corruption", ["json", "device", "request", "inventory", "receipt"])
def test_corrupt_step_records_cannot_project_or_dispatch(rollout, corruption):
    identifier, sha = prepared(rollout)
    row = store.get(identifier)
    with support._connection(write=True) as conn:
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE request_id=?", (store.step_request(identifier, 0),)).fetchone()
        plan = json.loads(job["plan_json"])
        if corruption == "json":
            encoded = "{"
        else:
            if corruption == "device":
                plan["device"] = OUTSIDER
            elif corruption == "request":
                plan["request_id"] = "e" * 32
            elif corruption == "inventory":
                plan["inventory_revision"] = -1
            encoded = maintenance.canonical(plan)
        conn.execute("UPDATE maintenance_jobs SET plan_json=?,receipts_json=? WHERE id=?",
                     (encoded, "null" if corruption == "receipt" else "[]", job["id"]))
    before = db_snapshot(rollout)
    with pytest.raises(support.Rejected) as error:
        updates.get(row["id"])
    assert error.value.status == 503
    with pytest.raises(support.Rejected):
        updates.apply(identifier, 0, sha)
    assert db_snapshot(rollout) == before and rollout["calls"]["apply"] == []


def test_exact_cancel_guard_does_not_cancel_a_newer_unrelated_job(rollout):
    identifier, _ = prepared(rollout)
    original = store.step_job(identifier, 0, LAB)
    set_job(rollout, identifier, state="verified")
    later = updates.create(body(request_id="2" * 32, operations=["branding.repair"], pilot_device=None, group_devices=[]))
    latest_id = rollout["insert_job"](later["id"], 0)
    before = db_snapshot(rollout)
    with pytest.raises(support.Rejected):
        maintenance.cancel(LAB, expected_job_id=original["id"])
    assert db_snapshot(rollout) == before
    result = maintenance.cancel(LAB, expected_job_id=latest_id)
    assert result["id"] == latest_id and result["state"] == "cancelled"
