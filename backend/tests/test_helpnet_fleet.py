"""Saved fleet reads and explicit windows must not probe or mutate any client."""
import asyncio
import hashlib
import json
import sqlite3
import time

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes import helpnet_fleet as routes
from app.application.it_ops import helpnet_fleet as service
from app.core import data_files
from app.infrastructure.db.connection import connect_sqlite
from app.infrastructure.it_ops import fleet, support


DEVICE = "client-" + "a" * 24
OTHER = "client-" + "b" * 24
ISSUED = "client-" + "c" * 24
INSTALL = "1" * 32
SOURCE = "b" * 64
TOKEN = "x" * 43


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(data_files, "DATA_DIR", tmp_path)
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)


def issue(identifier=DEVICE, address="10.203.77.131", *, register=True):
    support.issue(identifier, "Saved device", address, hashlib.sha256(TOKEN.encode()).hexdigest())
    if register:
        support.register(identifier, TOKEN, address, INSTALL, "LAB-" + identifier[-1].upper())


def inventory(identifier=DEVICE, *, seen=None, version="1-platform-v1", payload=None):
    payload = payload or {"version": 1, "capabilities": ["module.update"], "components": [{
        "component": "module", "status": "ok", "ownership": "owned", "version": version, "fingerprint": "a" * 64}]}
    with support._connection(write=True) as conn:
        conn.execute("INSERT OR REPLACE INTO maintenance_credentials VALUES (?,?,?,?,0)", (identifier, INSTALL, "0" * 64, time.time()))
        conn.execute("INSERT OR REPLACE INTO maintenance_inventory VALUES (?,?,?,?)", (identifier, 1, json.dumps(payload), seen or time.time()))


def job(identifier=DEVICE, *, state="verified", created=None, expires=None, lease=None, receipt="verified", source=SOURCE, suffix="1", mode="pull"):
    created = time.time() - 50 if created is None else created
    value = {"mode": mode, "operations": ["module.update"], "package": {"kind": "repair", "source_manifest_sha256": source}}
    receipts = [{"operation": "module.update", "status": receipt, "code": "verified" if receipt == "verified" else "native_failed",
                 "evidence": {"task_ready": True, "identity_preserved": True, "configuration_preserved": True}}]
    with support._connection(write=True) as conn:
        conn.execute("INSERT INTO maintenance_jobs(id,device,request_id,plan_json,plan_sha,state,created,expires,lease_until,attempt,receipts_json) "
                     "VALUES (?,?,?,?,?,?,?,?,?,1,?)", ("maintenance-" + suffix * 32, identifier, suffix * 32, json.dumps(value), "a" * 64,
                                                     state, created, created + 3600 if expires is None else expires, lease, json.dumps(receipts)))


def device(result, identifier=DEVICE):
    return next(row for row in result["devices"] if row["id"] == identifier)


def codes(row):
    return {item["code"] for item in row["issues"]}


