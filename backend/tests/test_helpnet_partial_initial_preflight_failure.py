"""Retry evidence pins a new failed attempt to the original retained metadata/credential."""
import hashlib
import json
from pathlib import Path
import time
import zipfile

import pytest

from app.application.it_ops import helpnet_bootstrap, helpnet_maintenance as service
from app.infrastructure.it_ops import maintenance as store, support
from test_helpnet_initial_failure import current_job, snapshot
from test_helpnet_maintenance import call, fixture, write_json
from test_helpnet_partial_initial_recovery import PATH as ORIGINAL_PATH, report
from test_helpnet_support import DEVICE

PATH = f"/api/helpnet/devices/{DEVICE}/maintenance/partial-initial-preflight-failure-resolution"


def prepare(fixture, monkeypatch, *, package_change=None):
    factory_builder = service._run_builder
    original = report(fixture, monkeypatch)
    response = call(fixture["operator"], "POST", ORIGINAL_PATH, json=original)
    assert response.is_success, response.text

    def retry_builder(root, arguments):
        result = factory_builder(root, arguments)
        if arguments == ["--maintenance-prepare"]:
            return result
        request = json.loads(Path(arguments[arguments.index("--request") + 1]).read_text(encoding="utf-8"))
        recovery = request["metadata_recovery"]
        metadata = {"device": DEVICE, "package_id": "5" * 64, "worker_sha256": "6" * 64, "platform_sha256": "7" * 64,
                    "recovery": {key: recovery[key] for key in ("package_id", "receipt_sha256", "worker_sha256", "platform_sha256")}}
        context = {"protocol": 1, "purpose": "initial_patch", "device": DEVICE, "expected_installation": request["expected_installation"],
                   "request_id": request["request_id"], "previous_initial_request_id": recovery["request_id"],
                   "previous_initial_credential_sha256": recovery["credential_sha256"]}
        if package_change:
            package_change(metadata, context)
        path = root / result["path"]
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("metadata/metadata-update.json", json.dumps(metadata))
            archive.writestr("context.json", json.dumps(context))
        result["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        catalog_path = root / "secrets/maintenance/catalog.json"
        catalog = json.loads(catalog_path.read_text())
        catalog["packages"][-1]["sha256"] = result["sha256"]
        write_json(catalog_path, catalog)
        return result

    monkeypatch.setattr(service, "_run_builder", retry_builder)
    service.download(DEVICE, "2" * 32, "initial_patch", ["registration.refresh", "module.update"])
    return original, body_for_current(original)


def body_for_current(original):
    job = current_job()
    plan = json.loads(job["plan_json"])
    now = int(time.time())
    observations = {**original["observations"]}
    del observations["worker_and_platform_match_package"]
    observations["worker_and_platform_match_recovery"] = True
    return {**original, "protocol": 4, "reason": "metadata_recovery_preflight_failed", "phase": "prepared",
            "previous_initial_request_id": original["request_id"], "request_id": job["request_id"], "job_id": job["id"],
            "plan_sha": None, "package_sha256": plan["package"]["sha256"], "manifest_sha256": plan["manifest_sha256"],
            "request_sha256": plan["package"]["request_sha256"], "source_manifest_sha256": plan["package"]["source_manifest_sha256"],
            "native_started_at": now, "native_process_started_at": now, "native_finished_at": now, "observed_at": now,
            "reports": {**original["reports"], "client_state_sha256": "1" * 64, "native_attempt_sha256": "2" * 64,
                        "prepared_journal_sha256": "3" * 64}, "observations": observations}


def resolve(fixture, body):
    return call(fixture["operator"], "POST", PATH, json=body)


def test_current_attempt_records_honest_negative_and_next_initial_keeps_root_credential(fixture, monkeypatch):
    original, body = prepare(fixture, monkeypatch)
    current = current_job()
    issued = helpnet_bootstrap.issue(DEVICE, current["request_id"])
    before = snapshot()
    response = resolve(fixture, body)
    assert response.status_code == 200, response.text
    assert response.json() == {"protocol": 4, "device": DEVICE, "job_id": current["id"], "state": "failed",
                               "error": "initial_bootstrap_failed", "origin": "operator_attestation"}
    saved = current_job()
    assert {key: value for key, value in saved.items() if key not in {"state", "error", "finalization_json"}} == {
        key: value for key, value in current.items() if key not in {"state", "error", "finalization_json"}}
    assert {key: value for key, value in snapshot().items() if key != "maintenance_jobs"} == {
        key: value for key, value in before.items() if key != "maintenance_jobs"}
    proof = json.loads(saved["finalization_json"])["initial_failure"]["proof"]
    assert proof["protocol"] == 4 and proof["previous_initial_request_id"] == original["request_id"]
    assert proof["package_sha256"] == json.loads(current["plan_json"])["package"]["sha256"]
    assert proof["worker_sha256"] == original["worker_sha256"] != "6" * 64
    assert proof["observations"]["worker_and_platform_match_recovery"] is True
    assert "worker_and_platform_match_package" not in proof["observations"]
    assert proof["plan_sha"] == current["plan_sha"]
    assert resolve(fixture, body).json() == response.json()
    assert store.partial_initial_recovery(DEVICE)["request_id"] == original["request_id"]
    assert helpnet_bootstrap._scope(DEVICE) == ("initial_patch", ["registration.refresh", "module.update"])
    assert fixture["bootstrap"](request_id=current["request_id"]).status_code == 409

    next_request = "8" * 32
    service.download(DEVICE, next_request, "initial_patch", ["registration.refresh", "module.update"])
    assert fixture["built"][-1]["metadata_recovery"]["request_id"] == original["request_id"]
    assert fixture["built"][-1]["metadata_recovery"]["credential_sha256"] == original["credential_sha256"]
    assert "recovery_ticket" not in fixture["built"][-1]
    next_code = helpnet_bootstrap.issue(DEVICE, next_request)
    assert next_code["issue"]["kind"] == "initial_patch" and next_code["issue"]["job_id"] != issued["issue"]["job_id"]
    assert resolve(fixture, body).status_code == 409  # A stale report cannot close the next job.


def test_repeated_retry_failures_resolve_directly_to_same_original_report(fixture, monkeypatch):
    original, body = prepare(fixture, monkeypatch)
    assert resolve(fixture, body).is_success
    service.download(DEVICE, "8" * 32, "initial_patch", ["registration.refresh", "module.update"])
    second = body_for_current(original)
    second["reports"].update(client_state_sha256="4" * 64, native_attempt_sha256="5" * 64, prepared_journal_sha256="6" * 64)
    assert resolve(fixture, second).is_success
    assert store.partial_initial_recovery(DEVICE) == {
        "package_id": original["metadata_package_id"], "receipt_sha256": original["reports"]["metadata_receipt_sha256"],
        "worker_sha256": original["worker_sha256"], "platform_sha256": original["platform_sha256"],
        "request_id": original["request_id"], "credential_sha256": original["credential_sha256"]}


@pytest.mark.parametrize("field", ["previous_initial_request_id", "metadata_package_id", "worker_sha256", "platform_sha256",
                                  "credential_sha256", "package_sha256", "request_sha256", "source_manifest_sha256"])
def test_wrong_current_package_or_retained_root_is_rejected_without_mutation(fixture, monkeypatch, field):
    _, body = prepare(fixture, monkeypatch)
    body[field] = "9" * (32 if field == "previous_initial_request_id" else 64)
    before = snapshot()
    assert resolve(fixture, body).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("field", ["migration_journal_sha256", "metadata_receipt_sha256"])
def test_retained_journals_must_match_the_accepted_original(fixture, monkeypatch, field):
    _, body = prepare(fixture, monkeypatch)
    body["reports"][field] = "f" * 64
    before = snapshot()
    assert resolve(fixture, body).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("change", [
    lambda metadata, context: metadata["recovery"].update(receipt_sha256="0" * 64),
    lambda metadata, context: context.update(previous_initial_request_id="f" * 32),
    lambda metadata, context: context.update(previous_initial_credential_sha256="0" * 64),
])
def test_hash_valid_current_zip_with_wrong_recovery_lineage_is_rejected(fixture, monkeypatch, change):
    _, body = prepare(fixture, monkeypatch, package_change=change)
    before = snapshot()
    assert resolve(fixture, body).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("change", ["no_child", "wrong_observation", "same_request", "inventory", "credential", "missing_root"])
def test_unknown_or_changed_state_is_not_promoted_to_a_negative_receipt(fixture, monkeypatch, change):
    original, body = prepare(fixture, monkeypatch)
    expected = 409
    if change == "no_child":
        body["observations"]["no_active_child"] = False
        expected = 422
    elif change == "wrong_observation":
        body["observations"]["worker_and_platform_match_package"] = True
        expected = 422
    elif change == "same_request":
        body["previous_initial_request_id"] = body["request_id"]
        expected = 422
    else:
        with support._connection(write=True) as connection:
            if change == "inventory":
                connection.execute("INSERT INTO maintenance_inventory VALUES (?,1,'{}',0)", (DEVICE,))
            elif change == "credential":
                connection.execute("UPDATE maintenance_credentials SET token_hash='changed' WHERE device=?", (DEVICE,))
            else:
                connection.execute("UPDATE maintenance_jobs SET finalization_json='{}' WHERE request_id=?", (original["request_id"],))
    before = snapshot()
    assert resolve(fixture, body).status_code == expected
    assert snapshot() == before


def test_current_negative_and_exact_replay_survive_later_source_publication(fixture, monkeypatch):
    _, body = prepare(fixture, monkeypatch)
    path = fixture["root"] / "scripts/build-endpoint-update.py"
    path.write_bytes(path.read_bytes() + b"# newer source publication\n")
    assert resolve(fixture, body).is_success
    before = snapshot()
    assert resolve(fixture, body).is_success
    body["reports"]["native_attempt_sha256"] = "0" * 64
    assert resolve(fixture, body).status_code == 409
    assert snapshot() == before
