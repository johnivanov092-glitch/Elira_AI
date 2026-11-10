"""Real isolated HTTP/SQLite incident lifecycle; no client, host, Kit or native execution."""
import json
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from app.infrastructure.it_ops import maintenance as store, support
from test_helpnet_maintenance import CLAIM, CREDENTIAL, REQUEST, call, fixture, write_json
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN


def prepare(fixture):
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                    json={"request_id": REQUEST, "kind": "initial_patch"})
    assert response.is_success, response.text
    with support._connection() as conn:
        job = dict(conn.execute("SELECT * FROM maintenance_jobs WHERE device=?", (DEVICE,)).fetchone())
    value = json.loads(job["plan_json"])
    return {"protocol": 1, "device": DEVICE, "installation": HANDLE, "grant": TOKEN, "request_id": REQUEST,
            "manifest_sha256": value["manifest_sha256"], "request_sha256": value["package"]["request_sha256"],
            "journal_sha256": "b" * 64, "phase": "prepared", "code": "precondition_changed", "native_exit_code": 1,
            "native_started_at": int(job["created"]) + 1, "native_finished_at": int(job["created"]) + 2,
            "identity_preserved": True, "configuration_preserved": True, "module_absent": True,
            "no_active_child": True, "capture_complete": True}


def snapshot():
    with support._connection() as conn:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')] for table in tables}


def current_job():
    with support._connection() as conn:
        return dict(conn.execute("SELECT * FROM maintenance_jobs WHERE device=? ORDER BY created DESC,rowid DESC LIMIT 1", (DEVICE,)).fetchone())


def test_late_initial_failure_is_negative_data_only_and_preserves_v4_schema(fixture, monkeypatch):
    body = prepare(fixture)
    before_job, before = current_job(), snapshot()
    with support._connection() as conn:
        schema = [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY name")]
    monkeypatch.setattr(store.time, "time", lambda: before_job["expires"] + 3600)
    response = fixture["private"]("initial-failure", body)
    assert response.json() == {"protocol": 1, "device": DEVICE, "job_id": before_job["id"], "state": "failed", "error": "initial_bootstrap_failed"}
    after_job, after = current_job(), snapshot()
    assert {key: value for key, value in after_job.items() if key not in {"state", "error", "finalization_json"}} == {
        key: value for key, value in before_job.items() if key not in {"state", "error", "finalization_json"}}
    assert {key: value for key, value in before.items() if key != "maintenance_jobs"} == {
        key: value for key, value in after.items() if key != "maintenance_jobs"}
    proof = json.loads(after_job["finalization_json"])["initial_failure"]
    assert proof["proof"] == {key: value for key, value in body.items() if key != "grant"}
    assert proof["proof_sha256"] == store.digest(store.canonical(proof["proof"]))
    assert TOKEN not in after_job["finalization_json"] and CREDENTIAL not in after_job["finalization_json"]
    assert after_job["receipts_json"] == "[]" and after_job["attempt"] == 0 and after_job["lease_hash"] is None
    with support._connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY name")] == schema
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_identical_negative_proof_is_immutable_idempotent_even_after_source_changes(fixture):
    body = prepare(fixture)
    first = fixture["private"]("initial-failure", body)
    assert first.is_success
    before = snapshot()
    source = fixture["root"] / "scripts/build-endpoint-update.py"
    source.write_bytes(source.read_bytes() + b"# new source publication\n")
    assert fixture["private"]("initial-failure", body).json() == first.json()
    assert fixture["private"]("initial-failure", {**body, "journal_sha256": "c" * 64}).status_code == 409
    assert snapshot() == before


def test_closed_initial_rid_cannot_bootstrap_and_a_new_explicit_patch_is_required(fixture):
    body = prepare(fixture)
    assert fixture["private"]("initial-failure", body).is_success
    assert fixture["bootstrap"](request_id=REQUEST).status_code == 409
    fresh = "2" * 32
    assert call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                json={"request_id": fresh, "kind": "initial_patch"}).is_success
    before = snapshot()
    assert fixture["private"]("initial-failure", body).status_code == 409
    assert snapshot() == before
    assert fixture["bootstrap"](request_id=fresh).is_success


