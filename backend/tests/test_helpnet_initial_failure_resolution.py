"""Explicit operator attestation; isolated HTTP/SQLite, no client or real Kit calls."""
import json
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from app.infrastructure.it_ops import maintenance as store, support
from test_helpnet_initial_failure import prepare, snapshot, current_job
from test_helpnet_maintenance import CLAIM, CREDENTIAL, REQUEST, call, fixture, write_json
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN


PATH = f"/api/helpnet/devices/{DEVICE}/maintenance/initial-failure-resolution"


def evidence(fixture):
    original = prepare(fixture)
    job = current_job()
    value = json.loads(job["plan_json"])
    with support._connection() as conn:
        hostname = support._device(conn, DEVICE)["hostname"]
    body = {"protocol": 2, "origin": "operator_attestation", "reason": "native_failed_unknown", "phase": "journal_absent",
            "installation": HANDLE, "hostname": hostname, "job_id": job["id"], "request_id": REQUEST,
            "plan_sha": job["plan_sha"], "package_sha256": value["package"]["sha256"],
            "manifest_sha256": value["manifest_sha256"], "request_sha256": value["package"]["request_sha256"],
            "source_manifest_sha256": value["package"]["source_manifest_sha256"],
            "native_exit_code": 1, "native_started_at": original["native_started_at"],
            "native_process_started_at": original["native_started_at"], "native_finished_at": original["native_finished_at"],
            "native_pid": 1001, "capture_complete": True, "observed_at": original["native_finished_at"] + 1,
            "reports": {"native_and_absence_sha256": "a" * 64, "preflight_sha256": "b" * 64, "acl_repair_sha256": "c" * 64},
            "observations": {"identity_preserved": True, "configuration_bindings_preserved": True,
                             "package_files_verified": True, "prepared_journal_absent": True, "local_journal_absent": True,
                             "migration_journal_absent": True, "module_absent": True, "module_context_absent": True,
                             "module_escrow_absent": True, "legacy_state_preserved": True,
                             "maintenance_task": "query_unavailable", "preflight_status": "all_checked_prewrite_conditions_passed"}}
    return original, body


def resolve(fixture, body, **kwargs):
    return call(fixture["operator"], "POST", PATH, json=body, **kwargs)


