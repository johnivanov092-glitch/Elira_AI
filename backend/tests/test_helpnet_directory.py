"""Directory projection fixtures use only a temporary Kit and an inert publisher."""
from contextlib import nullcontext
import hashlib
import json

import pytest

from app.application.it_ops import helpnet_directory as directory
from app.infrastructure.it_ops import support
from test_helpnet_maintenance import fixture, call, write_json
from test_helpnet_hostname import PIN
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN


@pytest.fixture
def catalog(fixture, monkeypatch):
    root = fixture["root"]
    (root / "secrets/elira-runtime").mkdir(parents=True)
    path = root / "scripts/publish-client-directory.ps1"
    path.write_text("# HELPNET_DIRECTORY_METADATA_PROTOCOL = 1\n", encoding="utf-8")
    manifest = json.loads((root / "secrets/maintenance/source-manifest.json").read_text())
    manifest["files"]["scripts/publish-client-directory.ps1"] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_json(root / "secrets/maintenance/source-manifest.json", manifest)
    monkeypatch.setattr(directory, "_enrollment_lock", lambda _: nullcontext())
    calls = []

    def publisher(selected):
        assert selected == root
        raw = (root / directory._METADATA).read_bytes()
        body = json.loads(raw)
        calls.append(body)
        write_json(root / directory._RECEIPT, {"version": 1, "applied": True, "projection_sha256": body["projection_sha256"],
                   "metadata_sha256": hashlib.sha256(raw).hexdigest(), "clients_count": 1, "completed_utc": "2026-11-06T12:00:00Z"})

    monkeypatch.setattr(directory, "_run_publisher", publisher)
    return {**fixture, "calls": calls}


def test_alias_commit_and_hostname_receipt_each_publish_exact_owned_projection(catalog):
    root = catalog["root"]
    assert directory.status()["state"] == "pending" and catalog["calls"] == []
    result = call(catalog["operator"], "PUT", f"/api/helpnet/devices/{DEVICE}/name", json={"display_name": "Repro-Marina"})
    assert result.is_success and result.json()["catalog_sync"]["state"] == "pending"
    assert catalog["calls"] == []  # Name save never blocks on a child process.
    assert directory.process_pending() is False  # Main API role cannot publish.
    assert directory.process_pending(operator_role=True) is True
    current = directory.status()
    assert current["state"] == "synced" and current["attempts"] == 1
    row = catalog["calls"][-1]["devices"][0]
    assert row == {"id": DEVICE, "peer": DEVICE, "label": "Factory label", "address": ADDRESS,
                   "description": "Repro-Marina", "hostname": "FIXTURE-WIN"}
    before = (root / "clients.json").read_bytes()
    support.register(DEVICE, TOKEN, ADDRESS, HANDLE, "ACTUAL-WINDOWS", PIN)
    assert directory.status()["state"] == "pending"
    assert directory.process_pending(operator_role=True) is True
    assert catalog["calls"][-1]["devices"][0]["hostname"] == "ACTUAL-WINDOWS"
    assert (root / "clients.json").read_bytes() == before  # Issuance identities/names unchanged.


def test_three_attempts_are_durable_and_explicit_retry_or_source_epoch_resets(catalog, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(directory.time, "time", lambda: clock[0])
    attempts = []

    def fail(_):
        attempts.append(1)
        raise support.Rejected(503, "inert publisher failure")

    monkeypatch.setattr(directory, "_run_publisher", fail)
    for count in range(1, 4):
        assert directory.process_pending(operator_role=True) is True
        assert directory.status()["attempts"] == count
        assert directory.process_pending(operator_role=True) is False
        clock[0] += 31
    assert directory.status()["state"] == "unconfirmed"
    assert directory.process_pending(operator_role=True) is False and len(attempts) == 3
    # Reading from disk again models a fresh process; there is no in-memory attempt counter.
    assert json.loads((catalog["root"] / directory._STATE).read_text())["attempts"] == 3
    assert directory.retry()["attempts"] == 0
    assert directory.process_pending(operator_role=True) is True
    assert directory.status()["attempts"] == 1
    support.rename(DEVICE, "new approved projection")
    assert directory.status()["attempts"] == 0


def test_source_dependency_drift_and_busy_lock_never_spend_attempts(catalog, monkeypatch):
    root = catalog["root"]
    dependency = root / "scripts/Helpnet-Paths.ps1"
    old = dependency.read_bytes()
    dependency.write_bytes(old + b"# unapproved drift\n")
    assert directory.status()["state"] == "unavailable"
    assert directory.process_pending(operator_role=True) is False and catalog["calls"] == []
    assert not (root / directory._STATE).exists()
    dependency.write_bytes(old)

    def busy(_):
        raise OSError("canonical enrollment lock busy")

    monkeypatch.setattr(directory, "_enrollment_lock", busy)
    assert directory.process_pending(operator_role=True) is False
    assert directory.status()["attempts"] == 0 and catalog["calls"] == []


def test_receipt_cannot_claim_changed_metadata_with_unchanged_projection(catalog):
    assert directory.process_pending(operator_role=True) is True
    assert directory.status()["state"] == "synced"
    root = catalog["root"]
    body = json.loads((root / directory._METADATA).read_text())
    body["devices"][0]["description"] = "changed outside the approved projection"
    write_json(root / directory._METADATA, body)
    receipt = json.loads((root / directory._RECEIPT).read_text())
    receipt["metadata_sha256"] = hashlib.sha256((root / directory._METADATA).read_bytes()).hexdigest()
    write_json(root / directory._RECEIPT, receipt)
    assert directory.status()["state"] != "synced"


def test_unavailable_catalog_does_not_rollback_saved_description(catalog):
    (catalog["root"] / "clients.json").write_text("invalid fixture JSON", encoding="utf-8")
    response = call(catalog["operator"], "PUT", f"/api/helpnet/devices/{DEVICE}/name", json={"display_name": "Saved description"})
    assert response.is_success and response.json()["catalog_sync"]["state"] == "unavailable"
    assert support.devices()[0]["display_name"] == "Saved description"
    assert catalog["calls"] == []


def test_catalog_control_requires_real_operator_role(catalog):
    assert call(catalog["operator"], "GET", "/api/helpnet/directory/sync").json()["state"] == "pending"
    assert call(catalog["operator"], "POST", "/api/helpnet/directory/sync", port=8000, host="127.0.0.1:8742").status_code == 403
    assert call(catalog["operator"], "POST", "/api/helpnet/directory/sync").is_success
    assert catalog["calls"] == []  # Retry resets a durable bounded budget; it does not launch inline.


def test_existing_worker_processes_security_revocation_first_and_catalog_only_when_enabled(monkeypatch):
    from app.application.it_ops import helpnet_disconnect as worker
    order = []

    class OneTick:
        stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, _):
            self.stopped = True

    monkeypatch.setattr(worker, "process_pending", lambda: order.append("revoke"))
    monkeypatch.setattr(directory, "process_pending", lambda **kwargs: order.append(("catalog", kwargs)))
    monkeypatch.setattr(worker, "_stop", OneTick())
    monkeypatch.setattr(worker, "_directory_sync", False)
    worker._worker()
    assert order == ["revoke"]
    monkeypatch.setattr(worker, "_stop", OneTick())
    monkeypatch.setattr(worker, "_directory_sync", True)
    worker._worker()
    assert order == ["revoke", "revoke", ("catalog", {"operator_role": True})]