def request(method="GET", path="/api/helpnet/fleet", *, address="127.0.0.1", port=8742, host="127.0.0.1:8742", **kwargs):
    app = FastAPI()
    app.include_router(routes.router)

    @app.middleware("http")
    async def bind_server(request, call_next):
        request.scope["server"] = ("127.0.0.1", port)
        return await call_next(request)

    async def send():
        transport = httpx.ASGITransport(app=app, client=(address, 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://" + host) as client:
            return await client.request(method, path, **kwargs)
    return asyncio.run(send())


def test_absent_db_read_does_not_create_directory(tmp_path, monkeypatch):
    target = tmp_path / "not-created"
    monkeypatch.setattr(data_files, "DATA_DIR", target)
    assert service.project(now=1000) == {"as_of": 1000, "folders": [], "devices": [], "companies": []}
    assert not target.exists()
    with pytest.raises(sqlite3.OperationalError):
        connect_sqlite(target / "missing.sqlite3", read_only=True)
    assert not target.exists()


def test_read_only_connector_rejects_writes_and_keeps_default_compatible(tmp_path):
    path = tmp_path / "read.sqlite3"
    with connect_sqlite(path) as conn:
        conn.execute("CREATE TABLE example(value TEXT)")
        conn.execute("INSERT INTO example VALUES ('saved')")
    conn = connect_sqlite(path, read_only=True)
    try:
        assert conn.execute("SELECT value FROM example").fetchone()[0] == "saved"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO example VALUES ('changed')")
    finally:
        conn.close()


def test_saved_projection_has_no_writes_and_does_not_expire_job():
    issue()
    now = time.time()
    inventory(seen=now - 20)
    job(state="queued", created=now - 4000, expires=now - 5)
    path = fleet.database_path()
    with support._connection() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = path.read_bytes()
    result = service.project(now=now)
    row = device(result)
    assert row["maintenance"]["state"] == "ready"
    assert row["maintenance"]["job"]["state"] == "expired"
    assert row["last_contact"]["source"] == "registration"
    assert path.read_bytes() == before
    conn = connect_sqlite(path, read_only=True)
    try:
        assert conn.execute("SELECT state FROM maintenance_jobs").fetchone()[0] == "queued"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='fleet_windows'").fetchone() is None
    finally:
        conn.close()


def test_contacts_are_success_timestamps_not_operator_or_alert_activity():
    issue()
    now = time.time()
    inventory(seen=now - 100)
    with support._connection(write=True) as conn:
        conn.execute("UPDATE devices SET last_receipt_at=?", (now - 1000,))
        conn.execute("INSERT INTO watches(device,started,until,next,last_ok,state,error) VALUES (?,?,?,?,?,'active','gap')", (DEVICE, now - 80, now + 100, now + 1, now - 50))
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,'alert','Operator error',?)", (DEVICE, now))
    row = device(service.project(now=now))
    assert row["last_contact"] == {"at": now - 50, "source": "watch"}
    assert row["unread"] == 1 and row["notify_unread"] == 1
    assert "watch_error" in codes(row)
    assert "contact_stale" not in codes(row)


def test_company_roots_descendants_and_literal_slash_names_are_distinct():
    issue()
    issue(OTHER, "10.203.77.132")
    root = support.create_folder("Literal / Company")
    child = support.create_folder("Accounts", root["id"])
    other = support.create_folder("Other")
    support.move_folder(DEVICE, child["id"])
    support.move_folder(OTHER, other["id"])
    result = service.project()
    assert device(result)["company_id"] == root["id"]
    assert device(result)["company_path"] == "Literal / Company / Accounts"
    assert next(row for row in result["companies"] if row["id"] == root["id"])["device_count"] == 1
    with pytest.raises(support.Rejected, match="корневой"):
        fleet.set_window("company", child["id"], 10, "test")
    with pytest.raises(support.Rejected):
        fleet.set_window("device", root["id"], 10, "test")


def test_windows_are_explicit_inherited_and_do_not_hide_evidence():
    issue()
    issue(OTHER, "10.203.77.132")
    root = support.create_folder("Company")
    child = support.create_folder("Office", root["id"])
    support.move_folder(DEVICE, child["id"])
    now = time.time()
    with support._connection(write=True) as conn:
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,'alert','saved alert',?)", (DEVICE, now))
    fleet.set_window("company", root["id"], 60, "Company work", now=now)
    fleet.set_window("device", DEVICE, 10, "Device work", now=now)
    result = service.project(now=now + 1)
    row = device(result)
    assert row["maintenance_window"] == {"until": now + 3600, "reason": "Company work", "scope": "company", "id": root["id"]}
    assert row["device_window"] == {"until": now + 600, "reason": "Device work", "scope": "device", "id": DEVICE}
    assert row["unread"] == 1 and row["notify_unread"] == 0
    assert "unread_alerts" in codes(row)
    assert device(result, OTHER)["maintenance_window"] is None
    fleet.clear_window("device", DEVICE)
    row = device(service.project(now=now + 1))
    assert row["device_window"] is None
    assert row["maintenance_window"]["scope"] == "company" and row["notify_unread"] == 0
    fleet.set_window("device", DEVICE, 10, "Device work", now=now)
    fleet.clear_window("company", root["id"])
    assert device(service.project(now=now + 1))["maintenance_window"]["reason"] == "Device work"
    assert device(service.project(now=now + 601))["notify_unread"] == 1
    assert device(service.project(now=now + 601))["maintenance_window"] is None
    with support._connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM fleet_windows").fetchone()[0] == 1


def test_ungrouped_window_does_not_cross_into_root_company():
    issue()
    issue(OTHER, "10.203.77.132")
    root = support.create_folder("Company")
    support.move_folder(OTHER, root["id"])
    fleet.set_window("company", None, 5, "New PCs")
    result = service.project()
    assert device(result)["maintenance_window"]["reason"] == "New PCs"
    assert device(result, OTHER)["maintenance_window"] is None


