"""Operator file isolation, immutable issuance intents and truthful lifecycle status."""
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from app.api.routes import helpnet as routes
from app.application.it_ops import helpnet_operator as service
from app.infrastructure.it_ops import support
from test_helpnet_maintenance import fixture, call, write_json
from test_helpnet_support import DEVICE, ADDRESS, HANDLE, TOKEN

REQUEST = "1" * 32
OTHER = "client-" + "b" * 24
REAL_FACTORY_IDLE = service._assert_factory_idle


@pytest.fixture
def operator(fixture, monkeypatch):
    workspace = fixture["data"] / "helpnet_workspace"
    workspace.mkdir()
    monkeypatch.setattr(service, "data_subdir", lambda name: workspace)
    monkeypatch.setattr(service, "_host", lambda: None)
    monkeypatch.setattr(service.helpnet_directory, "_enrollment_lock", lambda root: nullcontext())
    jobs = fixture["root"] / service._JOBS
    jobs.mkdir(parents=True)
    launched = []

    class Thread:
        def __init__(self, *, target, args, **kwargs):
            self.args = args
            self.active = False
        def start(self):
            self.active = True
            launched.append(self)
        def is_alive(self):
            return self.active

    monkeypatch.setattr(service, "threading", SimpleNamespace(Thread=Thread))
    service._ACTIVE.clear()
    yield {**fixture, "workspace": workspace, "jobs": jobs, "launched": launched}
    service._ACTIVE.clear()


def issue(operator, request=REQUEST, **changes):
    return call(operator["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/package", json={
        "request_id": request, "target_family": "workstation", "new_generation": False, **changes})


def status(operator, request=REQUEST):
    return call(operator["operator"], "GET", f"/api/helpnet/factory/packages/{request}")


def full_package(operator):
    root = operator["root"]
    archive = root / "secrets/wireguard/packages/Helpnet-Factory label-r1-Windows-x64.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"inert personal archive fixture")
    ledger = root / "secrets/wireguard/enrollment" / (hashlib.sha256(b"factory label").hexdigest() + ".json")
    operation = json.loads(ledger.read_text())
    operation.update(package_revision=1, archive=str(archive), archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                     target_family="workstation", stage="Готово", published=True)
    write_json(ledger, operation)
    return archive


def test_device_files_only_expose_selected_workspace_and_catalog_artifacts(operator):
    workspace = operator["workspace"] / DEVICE
    workspace.mkdir()
    (workspace / "report.txt").write_text("Only PC A", encoding="utf-8")
    (workspace / "credentials.json").write_text('{"password":"hidden"}', encoding="utf-8")
    (workspace / "secret.txt").write_text("hidden", encoding="utf-8")
    (workspace / ".env").write_text("hidden", encoding="utf-8")
    (workspace / "context-data").mkdir()
    (workspace / "context-data/raw.json").write_text("hidden", encoding="utf-8")
    (operator["workspace"] / OTHER).mkdir()
    (operator["workspace"] / OTHER / "private.txt").write_text("PC B", encoding="utf-8")
    support.issue(OTHER, "Other PC", "10.203.77.132", hashlib.sha256(b"other grant").hexdigest())
    archive = full_package(operator)
    patch = operator["root"] / "secrets/maintenance/artifacts/selected.zip"
    patch.parent.mkdir(parents=True)
    patch.write_bytes(b"inert patch")
    write_json(operator["root"] / "secrets/maintenance/catalog.json", {"version": 1, "packages": [{
        "device": DEVICE, "kind": "recovery", "path": patch.relative_to(operator["root"]).as_posix(),
        "operations": ["module.update"], "sha256": hashlib.sha256(patch.read_bytes()).hexdigest(),
        "source_manifest_sha256": "a" * 64}]})
    response = call(operator["operator"], "GET", f"/api/helpnet/devices/{DEVICE}/files")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["workspace"] == str(workspace)
    assert {entry["name"] for entry in body["files"]} == {"report.txt", archive.name, "selected.zip"}
    assert {entry["kind"] for entry in body["files"]} == {"document", "full", "patch"}
    assert all(set(entry) == {"id", "name", "size", "modified", "url", "kind"} for entry in body["files"])
    document = next(entry for entry in body["files"] if entry["kind"] == "document")
    download = call(operator["operator"], "GET", document["url"])
    assert download.content == b"Only PC A"
    assert download.headers["cache-control"] == "no-store"
    assert "attachment" in download.headers["content-disposition"]
    assert call(operator["operator"], "GET", document["url"].replace(DEVICE, OTHER)).status_code == 404
    archive.write_bytes(b"tampered")
    previous = next(entry for entry in body["files"] if entry["kind"] == "full")
    assert call(operator["operator"], "GET", previous["url"]).status_code == 404


def test_file_listing_does_not_follow_symlinks_or_create_a_device_workspace(operator):
    empty = call(operator["operator"], "GET", f"/api/helpnet/devices/{DEVICE}/files").json()
    assert empty == {"workspace": None, "files": []}
    assert not (operator["workspace"] / DEVICE).exists()
    workspace = operator["workspace"] / DEVICE
    workspace.mkdir()
    outside = operator["data"] / "outside"
    outside.mkdir()
    (outside / "hidden.txt").write_text("hidden", encoding="utf-8")
    if os.name == "nt":
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(workspace / "other"), str(outside)],
                                capture_output=True, timeout=10)
        assert result.returncode == 0, "The Windows fixture junction was not created"
        assert service._linked(workspace / "other")
    else:
        (workspace / "other").symlink_to(outside, target_is_directory=True)
    assert service.files(DEVICE)["files"] == []
    with pytest.raises(support.Rejected) as error:
        service.file_path(DEVICE, "../outside.txt")
    assert error.value.status == 404


