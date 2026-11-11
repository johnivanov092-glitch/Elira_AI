"""The operator closes an unconfirmed attempt himself (owner's decision 10.11.2026); isolated fixtures only."""
from app.infrastructure.it_ops import maintenance as store, support
from test_helpnet_maintenance import CLAIM, REQUEST, call, fixture, offline_proof, receipts  # noqa: F401 (fixture)
from test_helpnet_support import DEVICE

URL = f"/api/helpnet/devices/{DEVICE}/maintenance"


def _unconfirmed(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"}).is_success
    assert fixture["bootstrap"](request_id=REQUEST).is_success
    proof = offline_proof(fixture)
    clock[0] += 3601
    job = store.state(DEVICE)["job"]
    assert job["state"] == "unconfirmed" and job["error"] == "receipt_unconfirmed"
    return clock, job, proof


def test_operator_close_ends_an_unconfirmed_attempt_and_frees_a_new_issue(fixture, monkeypatch):
    clock, job, proof = _unconfirmed(fixture, monkeypatch)
    # Before the close nothing frees the PC: neither cancel nor a new request.
    assert call(fixture["operator"], "DELETE", URL + "/job").json()["state"] == "unconfirmed"
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": "2" * 32, "kind": "initial_patch"}).status_code == 409

    closed = call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": job["id"]})
    assert closed.is_success and closed.json()["state"] == "failed" and closed.json()["error"] == "operator_closed"
    assert call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": job["id"]}).json() == closed.json()  # a repeat changes nothing

    # The closed package is dead: a late run gets no job, no authorization and no receipt.
    assert fixture["private"]("poll", proof).status_code == 409
    assert fixture["private"]("complete", fixture["identity"](job_id=job["id"], lease=CLAIM,
           receipts=receipts(job["operations"]))).status_code == 409
    assert store.state(DEVICE)["job"]["state"] == "failed"

    # And the operator can issue a fresh package at once.
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": "2" * 32, "kind": "initial_patch"}).is_success
    assert store.state(DEVICE)["job"]["state"] == "awaiting_receipt"


def test_operator_close_refuses_a_live_or_foreign_job(fixture, monkeypatch):
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"}).is_success
    live = store.state(DEVICE)["job"]
    assert live["state"] == "awaiting_receipt"
    assert call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": live["id"]}).status_code == 409
    assert call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": "maintenance-" + "0" * 32}).status_code == 409
    assert call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": live["id"]}, port=8000).status_code == 403
    assert store.state(DEVICE)["job"]["state"] == "awaiting_receipt"


def test_operator_close_drops_the_pending_registration_grant(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    support.revoke(DEVICE)
    assert call(fixture["operator"], "POST", URL + "/package-download",
                json={"request_id": REQUEST, "kind": "recovery", "operations": ["registration.refresh"]}).is_success
    with support._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_enrollments WHERE device=?", (DEVICE,)).fetchone()[0] == 1
    clock[0] += 3601
    job = store.state(DEVICE)["job"]
    assert job["state"] == "unconfirmed"
    assert call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": job["id"]}).json()["error"] == "operator_closed"
    with support._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_enrollments WHERE device=?", (DEVICE,)).fetchone()[0] == 0


def test_a_cancelled_package_the_pc_never_took_is_closed_at_once(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"}).is_success
    job = store.state(DEVICE)["job"]
    assert job["state"] == "awaiting_receipt" and job["attempt"] == 0
    assert call(fixture["operator"], "DELETE", URL + "/job").json()["state"] == "cancel_requested"
    # Still inside its hour the cancelled job blocks a new package; the operator ends it himself.
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": "2" * 32, "kind": "initial_patch"}).status_code == 409
    closed = call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": job["id"]})
    assert closed.is_success and closed.json()["state"] == "failed" and closed.json()["error"] == "operator_closed"
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": "2" * 32, "kind": "initial_patch"}).is_success


def test_a_cancelled_job_the_pc_is_reporting_on_is_not_closed_early(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    assert call(fixture["operator"], "POST", URL + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"}).is_success
    assert fixture["bootstrap"](request_id=REQUEST).is_success
    assert fixture["private"]("poll", offline_proof(fixture)).is_success      # the PC took the job: attempt 1
    job = store.state(DEVICE)["job"]
    assert job["attempt"] == 1
    assert call(fixture["operator"], "DELETE", URL + "/job").json()["state"] == "cancel_requested"
    assert call(fixture["operator"], "POST", URL + "/job/close", json={"job_id": job["id"]}).status_code == 409
    assert store.state(DEVICE)["job"]["state"] == "cancel_requested"
