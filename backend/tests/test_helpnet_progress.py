"""Bounded authenticated progress: isolated DB and inert packages, never a real PC."""
import copy
import json
import sqlite3

import pytest

from app.application.it_ops import helpnet_fleet
from app.core import data_files
from app.infrastructure.it_ops import maintenance as store, support
from test_helpnet_maintenance import CLAIM, DEVICE, fixture, call, inventory, plan_apply, receipts


@pytest.fixture
def active(fixture, monkeypatch):
    monkeypatch.setattr(data_files, "DATA_DIR", fixture["data"])
    fixture["ready"]()
    plan, _ = plan_apply(fixture, ["registration.refresh", "branding.repair", "module.update"])
    claim = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory()))
    assert claim.is_success, claim.text
    fixture["plan"] = plan
    return fixture


def payload(active, ordinal=0):
    plan = active["plan"]
    return {"version": 1, "job_id": plan["id"], "plan_sha": plan["plan_sha"],
            "phase": "package" if ordinal == 0 else "operation", "ordinal": ordinal,
            "operation": plan["operations"][ordinal - 1] if ordinal else None,
            "receipts": receipts(plan["operations"][:ordinal - 1]) if ordinal else []}


def poll(active, value=None, **changes):
    return active["private"]("poll", active["identity"](claim=CLAIM, **({"progress": value} if value is not None else {}), **changes))


def saved(active):
    with sqlite3.connect(active["data"] / "helpnet_support.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_job_progress'").fetchone()
        rows = [dict(row) for row in conn.execute("SELECT * FROM maintenance_job_progress")] if table else []
        job = dict(conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (active["plan"]["id"],)).fetchone())
        return table is not None, rows, job, conn.execute("PRAGMA user_version").fetchone()[0]


def test_legacy_poll_no_table_no_progress_and_capability(active):
    assert poll(active).json()["progress_protocol"] == 1
    assert saved(active)[0] is False
    assert "progress" not in store.state(DEVICE)["job"]
    assert "progress" not in helpnet_fleet.project()["devices"][0]["maintenance"]["job"]


def test_progress_timestamps_idempotency_and_authoritative_completion(active, monkeypatch):
    before = saved(active)[2]
    now = store.time.time()
    monkeypatch.setattr(store.time, "time", lambda: now)
    assert poll(active, payload(active)).is_success
    first = store.state(DEVICE)["job"]["progress"]
    assert first == {"version": 1, "phase": "package", "ordinal": 0, "operation": None, "total": 3,
                     "receipts": [], "first_received_at": now, "phase_received_at": now, "last_received_at": now}
    now += 1
    assert poll(active, payload(active)).is_success
    repeated = store.state(DEVICE)["job"]["progress"]
    assert repeated["first_received_at"] == repeated["phase_received_at"] == first["first_received_at"]
    assert repeated["last_received_at"] == now
    now += 1
    assert poll(active, payload(active, 1)).is_success
    now += 1
    assert poll(active, payload(active, 2)).is_success
    result = store.state(DEVICE)["job"]
    assert result["state"] == "running" and result["receipts"] == []
    assert result["progress"]["ordinal"] == 2
    assert result["progress"]["receipts"][0]["operation"] == "registration.refresh"
    assert result["progress"]["phase_received_at"] == now
    assert result["lease_until"] == before["lease_until"] and result["expires"] == before["expires"]
    assert saved(active)[3] == 4 and len(saved(active)[1]) == 1
    response = active["private"]("complete", active["identity"](job_id=active["plan"]["id"], lease=CLAIM,
                                                               receipts=receipts(active["plan"]["operations"])))
    assert response.is_success and response.json()["state"] == "verified"
    final = store.state(DEVICE)["job"]
    assert final["state"] == "verified" and len(final["receipts"]) == 3


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"ordinal": True}, {"ordinal": -1}, {"ordinal": 8},
    {"ordinal": 1.0}, {"phase": "native"}, {"operation": "arbitrary.command"},
    {"command": "not-allowed"}, {"job_id": "maintenance-" + "0" * 32}, {"plan_sha": "0" * 64},
    {"phase": "operation", "ordinal": 1, "operation": "module.update"},
    {"phase": "package", "ordinal": 1},
])
def test_invalid_binding_schema_and_order_create_no_table(active, change):
    value = payload(active)
    value.update(change)
    response = poll(active, value)
    assert response.status_code in {409, 422}, response.text
    assert saved(active)[0] is False