def test_issuance_is_idempotent_and_unknown_outcome_never_launches_again(operator):
    first = issue(operator)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "running"
    assert issue(operator).json() == first.json()
    assert len(operator["launched"]) == 1
    assert issue(operator, target_family="server").status_code == 409
    assert issue(operator, "2" * 32).status_code == 409
    service._ACTIVE.clear()  # A backend restart has no trustworthy live child handle.
    assert status(operator).json()["status"] == "unconfirmed"
    assert issue(operator).json()["status"] == "unconfirmed"
    assert issue(operator, "2" * 32).status_code == 409
    assert len(operator["launched"]) == 1
    assert status(operator, "3" * 32).status_code == 404


def test_device_package_name_is_server_bound_and_source_drift_stops_before_launch(operator):
    assert issue(operator, name="Another PC").status_code == 422
    assert issue(operator, new_generation="true").status_code == 422
    assert call(operator["operator"], "POST", f"/api/helpnet/devices/{OTHER}/package", json={
        "request_id": REQUEST, "target_family": "workstation"}).status_code == 404
    (operator["root"] / service._COORDINATOR).write_text("changed", encoding="utf-8")
    assert issue(operator).status_code == 503
    assert not list(operator["jobs"].iterdir())
    assert not operator["launched"]


def test_full_generation_requires_confirmed_network_revocation(operator, monkeypatch):
    assert issue(operator, new_generation=True).status_code == 409
    monkeypatch.setattr(support, "enrollment_state", lambda device: {"state": "revoked", "vpn_removal": "running"})
    assert issue(operator, new_generation=True).status_code == 409
    monkeypatch.setattr(support, "enrollment_state", lambda device: {"state": "revoked", "vpn_removal": "confirmed"})
    assert issue(operator, new_generation=True).status_code == 202
    request = json.loads((operator["jobs"] / f"{REQUEST}.request.json").read_text(encoding="utf-8"))
    assert request == {"name": "Factory label", "target_family": "workstation", "new_generation": True}


def test_complete_status_requires_matching_ledger_sha_and_identity(operator):
    assert issue(operator).status_code == 202
    archive = full_package(operator)
    write_json(operator["jobs"] / f"{REQUEST}.result.json", {
        "status": "complete", "name": "Factory label", "peer": DEVICE, "archive": str(archive),
        "published": True, "support_ready": True, "target_family": "workstation"})
    result = status(operator)
    assert result.status_code == 200
    assert result.json()["status"] == "complete"
    assert result.json()["device"] == DEVICE
    assert "archive" not in result.json() and "secrets" not in result.text
    download = call(operator["operator"], "GET", result.json()["download_url"])
    assert download.content == archive.read_bytes()
    archive.write_bytes(b"changed archive")
    assert status(operator).json()["status"] == "unconfirmed"
    assert call(operator["operator"], "GET", result.json()["download_url"]).status_code == 409