def test_revoked_and_retiring_hidden_but_issued_saved_device_needs_registration():
    issue()
    issue(OTHER, "10.203.77.132")
    issue(ISSUED, "10.203.77.133", register=False)
    support.revoke(DEVICE)
    with support._connection(write=True) as conn:
        conn.execute("INSERT INTO disconnections VALUES (?,'pending',NULL,?)", (OTHER, time.time()))
    result = service.project()
    assert [row["id"] for row in result["devices"]] == [ISSUED]
    assert {"registration_required", "contact_unknown", "module_not_ready"} <= codes(device(result, ISSUED))
    for identifier in (DEVICE, OTHER):
        with pytest.raises(support.Rejected) as error:
            fleet.set_window("device", identifier, 5, "blocked")
        assert error.value.status == 410


def test_disk_saved_value_age_and_malformed_evidence():
    issue()
    now = time.time()
    with support._connection(write=True) as conn:
        for payload, stamp in [({"hostname": "LAB-A", "free_bytes": 123}, now - 86401),
                               ({"hostname": "LAB-A", "free_bytes": True}, now),
                               ({"hostname": "LAB-A", "free_bytes": -1}, now),
                               ({"hostname": "LAB-A", "free_bytes": 42}, float("inf"))]:
            conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,'evidence',?,?)", (DEVICE, json.dumps(payload), stamp))
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,'evidence','{\"free_bytes\": broken',?)", (DEVICE, now))
    row = device(service.project(now=now))
    assert row["disk"] == {"free_bytes": 123, "observed_at": now - 86401}
    assert {"disk_stale", "disk_low"} <= codes(row)


@pytest.mark.parametrize("payload", ["broken", "NaN", '{"version":1,"components":[{"component":"module","status":[]}],"capabilities":[]}',
    '{"version":1,"components":[],"capabilities":[{}]}'])
def test_corrupt_inventory_and_future_contact_do_not_break_response(payload):
    issue()
    inventory()
    now = time.time()
    with support._connection(write=True) as conn:
        conn.execute("UPDATE devices SET last_receipt_at=?", (float("inf"),))
        conn.execute("UPDATE maintenance_inventory SET payload=?,last_seen=?", (payload, now + 600))
    row = device(service.project(now=now))
    assert row["last_contact"] is None
    assert {"inventory_invalid", "contact_unknown"} <= codes(row)
    json.dumps(row, allow_nan=False)


def test_cycles_are_bounded_and_not_suppressed_by_ungrouped_window():
    issue()
    first = support.create_folder("First")
    second = support.create_folder("Second", first["id"])
    support.move_folder(DEVICE, second["id"])
    with support._connection(write=True) as conn:
        conn.execute("UPDATE support_folders SET parent_id=? WHERE id=?", (second["id"], first["id"]))
    fleet.set_window("company", None, 5, "ungrouped")
    row = device(service.project())
    assert "folder_invalid" in codes(row)
    assert row["maintenance_window"] is None


def test_deliveries_only_use_verified_receipts_and_truthful_plan_created_time():
    issue()
    now = time.time()
    job(created=now - 10000, expires=now - 5000)
    job(created=now - 100, state="failed", receipt="failed", suffix="2")
    job(created=now - 10, state="verified", source="invalid", suffix="3")
    row = device(service.project(now=now))
    assert row["component_deliveries"] == {"module": {"source_sha256": SOURCE, "created_at": now - 10000, "job_id": "maintenance-" + "1" * 32}}
    assert "verified_at" not in str(row["component_deliveries"])


def test_expired_lease_is_projected_without_state_write():
    issue()
    now = time.time()
    job(state="running", lease=now - 1)
    row = device(service.project(now=now))
    assert row["maintenance"]["job"]["state"] == "unconfirmed"
    assert "maintenance_unconfirmed" in codes(row)
    with support._connection() as conn:
        assert conn.execute("SELECT state FROM maintenance_jobs").fetchone()[0] == "running"


def test_stale_contact_is_distinct_from_absent_maintenance_module():
    issue()
    now = time.time()
    with support._connection(write=True) as conn:
        conn.execute("UPDATE devices SET last_receipt_at=?", (now - 901,))
    result = service.project(now=now)
    row = device(result)
    assert row["last_contact"]["source"] == "registration"
    assert {"contact_stale", "module_not_ready"} <= codes(row)
    assert "module_stale" not in codes(row)
    assert result["companies"][0]["stale_count"] == 1