@pytest.mark.parametrize("state", ["awaiting_receipt", "cancel_requested", "unconfirmed"])
def test_operator_resolution_closes_only_exact_incident_without_inventing_receipts(fixture, monkeypatch, state):
    _, body = evidence(fixture)
    with support._connection(write=True) as conn:
        conn.execute("UPDATE maintenance_jobs SET state=?", (state,))
        schema = [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY name")]
    before_job, before = current_job(), snapshot()
    monkeypatch.setattr(store.time, "time", lambda: before_job["expires"] + 3600)
    response = resolve(fixture, body)
    assert response.status_code == 200, response.text
    assert response.json() == {"protocol": 2, "device": DEVICE, "job_id": body["job_id"], "state": "failed",
                               "error": "initial_bootstrap_failed", "origin": "operator_attestation"}
    after_job, after = current_job(), snapshot()
    assert {k: v for k, v in after_job.items() if k not in {"state", "error", "finalization_json"}} == {
        k: v for k, v in before_job.items() if k not in {"state", "error", "finalization_json"}}
    assert {k: v for k, v in after.items() if k != "maintenance_jobs"} == {k: v for k, v in before.items() if k != "maintenance_jobs"}
    proof = json.loads(after_job["finalization_json"])["initial_failure"]
    assert proof["version"] == 1 and proof["proof"] == {**body, "device": DEVICE}
    assert proof["proof_sha256"] == store.digest(store.canonical(proof["proof"]))
    assert proof["proof"]["observations"]["maintenance_task"] == "query_unavailable"
    assert "journal_sha256" not in proof["proof"] and "grant" not in proof["proof"] and "no_active_child" not in proof["proof"]
    assert TOKEN not in after_job["finalization_json"] and CREDENTIAL not in after_job["finalization_json"]
    assert after_job["receipts_json"] == "[]" and after_job["attempt"] == 0 and after_job["lease_hash"] is None
    with support._connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY name")] == schema
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_exact_operator_report_is_immutable_and_idempotent_after_source_publication(fixture):
    _, body = evidence(fixture)
    first = resolve(fixture, body)
    assert first.is_success
    source = fixture["root"] / "scripts/build-endpoint-update.py"
    source.write_bytes(source.read_bytes() + b"# source publication\n")
    before = snapshot()
    assert resolve(fixture, body).json() == first.json()
    changed = {**body, "reports": {**body["reports"], "preflight_sha256": "d" * 64}}
    assert resolve(fixture, changed).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("operator_first", [True, False])
def test_operator_and_private_provenance_cannot_replace_each_other(fixture, operator_first):
    private, body = evidence(fixture)
    first = resolve(fixture, body) if operator_first else fixture["private"]("initial-failure", private)
    assert first.is_success
    before = snapshot()
    second = fixture["private"]("initial-failure", private) if operator_first else resolve(fixture, body)
    assert second.status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("change", [
    {"protocol": 1}, {"origin": "client_receipt"}, {"reason": "foreign_owner"}, {"phase": "prewrite"},
    {"journal_sha256": "d" * 64}, {"grant": TOKEN}, {"device": DEVICE}, {"capture_complete": False},
    {"capture_complete": 1}, {"native_exit_code": 0}, {"native_exit_code": True}, {"native_exit_code": 2147483648},
    {"native_pid": 0}, {"native_pid": True}, {"native_process_started_at": 0}, {"observed_at": 0},
    {"native_finished_at": 1}, {"native_started_at": 1, "native_process_started_at": 2, "native_finished_at": 662},
    {"hostname": "bad\nhost"}, {"reports": {}},
])
def test_false_missing_mixed_or_unbounded_claims_are_rejected_without_secret_echo(fixture, change):
    _, body = evidence(fixture)
    before = snapshot()
    response = resolve(fixture, {**body, **change})
    assert response.status_code == 422, response.text
    assert TOKEN not in response.text
    assert snapshot() == before


@pytest.mark.parametrize("field", ["identity_preserved", "configuration_bindings_preserved", "package_files_verified",
                                  "prepared_journal_absent", "local_journal_absent", "migration_journal_absent", "module_absent",
                                  "module_context_absent", "module_escrow_absent", "legacy_state_preserved"])
def test_unconfirmed_required_observation_cannot_resolve(fixture, field):
    _, body = evidence(fixture)
    before = snapshot()
    assert resolve(fixture, {**body, "observations": {**body["observations"], field: False}}).status_code == 422
    assert snapshot() == before


@pytest.mark.parametrize("change", [{"maintenance_task": "present"}, {"preflight_status": "read_only_check_failed"},
                                    {"no_historical_writes": True}, {"task_absent": True}])
def test_unknown_task_is_not_fabricated_into_absence_or_historical_claim(fixture, change):
    _, body = evidence(fixture)
    before = snapshot()
    assert resolve(fixture, {**body, "observations": {**body["observations"], **change}}).status_code == 422
    assert snapshot() == before


@pytest.mark.parametrize("field,value", [("installation", "0" * 32), ("hostname", "OTHER-PC"), ("request_id", "0" * 32),
                                       ("job_id", "maintenance-" + "0" * 32), ("plan_sha", "0" * 64),
                                       ("package_sha256", "0" * 64), ("manifest_sha256", "0" * 64),
                                       ("request_sha256", "0" * 64), ("source_manifest_sha256", "0" * 64)])
def test_exact_live_identity_and_frozen_artifacts_are_required(fixture, field, value):
    _, body = evidence(fixture)
    before = snapshot()
    assert resolve(fixture, {**body, field: value}).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("kind", ["early_start", "late_start", "future_observation"])
def test_original_execution_window_and_observation_clock_are_enforced(fixture, monkeypatch, kind):
    _, body = evidence(fixture)
    job = current_job()
    now = job["expires"] + 1000
    monkeypatch.setattr(store.time, "time", lambda: now)
    if kind == "future_observation":
        body["observed_at"] = int(now) + 61
    else:
        body["native_started_at"] = int(job["created"]) - 61 if kind == "early_start" else int(job["expires"]) + 1
        body["native_process_started_at"] = body["native_started_at"]
        body["native_finished_at"] = body["native_started_at"] + 1
        body["observed_at"] = body["native_finished_at"] + 1
    before = snapshot()
    assert resolve(fixture, body).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("kind", ["credential", "disabled_credential", "inventory", "lease", "terminal", "foreign_lifecycle", "revoked", "retired"])
def test_bound_active_terminal_and_revoked_state_cannot_be_resolved(fixture, kind):
    _, body = evidence(fixture)
    if "credential" in kind:
        assert fixture["bootstrap"](request_id=REQUEST).is_success
    if kind == "revoked":
        support.revoke(DEVICE)
    elif kind == "retired":
        support.retire(DEVICE, TOKEN, ADDRESS, HANDLE, full=True)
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
            conn.execute("UPDATE maintenance_jobs SET finalization_json='[]'")
    before = snapshot()
    assert resolve(fixture, body).status_code in {409, 410}
    assert snapshot() == before


@pytest.mark.parametrize("kind", ["zip", "ledger", "source", "binding"])
def test_operator_resolution_checks_actual_immutable_factory_bytes(fixture, kind):
    _, body = evidence(fixture)
    value = json.loads(current_job()["plan_json"])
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
        rows = json.loads(path.read_text()); rows[0]["package_revision"] = 2
        write_json(path, rows)
    before = snapshot()
    assert resolve(fixture, body).status_code in {409, 503}
    assert snapshot() == before


def test_resolution_keeps_old_attempt_closed_and_requires_separate_fresh_patch(fixture):
    _, body = evidence(fixture)
    assert resolve(fixture, body).is_success
    assert fixture["bootstrap"](request_id=REQUEST).status_code == 409
    assert call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                json={"request_id": "2" * 32, "kind": "initial_patch"}).is_success
    before = snapshot()
    assert resolve(fixture, body).status_code == 409
    assert snapshot() == before
    assert fixture["bootstrap"](request_id="2" * 32).is_success


def test_resolution_requires_operator_envelope_and_private_v1_does_not_accept_it(fixture):
    _, body = evidence(fixture)
    before = snapshot()
    for kwargs in ({"address": ADDRESS}, {"port": 8743}, {"headers": {"X-Forwarded-For": "127.0.0.1"}}, {"host": "evil.test"}):
        assert resolve(fixture, body, **kwargs).status_code == 403
    assert fixture["private"]("initial-failure", body).status_code == 422
    assert snapshot() == before


def test_competing_operator_reports_are_locked_and_do_not_overwrite_evidence(fixture):
    _, body = evidence(fixture)
    barrier = threading.Barrier(2)
    bodies = [body, {**body, "reports": {**body["reports"], "preflight_sha256": "d" * 64}}]
    def submit(item):
        barrier.wait(timeout=5)
        return resolve(fixture, item)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, bodies))
    assert sorted(result.status_code for result in results) == [200, 409]
    winner = bodies[next(index for index, result in enumerate(results) if result.is_success)]
    assert json.loads(current_job()["finalization_json"])["initial_failure"]["proof"] == {**winner, "device": DEVICE}
    before = snapshot()
    assert resolve(fixture, winner).is_success
    assert snapshot() == before