def test_explicit_retry_after_definite_failure_preserves_request_and_does_not_capture_raw_output(operator, monkeypatch):
    assert issue(operator).status_code == 202
    saved = service._read_job(operator["root"], REQUEST)
    calls = []

    class FailedProcess:
        def __init__(self, args, **kwargs):
            calls.append((args, kwargs))
            assert kwargs["stdout"] == subprocess.DEVNULL and kwargs["stderr"] == subprocess.DEVNULL
            assert "--request" in args and "--result" in args
        def wait(self, timeout):
            return 1

    monkeypatch.setattr(service.subprocess, "Popen", FailedProcess)
    service._worker(operator["root"], saved)
    assert status(operator).json()["status"] == "failed"
    assert issue(operator).json()["status"] == "failed"
    assert len(calls) == 1
    assert issue(operator, "2" * 32).status_code == 202
    assert len(operator["launched"]) == 2


def test_running_disconnection_is_not_reported_as_confirmed(operator, monkeypatch):
    monkeypatch.setattr(routes, "disconnect", lambda device: None)
    monkeypatch.setattr(support, "enrollment_state", lambda device: {"vpn_removal": "running"})
    response = call(operator["operator"], "DELETE", f"/api/helpnet/devices/{DEVICE}/helpnet")
    assert response.status_code == 200
    assert response.json() == {"vpn_revoked": False, "vpn_removal": "running", "endpoint_cleanup": "unconfirmed"}


def test_interruption_recovery_proves_idle_before_unlocking_explicit_retry(operator, monkeypatch):
    assert issue(operator).status_code == 202
    observed = []
    monkeypatch.setattr(service, "_assert_factory_idle", lambda root, saved: observed.append(saved["request_id"]))
    recovery = f"/api/helpnet/factory/packages/{REQUEST}/recover"
    assert call(operator["operator"], "POST", recovery).status_code == 409
    assert observed == []
    service._ACTIVE.clear()
    with monkeypatch.context() as restart:
        restart.setattr(service, "_process_stamp", lambda pid: 0)
        response = call(operator["operator"], "POST", recovery)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    assert observed == [REQUEST]
    assert len(operator["launched"]) == 1
    assert issue(operator, "2" * 32).status_code == 202


def test_recovery_recognizes_verified_completion_without_relaunch(operator, monkeypatch):
    assert issue(operator).status_code == 202
    archive = full_package(operator)  # Canonical ledger changed after this intent was prepared.
    service._ACTIVE.clear()
    monkeypatch.setattr(service, "_process_stamp", lambda pid: 0)
    monkeypatch.setattr(service, "_assert_factory_idle", lambda root, saved: None)
    response = call(operator["operator"], "POST", f"/api/helpnet/factory/packages/{REQUEST}/recover")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "complete"
    assert response.json()["device"] == DEVICE
    assert service.package_file(REQUEST) == archive
    assert len(operator["launched"]) == 1


def test_recovery_does_not_claim_an_unchanged_old_package_as_a_completed_new_request(operator, monkeypatch):
    full_package(operator)
    assert issue(operator).status_code == 202
    service._ACTIVE.clear()
    monkeypatch.setattr(service, "_process_stamp", lambda pid: 0)
    monkeypatch.setattr(service, "_assert_factory_idle", lambda root, saved: None)
    response = call(operator["operator"], "POST", f"/api/helpnet/factory/packages/{REQUEST}/recover")
    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert "download_url" not in response.json()


def test_recovery_refuses_an_alive_or_unknown_child_identity(operator, monkeypatch):
    assert issue(operator).status_code == 202
    service._ACTIVE.clear()
    descriptor, _, _ = service._job_paths(operator["root"], REQUEST)
    saved = service._read_job(operator["root"], REQUEST)
    service._save(descriptor, {**saved, "child": {"pid": 999, "started_100ns": 123456}})
    monkeypatch.setattr(service, "_process_stamp", lambda pid: 123456)
    monkeypatch.setattr(service.subprocess, "run", lambda *args, **kwargs: pytest.fail("process enumeration after live child"))
    response = call(operator["operator"], "POST", f"/api/helpnet/factory/packages/{REQUEST}/recover")
    assert response.status_code == 409
    assert status(operator).json()["status"] == "unconfirmed"
    assert len(operator["launched"]) == 1