def test_malformed_job_receipts_and_nonfinite_window_fail_closed():
    issue()
    job()
    fleet.set_window("device", DEVICE, 5, "window")
    with support._connection(write=True) as conn:
        conn.execute("UPDATE maintenance_jobs SET receipts_json=?", (json.dumps([{"operation": "module.update", "status": [], "code": "verified", "evidence": {}}]),))
        conn.execute("UPDATE fleet_windows SET until=?", (float("inf"),))
    row = device(service.project())
    assert row["maintenance"]["job"] is None
    assert row["component_deliveries"] == {}
    assert "maintenance_job_invalid" in codes(row)
    assert row["maintenance_window"] is None
    json.dumps(row, allow_nan=False)


def test_snapshot_refuses_unknown_schema_without_migration():
    issue()
    with support._connection(write=True) as conn:
        conn.execute("PRAGMA user_version=3")
    with pytest.raises(support.Rejected) as error:
        fleet.snapshot()
    assert error.value.status == 503
    conn = connect_sqlite(fleet.database_path(), read_only=True)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        conn.close()


def test_jobs_are_bounded_and_old_delivery_becomes_unknown():
    issue()
    now = time.time()
    with support._connection(write=True) as conn:
        for position in range(65):
            suffix = f"{position:032x}"
            plan = {"mode": "pull", "operations": ["module.update"], "package": {"kind": "repair", "source_manifest_sha256": SOURCE if position == 0 else "invalid"}}
            receipts = [{"operation": "module.update", "status": "verified", "code": "verified",
                         "evidence": {"task_ready": True, "identity_preserved": True, "configuration_preserved": True}}]
            conn.execute("INSERT INTO maintenance_jobs(id,device,request_id,plan_json,plan_sha,state,created,expires,receipts_json) "
                         "VALUES (?,?,?,?,?,'verified',?,?,?)", ("maintenance-" + suffix, DEVICE, suffix, json.dumps(plan), "a" * 64,
                                                                now - 1000 + position, now + 1000, json.dumps(receipts)))
    assert len(fleet.snapshot()["jobs"]) == 64
    assert device(service.project(now=now))["component_deliveries"] == {}


@pytest.mark.parametrize("corruption", ["cross_operation", "missing_receipt", "duplicate_receipt", "cross_device", "failed_receipt"])
def test_verified_delivery_requires_exact_device_and_operation_receipt_set(corruption):
    issue()
    job()
    with support._connection(write=True) as conn:
        row = conn.execute("SELECT plan_json,receipts_json FROM maintenance_jobs").fetchone()
        plan = json.loads(row["plan_json"])
        receipts = json.loads(row["receipts_json"])
        if corruption == "cross_operation":
            receipts[0]["operation"] = "branding.repair"
        elif corruption == "missing_receipt":
            plan["operations"].append("branding.repair")
        elif corruption == "duplicate_receipt":
            receipts.append(receipts[0])
        elif corruption == "cross_device":
            plan["device"] = OTHER
        else:
            receipts[0]["status"] = "failed"
            receipts[0]["code"] = "native_failed"
        conn.execute("UPDATE maintenance_jobs SET plan_json=?,receipts_json=?", (json.dumps(plan), json.dumps(receipts)))
    row = device(service.project())
    assert row["component_deliveries"] == {}
    assert "maintenance_job_invalid" in codes(row)


@pytest.mark.parametrize("options", [{"address": "10.203.77.131"}, {"port": 8743}, {"host": "localhost:8743"}])
def test_fleet_operator_envelope(options):
    assert request(**options).status_code == 403


def test_fleet_routes_windows_validation_and_no_implicit_writes():
    issue()
    assert request().status_code == 200
    assert request("PUT", "/api/helpnet/fleet/windows", json={"scope": "device", "id": DEVICE, "minutes": 5, "reason": "planned"}).status_code == 200
    assert request("DELETE", "/api/helpnet/fleet/windows?scope=device&id=" + DEVICE).json()["cleared"] is True
    for body in [dict(scope="device", id=DEVICE, minutes=True), dict(scope="device", id=DEVICE, minutes=0),
                 dict(scope="device", id=DEVICE, minutes=1441), dict(scope="device", id=DEVICE, minutes=5, reason="\nunsafe"),
                 dict(scope="device", id=DEVICE, minutes=5, unexpected="x")]:
        assert request("PUT", "/api/helpnet/fleet/windows", json=body).status_code == 422