@pytest.mark.parametrize("identity", [{"credential": "x" * 43}, {"installation": "0" * 32}, {"claim": "x" * 43}])
def test_wrong_identity_claim_cannot_create_table(active, identity):
    body = active["identity"](claim=CLAIM, progress=payload(active))
    body.update(identity)
    response = active["private"]("poll", body)
    assert response.status_code in {403, 409}, response.text
    assert saved(active)[0] is False


def test_wrong_ip_cannot_create_table(active):
    response = call(active["registrar"], "POST", "/maintenance/poll", port=8743, tls=True,
                    address="10.203.77.254", json=active["identity"](claim=CLAIM, progress=payload(active)))
    assert response.status_code == 403
    assert saved(active)[0] is False


def test_prefix_is_exact_and_immutable_atomic(active):
    assert poll(active, payload(active, 2)).is_success
    before = saved(active)
    backwards = poll(active, payload(active, 1))
    assert backwards.status_code == 409
    conflict = payload(active, 2)
    conflict["receipts"][0]["evidence"]["identity_preserved"] = False
    assert poll(active, conflict).status_code == 409
    conflict = payload(active, 3)
    conflict["receipts"][0]["evidence"]["identity_preserved"] = False
    assert poll(active, conflict).status_code == 409
    wrong_prefix = payload(active, 2)
    wrong_prefix["receipts"][0]["operation"] = "branding.repair"
    assert poll(active, wrong_prefix).status_code == 422
    duplicate = payload(active, 3)
    duplicate["receipts"][1] = copy.deepcopy(duplicate["receipts"][0])
    assert poll(active, duplicate).status_code == 422
    assert saved(active) == before


@pytest.mark.parametrize("state", ["cancel_requested", "unconfirmed", "verified", "failed", "cancelled"])
def test_closed_or_cancelled_job_accepts_no_progress_and_does_not_revive(active, state):
    with support._connection(write=True) as conn:
        conn.execute("UPDATE maintenance_jobs SET state=? WHERE id=?", (state, active["plan"]["id"]))
    before = saved(active)[2]
    response = poll(active, payload(active, 1))
    assert response.is_success, response.text
    if state in {"cancel_requested", "unconfirmed"}:
        assert response.json()["allowed_operations"] == []
    assert saved(active)[0] is False and saved(active)[2] == before


def test_expired_lease_cannot_be_renewed_by_progress(active, monkeypatch):
    before = saved(active)[2]
    monkeypatch.setattr(store.time, "time", lambda: before["lease_until"] + 1)
    response = poll(active, payload(active, 1))
    assert response.is_success and response.json()["allowed_operations"] == []
    after = saved(active)[2]
    assert after["state"] == "unconfirmed"
    assert after["lease_until"] == before["lease_until"] and after["expires"] == before["expires"]
    assert saved(active)[0] is False


def test_fleet_projection_sanitizes_progress_and_is_read_only(active):
    value = payload(active, 2)
    value["receipts"][0]["evidence"]["version"] = "private arbitrary string"
    assert poll(active, value).is_success
    before = saved(active)
    result = helpnet_fleet.project()
    job = result["devices"][0]["maintenance"]["job"]
    assert job["progress"]["ordinal"] == 2
    assert "private arbitrary string" not in json.dumps(job["progress"])
    assert saved(active) == before
    with support._connection(write=True) as conn:
        conn.execute("UPDATE maintenance_job_progress SET last_received_at=first_received_at-1")
    result = helpnet_fleet.project()
    assert "progress" not in result["devices"][0]["maintenance"]["job"]
    assert "maintenance_progress_invalid" in {issue["code"] for issue in result["devices"][0]["issues"]}


def test_module_source_proof_optional_validated_and_projected(fixture, monkeypatch):
    monkeypatch.setattr(data_files, "DATA_DIR", fixture["data"])
    fixture["ready"]()
    value = inventory()
    value["module_source_sha256"] = "a" * 64
    response = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value))
    assert response.is_success
    assert store.state(DEVICE)["module_source_sha256"] == "a" * 64
    assert helpnet_fleet.project()["devices"][0]["maintenance"]["module_source_sha256"] == "a" * 64
    for status, ownership in [("broken", "owned"), ("ok", "foreign")]:
        invalid = copy.deepcopy(value)
        module = next(item for item in invalid["components"] if item["component"] == "module")
        module.update(status=status, ownership=ownership)
        assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=invalid)).status_code == 422
    value["module_source_sha256"] = "invalid"
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value)).status_code == 422
    legacy = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory()))
    assert legacy.is_success and "module_source_sha256" not in store.state(DEVICE)