@pytest.mark.parametrize("change", [
    {"grant": "z" * 43}, {"installation": "0" * 32}, {"device": "client-" + "0" * 24},
])
def test_current_registration_identity_is_required(fixture, change):
    body = prepare(fixture)
    before = snapshot()
    assert fixture["private"]("initial-failure", {**body, **change}).status_code == 403
    assert snapshot() == before


def test_registration_revocation_and_full_retirement_are_not_undone(fixture):
    body = prepare(fixture)
    support.revoke(DEVICE)
    before = snapshot()
    assert fixture["private"]("initial-failure", body).status_code == 403
    assert snapshot() == before
    support.retire(DEVICE, TOKEN, ADDRESS, HANDLE, full=True)
    before = snapshot()
    assert fixture["private"]("initial-failure", body).status_code == 403
    assert snapshot() == before


@pytest.mark.parametrize("change", [
    {"manifest_sha256": "0" * 64}, {"request_sha256": "0" * 64}, {"request_id": "0" * 32},
    {"native_started_at": 1, "native_finished_at": 2},
])
def test_other_artifacts_requests_and_attempt_times_cannot_close_job(fixture, change):
    body = prepare(fixture)
    before = snapshot()
    assert fixture["private"]("initial-failure", {**body, **change}).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("kind", ["early_start", "late_start", "future_finish"])
def test_time_evidence_is_bounded_by_the_original_execution_window_and_server_clock(fixture, monkeypatch, kind):
    body = prepare(fixture)
    job = current_job()
    now = job["created"] + 100 if kind == "future_finish" else job["expires"] + 1000
    monkeypatch.setattr(store.time, "time", lambda: now)
    if kind == "early_start":
        body["native_started_at"] = int(job["created"]) - 61
    elif kind == "late_start":
        body["native_started_at"] = int(job["expires"]) + 1
    else:
        body["native_started_at"] = int(now) + 60
    body["native_finished_at"] = body["native_started_at"] + 1
    before = snapshot()
    assert fixture["private"]("initial-failure", body).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("change", [
    {"native_exit_code": 0}, {"native_exit_code": True}, {"native_exit_code": 2147483648},
    {"native_started_at": 1.5}, {"native_finished_at": "nan"},
    {"native_started_at": 1000, "native_finished_at": 999},
    {"native_started_at": 1, "native_finished_at": 662},
    {"phase": "local_complete"}, {"code": "interrupted"}, {"code": "verified"},
    {"capture_complete": False}, {"no_active_child": False}, {"module_absent": False},
    {"identity_preserved": False}, {"configuration_preserved": False}, {"capture_complete": 1},
    {"credential": CREDENTIAL},
])
def test_unknown_incomplete_or_successful_attempts_are_rejected_without_secret_echo(fixture, change):
    body = prepare(fixture)
    before = snapshot()
    response = fixture["private"]("initial-failure", {**body, **change})
    assert response.status_code == 422
    assert TOKEN not in response.text and CREDENTIAL not in response.text
    assert snapshot() == before


@pytest.mark.parametrize("kind", ["zip", "ledger", "source", "binding"])
def test_actual_immutable_factory_proof_is_required(fixture, kind):
    body = prepare(fixture)
    job = current_job()
    value = json.loads(job["plan_json"])
    if kind == "zip":
        path = fixture["root"] / value["package"]["path"]
        path.write_bytes(path.read_bytes() + b"drift")
    elif kind == "ledger":
        path = fixture["root"] / "secrets/maintenance/ledger" / (REQUEST + ".json")
        path.write_bytes(path.read_bytes() + b"\n")
    elif kind == "source":
        path = fixture["root"] / "scripts/build-endpoint-update.py"
        path.write_bytes(path.read_bytes() + b"# drift\n")
    else:
        path = fixture["root"] / "clients.json"
        rows = json.loads(path.read_text())
        rows[0]["package_revision"] = 2
        write_json(path, rows)
    before = snapshot()
    assert fixture["private"]("initial-failure", body).status_code in {409, 503}
    assert snapshot() == before


