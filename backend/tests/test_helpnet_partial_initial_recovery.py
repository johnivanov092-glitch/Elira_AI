"""Uploaded Setup report remains operator evidence; no client or Kit is contacted."""
import hashlib
import json
import zipfile

import pytest

from app.application.it_ops import helpnet_maintenance as service
from app.application.it_ops import helpnet_bootstrap
from app.infrastructure.it_ops import maintenance as store
from app.infrastructure.it_ops import support
from test_helpnet_initial_failure_resolution import evidence
from test_helpnet_initial_failure import current_job, snapshot
from test_helpnet_maintenance import CREDENTIAL, call, fixture, write_json
from test_helpnet_support import DEVICE

PATH = f"/api/helpnet/devices/{DEVICE}/maintenance/partial-initial-failure-resolution"


def report(fixture, monkeypatch):
    original = service._run_builder
    metadata = {"device": DEVICE, "package_id": "2" * 64, "worker_sha256": "3" * 64, "platform_sha256": "4" * 64}

    def builder(root, arguments):
        result = original(root, arguments)
        if arguments != ["--maintenance-prepare"]:
            path = root / result["path"]
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr("metadata/metadata-update.json", json.dumps(metadata))
            result["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            catalog_path = root / "secrets/maintenance/catalog.json"
            catalog = json.loads(catalog_path.read_text())
            catalog["packages"][-1]["sha256"] = result["sha256"]
            write_json(catalog_path, catalog)
        return result

    monkeypatch.setattr(service, "_run_builder", builder)
    _, body = evidence(fixture)
    assert fixture["bootstrap"](request_id=body["request_id"]).is_success
    body.update(protocol=3, reason="metadata_update_failed", phase="prepared", plan_sha=None,
                credential_sha256=store.digest(CREDENTIAL), worker_sha256=metadata["worker_sha256"], platform_sha256=metadata["platform_sha256"],
                metadata_package_id=metadata["package_id"],
                reports={"client_state_sha256": "a" * 64, "native_attempt_sha256": "b" * 64, "prepared_journal_sha256": "c" * 64,
                         "migration_journal_sha256": "d" * 64, "metadata_receipt_sha256": "e" * 64},
                observations={"identity_preserved": True, "configuration_bindings_preserved": True, "package_files_verified": True,
                              "no_active_child": True, "module_absent": True, "worker_and_platform_match_package": True,
                              "metadata_preserved_files_match": True, "maintenance_task": "absent", "prepared_phase": "prepared",
                              "migration_phase": "archived", "metadata_status": "failed", "metadata_phase": "worker_replaced",
                              "registration_status": "registered"})
    return body


def test_exact_partial_report_closes_negative_result_and_binds_next_fresh_package(fixture, monkeypatch):
    body = report(fixture, monkeypatch)
    before = current_job()
    response = call(fixture["operator"], "POST", PATH, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "failed" and response.json()["origin"] == "operator_attestation"
    saved = current_job()
    assert saved["receipts_json"] == "[]" and saved["attempt"] == 0 and saved["lease_hash"] is None
    assert json.loads(saved["finalization_json"])["initial_failure"]["proof"]["plan_sha"] == before["plan_sha"]
    assert call(fixture["operator"], "POST", PATH, json=body).is_success
    assert helpnet_bootstrap._scope(DEVICE) == ("initial_patch", ["registration.refresh", "module.update"])
    assert fixture["bootstrap"](request_id=body["request_id"]).status_code == 409
    fresh = "6" * 32
    assert call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                json={"request_id": fresh, "kind": "initial_patch"}).is_success
    assert fixture["built"][-1]["metadata_recovery"] == {
        "package_id": body["metadata_package_id"], "receipt_sha256": body["reports"]["metadata_receipt_sha256"],
        "worker_sha256": body["worker_sha256"], "platform_sha256": body["platform_sha256"],
        "request_id": body["request_id"], "credential_sha256": body["credential_sha256"]}
    assert "recovery_ticket" not in fixture["built"][-1]
    assert helpnet_bootstrap._scope(DEVICE, fresh) == ("initial_patch", ["registration.refresh", "module.update"])
    assert call(fixture["operator"], "POST", PATH, json=body).status_code == 409


@pytest.mark.parametrize("field", ["metadata_package_id", "worker_sha256", "platform_sha256", "package_sha256", "request_sha256", "job_id", "credential_sha256"])
def test_other_package_or_metadata_report_is_rejected_without_mutation(fixture, monkeypatch, field):
    body = report(fixture, monkeypatch)
    body[field] = "maintenance-" + "0" * 32 if field == "job_id" else "0" * 64
    before = snapshot()
    assert call(fixture["operator"], "POST", PATH, json=body).status_code == 409
    assert snapshot() == before


@pytest.mark.parametrize("change", [{"no_active_child": False}, {"metadata_preserved_files_match": False}, {"maintenance_task": "query_unavailable"}, {"metadata_phase": "verified"}])
def test_unconfirmed_partial_state_is_rejected(fixture, monkeypatch, change):
    body = report(fixture, monkeypatch)
    body["observations"].update(change)
    before = snapshot()
    assert call(fixture["operator"], "POST", PATH, json=body).status_code == 422
    assert snapshot() == before


def test_operator_report_is_immutable_and_does_not_require_current_source_bytes(fixture, monkeypatch):
    body = report(fixture, monkeypatch)
    path = fixture["root"] / "scripts/build-endpoint-update.py"
    path.write_bytes(path.read_bytes() + b"# new source publication\n")
    assert call(fixture["operator"], "POST", PATH, json=body).is_success
    before = snapshot()
    body["reports"]["metadata_receipt_sha256"] = "f" * 64
    assert call(fixture["operator"], "POST", PATH, json=body).status_code == 409
    assert snapshot() == before


def test_retained_recovery_cannot_follow_a_credential_change(fixture, monkeypatch):
    body = report(fixture, monkeypatch)
    assert call(fixture["operator"], "POST", PATH, json=body).is_success
    with support._connection(write=True) as conn:
        conn.execute("UPDATE maintenance_credentials SET token_hash=? WHERE device=?", (store.digest("changed"), DEVICE))
    before = snapshot()
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                    json={"request_id": "7" * 32, "kind": "initial_patch"})
    assert response.status_code == 409
    assert snapshot() == before
