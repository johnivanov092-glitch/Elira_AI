"""Retained initial credential issue and explicit cancelled-issuance repair."""
import json
import uuid

import pytest

from app.application.it_ops import helpnet_bootstrap as application
from app.infrastructure.it_ops import bootstrap, maintenance, support
from test_helpnet_maintenance import call, fixture
from test_helpnet_partial_initial_recovery import report, PATH
from test_helpnet_initial_failure import current_job, snapshot
from test_helpnet_support import DEVICE


def prepare(fixture, monkeypatch):
    body = report(fixture, monkeypatch)
    assert call(fixture["operator"], "POST", PATH, json=body).is_success
    request = "2" * 32
    application.maintenance.download(DEVICE, request, "initial_patch", ["registration.refresh", "module.update"])
    return request


def test_ready_credential_initial_recovery_gets_code_for_same_canonical_package(fixture, monkeypatch):
    request = prepare(fixture, monkeypatch)
    original = current_job()
    issued = application.issue(DEVICE, request)
    assert issued["issue"]["kind"] == "initial_patch"
    assert issued["issue"]["job_id"] == original["id"] and issued["issue"]["package_request_id"] == request
    assert current_job() == original
    assert len(fixture["built"]) == 2


def cancelled(fixture, monkeypatch):
    request = prepare(fixture, monkeypatch)
    maintenance.cancel(DEVICE, expected_job_id=current_job()["id"])
    with support._connection(write=True) as conn:
        bootstrap._schema(conn)
    job = current_job()
    arguments = {"job_id": job["id"], "plan_sha": job["plan_sha"], "row_sha256": maintenance.digest(maintenance.canonical(job)),
                 "operator_action": uuid.uuid4().hex}
    return request, job, arguments


def test_explicit_rearm_is_same_job_same_expiry_and_audited_without_client_receipt(fixture, monkeypatch):
    request, before, arguments = cancelled(fixture, monkeypatch)
    result = application.issue_after_operator_cancel(DEVICE, request, **arguments)
    after = current_job()
    assert result["code"] and result["issue"]["job_id"] == before["id"]
    assert after == {**before, "state": "awaiting_receipt"}
    assert result["issue"]["package_expires_at"] == before["expires"]
    with support._connection() as conn:
        events = conn.execute("SELECT body FROM events WHERE kind='bootstrap_issuance_resumed'").fetchall()
        assert len(events) == 1
        audit = json.loads(events[0][0])
        assert audit["before_state"] == "cancel_requested" and audit["before_row_sha256"] == arguments["row_sha256"]
        assert audit["native_execution_asserted"] is False and audit["origin"] == "operator_action"
    before_retry = snapshot()
    with pytest.raises(support.Rejected):
        application.issue_after_operator_cancel(DEVICE, request, **arguments)
    assert snapshot() == before_retry


@pytest.mark.parametrize("kind", ["attempt", "lease", "receipt", "inventory", "row_pin", "previous_credential"])
def test_changed_or_executed_state_cannot_rearm(fixture, monkeypatch, kind):
    request, job, arguments = cancelled(fixture, monkeypatch)
    with support._connection(write=True) as conn:
        if kind == "attempt":
            conn.execute("UPDATE maintenance_jobs SET attempt=1 WHERE id=?", (job["id"],))
        elif kind == "lease":
            conn.execute("UPDATE maintenance_jobs SET lease_hash='hash' WHERE id=?", (job["id"],))
        elif kind == "receipt":
            conn.execute("UPDATE maintenance_jobs SET receipts_json='[{}]' WHERE id=?", (job["id"],))
        elif kind == "inventory":
            conn.execute("INSERT INTO maintenance_inventory VALUES (?,1,'{}',0)", (DEVICE,))
        elif kind == "previous_credential":
            conn.execute("UPDATE maintenance_credentials SET token_hash='changed' WHERE device=?", (DEVICE,))
        else:
            arguments["row_sha256"] = "0" * 64
    before = snapshot()
    with pytest.raises(support.Rejected):
        application.issue_after_operator_cancel(DEVICE, request, **arguments)
    assert snapshot() == before


def test_any_previously_issued_code_blocks_operator_rearm(fixture, monkeypatch):
    request = prepare(fixture, monkeypatch)
    application.issue(DEVICE, request)
    maintenance.cancel(DEVICE, expected_job_id=current_job()["id"])
    job = current_job()
    before = snapshot()
    with pytest.raises(support.Rejected):
        application.issue_after_operator_cancel(DEVICE, request, job_id=job["id"], plan_sha=job["plan_sha"],
            row_sha256=maintenance.digest(maintenance.canonical(job)), operator_action=uuid.uuid4().hex)
    assert snapshot() == before