@pytest.mark.parametrize("kind", ["credential", "disabled_credential", "inventory", "lease", "terminal", "foreign_lifecycle", "unknown_lifecycle"])
def test_bound_leased_terminal_and_other_lifecycle_jobs_are_not_adopted(fixture, kind):
    body = prepare(fixture)
    if "credential" in kind:
        assert fixture["bootstrap"](request_id=REQUEST).is_success
    with support._connection(write=True) as conn:
        if kind == "disabled_credential":
            conn.execute("UPDATE maintenance_credentials SET disabled=1")
        elif kind == "inventory":
            conn.execute("INSERT INTO maintenance_inventory VALUES (?,1,'{}',0)", (DEVICE,))
        elif kind == "lease":
            conn.execute("UPDATE maintenance_jobs SET attempt=1,lease_hash=?,lease_until=expires", (store.digest(CLAIM),))
        elif kind == "terminal":
            conn.execute("UPDATE maintenance_jobs SET state='verified'")
        elif kind == "foreign_lifecycle":
            conn.execute("UPDATE maintenance_jobs SET finalization_json=?", ('{"other":{}}',))
        elif kind == "unknown_lifecycle":
            conn.execute("UPDATE maintenance_jobs SET finalization_json='[]'")
    before = snapshot()
    assert fixture["private"]("initial-failure", body).status_code == 409
    assert snapshot() == before


def test_failed_rid_bootstrap_still_authenticates_before_revealing_its_state(fixture):
    body = prepare(fixture)
    assert fixture["private"]("initial-failure", body).is_success
    assert fixture["private"]("bootstrap", fixture["identity"](grant="z" * 43, request_id=REQUEST)).status_code == 403
    assert fixture["bootstrap"](request_id=REQUEST).status_code == 409
    assert fixture["bootstrap"]().is_success
    assert fixture["bootstrap"](request_id=REQUEST).status_code == 409  # Even the same-credential shortcut cannot reopen it.


def test_negative_reports_require_the_existing_direct_private_tls_envelope(fixture):
    body = prepare(fixture)
    before = snapshot()
    path = "/maintenance/initial-failure"
    assert call(fixture["registrar"], "POST", path, port=8743, tls=False, address=ADDRESS, json=body).status_code == 403
    assert call(fixture["registrar"], "POST", path, port=8743, tls=True, address="10.203.77.135", json=body).status_code == 403
    assert fixture["private"]("initial-failure", body, headers={"X-Forwarded-For": ADDRESS}).status_code == 403
    assert call(fixture["operator"], "POST", path, json=body).status_code == 404
    assert snapshot() == before


def test_competing_negative_reports_are_serialized_without_overwriting_proof(fixture):
    body = prepare(fixture)
    barrier = threading.Barrier(2)
    bodies = [body, {**body, "journal_sha256": "c" * 64}]

    def submit(item):
        barrier.wait(timeout=5)
        return fixture["private"]("initial-failure", item)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, bodies))
    assert sorted(result.status_code for result in results) == [200, 409]
    winner = bodies[next(index for index, result in enumerate(results) if result.is_success)]
    proof = json.loads(current_job()["finalization_json"])["initial_failure"]["proof"]
    assert proof == {key: value for key, value in winner.items() if key != "grant"}
    assert fixture["private"]("initial-failure", winner).status_code == 200


def test_identical_concurrent_reports_record_one_stable_negative_incident(fixture):
    body = prepare(fixture)
    barrier = threading.Barrier(2)

    def submit(_):
        barrier.wait(timeout=5)
        return fixture["private"]("initial-failure", body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert all(result.is_success for result in results)
    assert results[0].json() == results[1].json()
    before = snapshot()
    assert fixture["private"]("initial-failure", body).json() == results[0].json()
    assert snapshot() == before