def test_archived_full_package_remains_available_for_owned_removal_after_reissue(operator):
    archive = full_package(operator)
    operation = service._operation(operator["root"], "Factory label")
    index = hashlib.sha256(b"factory label").hexdigest()
    write_json(operator["root"] / f"secrets/wireguard/enrollment/history/{index}-{DEVICE.removeprefix('client-')}.json", operation)
    write_json(operator["root"] / f"secrets/wireguard/enrollment/{index}.json", {**operation, "id": OTHER.removeprefix("client-")})
    support.revoke(DEVICE)
    files = service.files(DEVICE)["files"]
    assert len(files) == 1
    assert files[0]["kind"] == "full-archived"
    assert service.file_path(DEVICE, files[0]["id"]) == archive


def test_orphaned_request_before_descriptor_can_be_resubmitted_with_the_same_immutable_intent(operator):
    _, request, _ = service._job_paths(operator["root"], REQUEST)
    write_json(request, {"name": "Factory label", "target_family": "workstation", "new_generation": False})
    assert issue(operator).status_code == 202
    assert len(operator["launched"]) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows process identity is a native Windows gate")
def test_native_process_stamp_distinguishes_running_and_terminated_processes():
    assert service._process_stamp(os.getpid()) > 0
    child = subprocess.Popen([os.sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child.wait(timeout=10)
    assert service._process_stamp(child.pid) == 0


def retired_complete(operator, monkeypatch):
    """Real server revoke/confirmation transitions; an inert completed factory ZIP."""
    assert issue(operator).status_code == 202
    archive = full_package(operator)
    descriptor, _, result = service._job_paths(operator["root"], REQUEST)
    saved = service._read_job(operator["root"], REQUEST)
    service._save(descriptor, {**saved, "status": "complete", "exit_code": 0, "finished": time.time(),
                               "child": {"pid": 999, "started_100ns": 123456}})
    write_json(result, {"status": "complete", "name": "Factory label", "peer": DEVICE, "archive": str(archive),
                        "published": True, "support_ready": True, "target_family": "workstation"})
    service._ACTIVE.clear()
    support.retire(DEVICE, TOKEN, ADDRESS, HANDLE, full=True)
    lease, _ = support.claim_disconnection(DEVICE)
    support.finish_disconnection(DEVICE, lease, True)
    write_json(operator["root"] / f"secrets/wireguard/enrollment/revocations/{DEVICE}.json", {"device": DEVICE, "confirmed": True})
    idle = []
    monkeypatch.setattr(service, "_assert_factory_idle", lambda root, value: idle.append(value["request_id"]))
    return archive, idle


def test_confirmed_retire_does_not_turn_completed_factory_history_into_a_permanent_reissue_blocker(operator, monkeypatch):
    _, idle = retired_complete(operator, monkeypatch)
    paths = service._job_paths(operator["root"], REQUEST)
    before = [path.read_bytes() for path in paths]
    retired = status(operator).json()
    assert retired["status"] == "unconfirmed" and retired["retired_complete"] is True
    assert retired["device"] == DEVICE and "download_url" not in retired
    download = call(operator["operator"], "GET", f"/api/helpnet/factory/packages/{REQUEST}/download")
    assert download.status_code == 409
    with monkeypatch.context() as legacy:
        legacy.setattr(service, "_retired_complete_attempt", lambda root, saved: False)
        assert issue(operator, "2" * 32, new_generation=True).status_code == 409
    result = issue(operator, "2" * 32, new_generation=True)
    assert result.status_code == 202, result.text
    assert len(operator["launched"]) == 2 and idle and set(idle) == {REQUEST}
    recovered = call(operator["operator"], "POST", f"/api/helpnet/factory/packages/{REQUEST}/recover")
    assert recovered.json()["retired_complete"] is True
    assert [path.read_bytes() for path in paths] == before
    assert status(operator).json()["status"] == "unconfirmed"
    assert call(operator["operator"], "GET", f"/api/helpnet/factory/packages/{REQUEST}/download").status_code == 409


def test_a_fully_revoked_name_tells_the_operator_to_start_a_new_generation(operator, monkeypatch):
    retired_complete(operator, monkeypatch)
    refused = issue(operator, "2" * 32)
    assert refused.status_code == 409 and "Новая выдача после полного отзыва" in refused.json()["detail"]
    assert len(operator["launched"]) == 1 and not (operator["jobs"] / ("2" * 32 + ".operator.json")).exists()
    # The same holds when the earlier request left no operator record: the server state alone decides.
    for path in service._job_paths(operator["root"], REQUEST):
        path.unlink()
    refused = issue(operator, "3" * 32)
    assert refused.status_code == 409 and "Новая выдача после полного отзыва" in refused.json()["detail"]
    assert len(operator["launched"]) == 1
    assert issue(operator, "4" * 32, new_generation=True).status_code == 202


def test_history_of_a_revoked_generation_does_not_block_packages_for_its_successor(operator, monkeypatch):
    retired_complete(operator, monkeypatch)
    # The factory has since created the next generation and archived the old record with another stage.
    index = hashlib.sha256(b"factory label").hexdigest()
    ledger = operator["root"] / "secrets/wireguard/enrollment" / (index + ".json")
    archived = json.loads(ledger.read_text())
    write_json(operator["root"] / f"secrets/wireguard/enrollment/history/{index}-{DEVICE.removeprefix('client-')}.json", {**archived, "stage": "Архив"})
    write_json(ledger, {**archived, "id": OTHER.removeprefix("client-"), "previous_id": DEVICE.removeprefix("client-")})
    old = status(operator).json()
    assert old["status"] == "unconfirmed" and "retired_complete" not in old

    def add(request, **changes):
        return call(operator["operator"], "POST", "/api/helpnet/factory/packages", json={
            "request_id": request, "name": "Factory label", "target_family": "workstation", "new_generation": False, **changes})
    refused = add("3" * 32, new_generation=True)  # the successor is alive: no further generation
    assert refused.status_code == 409 and "Новое поколение" in refused.json()["detail"] and len(operator["launched"]) == 1
    result = add("2" * 32)
    assert result.status_code == 202, result.text
    assert len(operator["launched"]) == 2


def test_a_reissued_package_replaces_the_earlier_record_of_the_same_pc(operator, monkeypatch):
    archive, _ = retired_complete(operator, monkeypatch)
    # Before the PC was revoked its package had been issued again: the factory now names revision 2.
    later = "5" * 32
    index = hashlib.sha256(b"factory label").hexdigest()
    ledger = operator["root"] / "secrets/wireguard/enrollment" / (index + ".json")
    second = archive.with_name("Helpnet-Factory label-r2-Windows-x64.zip")
    second.write_bytes(b"inert reissued archive")
    write_json(ledger, {**json.loads(ledger.read_text()), "package_revision": 2, "archive": str(second),
                        "archive_sha256": hashlib.sha256(second.read_bytes()).hexdigest()})
    descriptor, request, result = service._job_paths(operator["root"], later)
    first = service._read_job(operator["root"], REQUEST)
    service._save(descriptor, {"version": 1, "request_id": later, "name": "Factory label", "target_family": "workstation",
                               "new_generation": False, "device": DEVICE, "created": first["created"] + 0.001,
                               # Not time.time(): on Windows it can still equal the first record's clock tick.
                               "status": "complete", "exit_code": 0, "finished": first["created"] + 0.002})
    write_json(request, {"name": "Factory label", "target_family": "workstation", "new_generation": False})
    write_json(result, {"status": "complete", "name": "Factory label", "peer": DEVICE, "archive": str(second),
                        "published": True, "support_ready": True, "target_family": "workstation"})
    earlier = status(operator).json()
    assert earlier["status"] == "unconfirmed" and "retired_complete" not in earlier   # its archive is no longer current
    assert status(operator, later).json()["retired_complete"] is True
    refused = issue(operator, "2" * 32)
    assert refused.status_code == 409 and "Новая выдача после полного отзыва" in refused.json()["detail"]
    result = issue(operator, "3" * 32, new_generation=True)
    assert result.status_code == 202, result.text
    assert len(operator["launched"]) == 2


def test_an_unfinished_earlier_issuance_still_blocks_the_name(operator, monkeypatch):
    retired_complete(operator, monkeypatch)
    descriptor, _, _ = service._job_paths(operator["root"], REQUEST)
    service._save(descriptor, {**service._read_job(operator["root"], REQUEST), "status": "unconfirmed"})
    index = hashlib.sha256(b"factory label").hexdigest()
    ledger = operator["root"] / "secrets/wireguard/enrollment" / (index + ".json")
    write_json(ledger, {**json.loads(ledger.read_text()), "id": OTHER.removeprefix("client-")})
    refused = call(operator["operator"], "POST", "/api/helpnet/factory/packages", json={
        "request_id": "2" * 32, "name": "Factory label", "target_family": "workstation", "new_generation": False})
    assert refused.status_code == 409 and len(operator["launched"]) == 1


@pytest.mark.parametrize("failure", ["not_new_generation", "running", "unknown", "exit_unknown", "missing_finished", "worker_alive",
                                     "wrong_peer", "wrong_family", "tampered_request", "tampered_zip", "partial_revoke", "process_unknown"])
def test_reissue_exception_never_admits_unknown_or_changed_factory_evidence(operator, monkeypatch, failure):
    archive, idle = retired_complete(operator, monkeypatch)
    descriptor, request, result = service._job_paths(operator["root"], REQUEST)
    saved = service._read_job(operator["root"], REQUEST)
    if failure in {"running", "unknown", "exit_unknown", "missing_finished"}:
        changes = {"running": {"status": "running"}, "unknown": {"status": "unconfirmed"},
                   "exit_unknown": {"exit_code": None}, "missing_finished": {"finished": None}}[failure]
        service._save(descriptor, {**saved, **changes})
    if failure == "worker_alive": service._ACTIVE[REQUEST] = SimpleNamespace(is_alive=lambda: True)
    if failure in {"wrong_peer", "wrong_family"}:
        value = json.loads(result.read_text(encoding="utf-8"))
        value.update({"peer": OTHER} if failure == "wrong_peer" else {"target_family": "server"})
        write_json(result, value)
    if failure == "tampered_request": write_json(request, {"name": "Other PC", "target_family": "workstation", "new_generation": False})
    if failure == "tampered_zip": archive.write_bytes(b"changed")
    if failure == "partial_revoke":
        monkeypatch.setattr(support, "enrollment_state", lambda device: {"state": "revoked", "vpn_removal": "running"})
    if failure == "process_unknown":
        def blocked(*args): raise support.Rejected(409, "Factory process identity unknown")
        monkeypatch.setattr(service, "_assert_factory_idle", blocked)
    response = issue(operator, "2" * 32, new_generation=failure != "not_new_generation")
    assert response.status_code == 409, response.text
    assert len(operator["launched"]) == 1
    assert not (operator["jobs"] / ("2" * 32 + ".operator.json")).exists()
    if failure != "not_new_generation":
        assert "retired_complete" not in status(operator).json()


def test_live_exact_child_still_blocks_a_terminal_looking_retired_record(operator, monkeypatch):
    retired_complete(operator, monkeypatch)
    # Exercise the production process identity guard before any enumeration.
    monkeypatch.setattr(service, "_assert_factory_idle", REAL_FACTORY_IDLE)
    monkeypatch.setattr(service, "_process_stamp", lambda pid: 123456)
    monkeypatch.setattr(service.subprocess, "run", lambda *args, **kwargs: pytest.fail("must reject live child before enumeration"))
    assert issue(operator, "2" * 32, new_generation=True).status_code == 409
    assert len(operator["launched"]) == 1


def test_completed_retired_older_generation_uses_exact_history_without_authorizing_its_download(operator, monkeypatch):
    archive, idle = retired_complete(operator, monkeypatch)
    index = hashlib.sha256(b"factory label").hexdigest()
    previous = service._operation(operator["root"], "Factory label")
    history = operator["root"] / f"secrets/wireguard/enrollment/history/{index}-{DEVICE.removeprefix('client-')}.json"
    write_json(history, previous)
    current_archive = archive.with_name("Helpnet-Factory label-r2-Windows-x64.zip")
    current_archive.write_bytes(b"inert next generation")
    write_json(operator["root"] / f"secrets/wireguard/enrollment/{index}.json", {
        **previous, "id": OTHER.removeprefix("client-"), "previous_id": DEVICE.removeprefix("client-"), "package_revision": 2,
        "archive": str(current_archive), "archive_sha256": hashlib.sha256(current_archive.read_bytes()).hexdigest()})
    support.issue(OTHER, "Factory label", "10.203.77.132", hashlib.sha256(b"other grant").hexdigest())
    lease, _ = support.claim_disconnection(OTHER)
    support.finish_disconnection(OTHER, lease, True)
    preserved = history.read_bytes()
    response = call(operator["operator"], "POST", "/api/helpnet/factory/packages", json={
        "request_id": "2" * 32, "name": "Factory label", "target_family": "workstation", "new_generation": True})
    assert response.status_code == 202, response.text
    assert idle == [REQUEST] and history.read_bytes() == preserved
    assert call(operator["operator"], "GET", f"/api/helpnet/factory/packages/{REQUEST}/download").status_code == 409
