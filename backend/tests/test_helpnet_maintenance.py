"""Portable installer-protocol fixtures: isolated DB/catalog, no real Kit, process, SSH or PC changes."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import zipfile
from concurrent.futures import ThreadPoolExecutor
import threading

import httpx
import pytest
from fastapi import FastAPI

from app.api import helpnet_runtime
from app.api.routes import helpnet, helpnet_maintenance as routes
from app.application.it_ops import helpnet_maintenance as service
from app.infrastructure.it_ops import maintenance as store, support
from app.infrastructure.it_ops.maintenance_schema import LEGACY_OPERATIONS as OPERATIONS
from test_helpnet_hostname import OTHER_PIN, PIN
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN

CREDENTIAL, CLAIM = "m" * 43, "l" * 43
REQUEST = "1" * 32


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def call(app, method, path, *, port=8742, address="127.0.0.1", tls=False, host=None, **kwargs):
    async def send():
        async def with_server(scope, receive, send):
            scope["server"] = ("10.203.77.2" if tls else "127.0.0.1", port)
            await app(scope, receive, send)
        transport = httpx.ASGITransport(app=with_server, client=(address, 1234))
        async with httpx.AsyncClient(transport=transport, base_url=("https" if tls else "http") + "://" + (host or f"127.0.0.1:{port}")) as client:
            return await client.request(method, path, **kwargs)
    return asyncio.run(send())


def inventory(**changes):
    return {"version": 1, "capabilities": list(OPERATIONS), "components": [
        {"component": operation.split(".")[0], "status": "ok", "ownership": "owned", "version": "1-platform-v1" if operation == "module.update" else "fixture1", "fingerprint": "a" * 64,
         **({"account_absent": False} if operation == "ssh.repair" else {}), **changes.get(operation.split(".")[0], {})} for operation in OPERATIONS]}


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root, data = tmp_path / "kit", tmp_path / "data"
    root.mkdir(); data.mkdir()
    monkeypatch.setenv("ELIRA_HELPNET_OPERATOR_ROOT", str(root))
    monkeypatch.setattr(support, "data_file", lambda name: data / name)
    public_key = base64.b64encode(b"p" * 32).decode("ascii")
    write_json(root / "clients.json", [{"peer": DEVICE, "name": "Factory label", "address": ADDRESS, "package_revision": 1}])
    write_json(root / "artifacts/wireguard/peers.json", [{"name": DEVICE, "address": ADDRESS, "public_key": public_key, "role": "client"}])
    write_json(root / "elira-support.json", {})
    write_json(root / "secrets/wireguard/enrollment" / (hashlib.sha256(b"factory label").hexdigest() + ".json"),
               {"id": DEVICE.removeprefix("client-"), "name": "Factory label", "address": ADDRESS, "public_key": public_key, "completed": True})
    write_json(root / f"secrets/wireguard/credentials/{DEVICE}.json", {"name": "Factory label", "address": ADDRESS, "public_key": public_key, "elira_grant": TOKEN})
    sources = {name: b"# inert portable source fixture\n" for name in service.REQUIRED_SOURCES}
    sources["scripts/build-endpoint-update.py"] = b"HELPNET_MAINTENANCE_PROTOCOL = 1\n"
    for name, content in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    write_json(root / "secrets/maintenance/source-manifest.json", {"version": 1, "protocol": 1,
               "files": {name: hashlib.sha256(content).hexdigest() for name, content in sources.items()}})
    built = []

    def build(selected_root, arguments):
        assert selected_root == root
        if arguments == ["--maintenance-prepare"]:
            (root / "secrets/maintenance/requests").mkdir(parents=True, exist_ok=True)
            return {"protocol": 1, "ready": True}
        assert arguments[:2] == ["--maintenance", "--device"]
        request = json.loads(Path(arguments[arguments.index("--request") + 1]).read_text(encoding="utf-8"))
        built.append(request)
        assert request["device"] == DEVICE and request["source_peer"] == DEVICE and request["source_revision"] == 1
        relative = "secrets/maintenance/artifacts/" + request["kind"] + "-" + request["artifact_revision"] + ".zip"
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        request_bytes = Path(arguments[arguments.index("--request") + 1]).read_bytes()
        source_sha = hashlib.sha256((root / "secrets/maintenance/source-manifest.json").read_bytes()).hexdigest()
        with zipfile.ZipFile(path, "x") as archive:
            archive.writestr("manifest.json", json.dumps({"protocol": 1, "device": DEVICE, "operations": request["operations"],
                "kind": request["kind"], "installation": request["expected_installation"], "created": request["created"], "expires": request["expires"],
                "request_id": request["artifact_revision"], "request_sha256": hashlib.sha256(request_bytes).hexdigest(), "source_manifest_sha256": source_sha,
                **({"network_metric": request["network_metric"]} if "network_metric" in request else {})}))
            archive.writestr("fixture.txt", "inert fixture; no executable content")
        entry = {"device": DEVICE, "kind": request["kind"], "path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                 "operations": request["operations"], "source_manifest_sha256": hashlib.sha256((root / "secrets/maintenance/source-manifest.json").read_bytes()).hexdigest()}
        ledger = root / "secrets/maintenance/ledger" / (request["artifact_revision"] + ".json")
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_bytes(request_bytes)
        catalog_path = root / "secrets/maintenance/catalog.json"
        catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else {"version": 1, "packages": []}
        catalog["packages"].append({**entry, "request_id": request["artifact_revision"], "request_sha256": hashlib.sha256(request_bytes).hexdigest()})
        write_json(catalog_path, catalog)
        return entry

    monkeypatch.setattr(service, "_run_builder", build)
    support.issue(DEVICE, "Factory label", ADDRESS, hashlib.sha256(TOKEN.encode()).hexdigest())
    support.register(DEVICE, TOKEN, ADDRESS, HANDLE, "FIXTURE-WIN", PIN)
    operator = FastAPI()
    operator.include_router(helpnet.router)
    operator.include_router(routes.router)
    registrar = helpnet_runtime.receipt_app()

    def private(path, body, **kwargs):
        return call(registrar, "POST", "/maintenance/" + path, port=8743, tls=True, address=ADDRESS, json=body, **kwargs)

    def identity(**changes):
        return {"protocol": 1, "device": DEVICE, "installation": HANDLE, "credential": CREDENTIAL, **changes}

    def bootstrap(**changes):
        return private("bootstrap", identity(grant=TOKEN, **changes))

    def ready():
        assert bootstrap().is_success
        assert private("poll", identity(claim=CLAIM)).json()["job"] is None
        assert private("poll", identity(claim=CLAIM, inventory=inventory())).is_success

    return {"root": root, "data": data, "operator": operator, "registrar": registrar, "private": private, "identity": identity,
            "bootstrap": bootstrap, "ready": ready, "built": built}


def plan_apply(fixture, operations=None, request_id=REQUEST):
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    body = {"request_id": request_id, "operations": operations or ["branding.repair"]}
    plan = call(fixture["operator"], "POST", url + "/plan", json=body)
    assert plan.is_success, plan.text
    apply = call(fixture["operator"], "POST", url + "/apply", json={"request_id": request_id, "plan_sha": plan.json()["plan_sha"]})
    assert apply.is_success, apply.text
    return plan.json(), apply.json()


def receipts(operations, **evidence):
    return [{"operation": operation, "status": "verified", "code": "verified", "evidence": {
        "identity_preserved": True, "configuration_preserved": True, "service_running": True, "task_ready": True, **evidence}} for operation in operations]


def offline_proof(fixture, **changes):
    with support._connection() as conn:
        job = conn.execute("SELECT * FROM maintenance_jobs ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()
        value = json.loads(job["plan_json"])
    return fixture["identity"](claim=CLAIM, reconcile_request_id=value["request_id"],
                                reconcile_manifest_sha256=value["manifest_sha256"],
                                reconcile_request_sha256=value["package"]["request_sha256"], **changes)


def test_bootstrap_hash_only_idempotence_recovery_ticket_and_private_envelope(fixture):
    assert fixture["bootstrap"]().json() == {"protocol": 1, "registered": True, "device": DEVICE, "registration_active": True}
    assert fixture["bootstrap"]().is_success
    assert fixture["private"]("bootstrap", fixture["identity"](grant=TOKEN, credential="n" * 43)).status_code == 409
    ticket, installation = store.recovery_ticket(DEVICE)
    assert installation == HANDLE
    body = fixture["identity"](grant=TOKEN, credential="n" * 43, recovery_ticket=ticket)
    assert fixture["private"]("bootstrap", body).is_success
    assert fixture["private"]("bootstrap", body).is_success
    assert fixture["private"]("bootstrap", {**body, "credential": "o" * 43}).status_code == 409
    with support._connection() as conn:
        row = dict(conn.execute("SELECT * FROM maintenance_credentials").fetchone())
        assert row["token_hash"] == store.digest("n" * 43) and "credential" not in row
        assert conn.execute("SELECT used FROM maintenance_recovery_tickets").fetchone()[0] is not None
    malformed = fixture["private"]("poll", fixture["identity"](claim="secret-invalid-value"))
    assert malformed.status_code == 422 and "secret-invalid-value" not in malformed.text and CREDENTIAL not in malformed.text
    body = fixture["identity"](grant=TOKEN)
    assert fixture["private"]("bootstrap", body, headers={"X-Forwarded-For": ADDRESS}).status_code == 403
    assert call(fixture["registrar"], "POST", "/maintenance/bootstrap", port=8743, tls=False, address=ADDRESS, json=body).status_code == 403
    assert call(fixture["registrar"], "POST", "/maintenance/bootstrap", port=8743, tls=True, address=ADDRESS,
                content=b"x" * 32769, headers={"Content-Type": "application/json"}).status_code == 413


def test_operator_requires_actual8742_not_forged_host_and_private_has_no_management(fixture):
    url = f"/api/helpnet/devices/{DEVICE}/maintenance/plan"
    body = {"request_id": REQUEST, "operations": ["branding.repair"]}
    assert call(fixture["operator"], "POST", url, port=8000, host="127.0.0.1:8742", json=body).status_code == 403
    assert call(fixture["operator"], "POST", url, address=ADDRESS, json=body).status_code == 403
    assert call(fixture["registrar"], "POST", url, port=8743, tls=True, address=ADDRESS, json=body).status_code == 404
    assert call(fixture["operator"], "GET", "/maintenance/poll").status_code == 404
    assert fixture["built"] == []


def test_exact_plan_apply_one_claim_package_and_verified_receipts(fixture):
    fixture["ready"]()
    plan, job = plan_apply(fixture, ["ssh.repair", "endpoint.repair"])
    assert job["state"] == "queued" and len(fixture["built"]) == 1
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    retry = call(fixture["operator"], "POST", url + "/plan", json={"request_id": REQUEST, "operations": ["ssh.repair", "endpoint.repair"]})
    assert retry.json()["plan_sha"] == plan["plan_sha"] and len(fixture["built"]) == 1
    assert call(fixture["operator"], "POST", url + "/apply", json={"request_id": REQUEST, "plan_sha": "0" * 64}).status_code == 409
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()["job"] is None
    first = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory())).json()["job"]
    second = fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()["job"]
    assert first == second and first["state"] == "running" and first["attempt"] == 1
    assert fixture["private"]("poll", fixture["identity"](claim="q" * 43)).status_code == 409
    lease = fixture["identity"](job_id=first["id"], lease=CLAIM)
    package = fixture["private"]("package", lease)
    assert package.is_success and package.headers["content-type"] == "application/zip"
    assert int(package.headers["content-length"]) == len(package.content) and hashlib.sha256(package.content).hexdigest() == first["package_sha256"]
    result = fixture["private"]("complete", {**lease, "receipts": receipts(first["operations"])})
    assert result.json()["state"] == "verified"
    assert fixture["private"]("complete", {**lease, "receipts": receipts(first["operations"])}).json() == result.json()
    for secret in (TOKEN, CREDENTIAL, CLAIM):
        assert secret not in json.dumps(result.json()) and secret not in json.dumps(job)


def test_inventory_change_blocks_apply_and_package_tamper_blocks_download(fixture):
    fixture["ready"]()
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    plan = call(fixture["operator"], "POST", url + "/plan", json={"request_id": REQUEST, "operations": ["branding.repair"]}).json()
    fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(branding={"fingerprint": "b" * 64})))
    assert call(fixture["operator"], "POST", url + "/apply", json={"request_id": REQUEST, "plan_sha": plan["plan_sha"]}).status_code == 409
    assert call(fixture["operator"], "DELETE", url + "/job").json()["state"] == "cancelled"
    _, _ = plan_apply(fixture, request_id="2" * 32)
    claimed = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(branding={"fingerprint": "b" * 64}))).json()["job"]
    path = next((fixture["root"] / "secrets/maintenance/artifacts").glob("repair-" + "2" * 32 + ".zip"))
    path.write_bytes(b"changed")
    assert fixture["private"]("package", fixture["identity"](job_id=claimed["id"], lease=CLAIM)).status_code == 409


def test_lease_expiry_never_retries_or_frees_device_before_original_completion(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    fixture["ready"]()
    _, _ = plan_apply(fixture)
    job = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory())).json()["job"]
    clock[0] += 901
    response = fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()
    assert response["job"]["id"] == job["id"] and response["job"]["state"] == "unconfirmed" and response["allowed_operations"] == []
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    assert call(fixture["operator"], "POST", url + "/plan", json={"request_id": "2" * 32, "operations": ["branding.repair"]}).status_code == 409
    assert len(fixture["built"]) == 1
    lease = fixture["identity"](job_id=job["id"], lease=CLAIM)
    assert fixture["private"]("package", lease).status_code == 409
    assert fixture["private"]("complete", {**lease, "receipts": receipts(job["operations"])}).json()["state"] == "verified"


def test_running_cancel_requires_fresh_authorization_and_truthful_component_evidence(fixture):
    fixture["ready"]()
    _, _ = plan_apply(fixture, ["ssh.repair"])
    job = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory())).json()["job"]
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    assert call(fixture["operator"], "DELETE", url + "/job").json()["state"] == "cancel_requested"
    auth = fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()
    assert auth["allowed_operations"] == [] and auth["job"]["state"] == "cancel_requested"
    bad = receipts(["ssh.repair"], service_running=False)
    result = fixture["private"]("complete", fixture["identity"](job_id=job["id"], lease=CLAIM, receipts=bad))
    assert result.json()["state"] == "failed"


def test_revocation_blocks_commands_inventory_and_full_retire_blocks_old_maintenance_key(fixture):
    fixture["ready"]()
    _, _ = plan_apply(fixture)
    before = store.state(DEVICE)
    support.revoke(DEVICE)
    blocked = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(branding={"fingerprint": "b" * 64}))).json()
    assert blocked["state"] == "blocked" and blocked["job"] is None and blocked["allowed_operations"] == []
    assert store.state(DEVICE)["inventory_revision"] == before["inventory_revision"]
    assert store.state(DEVICE)["job"]["state"] == "cancelled"
    support.retire(DEVICE, TOKEN, ADDRESS, HANDLE, full=True)
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM)).status_code == 403
    assert fixture["bootstrap"]().status_code == 403


def test_source_protocol_pin_is_checked_before_any_builder_invocation(fixture):
    fixture["ready"]()
    (fixture["root"] / "scripts/build-endpoint-update.py").write_text("# old builder which ignores unknown arguments\n")
    assert service.source_status()["maintenance_source_ready"] is False
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/plan",
                    json={"request_id": REQUEST, "operations": ["branding.repair"]})
    assert response.status_code == 503 and fixture["built"] == []


def test_public_inventory_and_explicit_missing_registration_recovery_are_not_get_side_effects(fixture):
    with support._connection(write=True) as conn:
        conn.execute("DELETE FROM events WHERE device=?", (DEVICE,))
        conn.execute("DELETE FROM host_keys WHERE device=?", (DEVICE,))
        conn.execute("DELETE FROM devices WHERE id=?", (DEVICE,))
    rows = call(fixture["operator"], "GET", "/api/helpnet/maintenance/devices").json()
    assert rows[0]["registration_state"] == "missing" and rows[0]["can_reregister"] is True and rows[0]["hostname"] is None
    assert support.enrollment_state(DEVICE)["state"] == "missing" and fixture["built"] == []
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                    json={"request_id": REQUEST, "kind": "initial_patch"})
    assert response.is_success and response.headers["content-type"] == "application/zip"
    assert support.enrollment_state(DEVICE)["state"] == "issued" and fixture["built"][0]["expected_installation"] is None
    retry = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                 json={"request_id": REQUEST, "kind": "initial_patch"})
    assert retry.content == response.content and len(fixture["built"]) == 1


def test_foreign_missing_ssh_account_cannot_be_claimed_by_repair_plan(fixture):
    fixture["ready"]()
    fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(ssh={"status": "missing", "ownership": "absent", "account_absent": True})))
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/plan", json={"request_id": REQUEST, "operations": ["ssh.repair"]})
    assert response.status_code == 409 and fixture["built"] == []


def test_registration_recovery_requires_real_receipt_then_local_finalization_only(fixture, monkeypatch):
    fixture["ready"]()
    support.revoke(DEVICE)
    plan, queued = plan_apply(fixture, ["registration.refresh"])
    assert support.enrollment_state(DEVICE)["state"] == "revoked"
    fresh = fixture["built"][-1]["new_registration_grant"]
    def receive(**changes):
        return call(fixture["registrar"], "POST", "/register", port=8743, tls=True, address=ADDRESS,
                    headers={"Authorization": "Bearer " + fresh}, json={"device": DEVICE, "installation": HANDLE, "hostname": "FIXTURE-WIN", "host_key": PIN, **changes})
    assert receive().status_code == 410  # A queued pull package has not received its sole lease yet.
    auth = fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()
    assert auth["allowed_operations"] == ["registration.refresh"] and auth["job"]["id"] == queued["id"]
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory())).status_code == 403
    assert receive(installation="2" * 32).status_code == 409
    assert receive(host_key=OTHER_PIN).status_code == 409
    assert support.enrollment_state(DEVICE)["state"] == "revoked"
    response = receive(hostname="FIXTURE-RENAMED")
    assert response.is_success and support.enrollment_state(DEVICE)["state"] == "registered"
    renamed = support.devices()[0]
    assert renamed["id"] == DEVICE and renamed["hostname"] == "FIXTURE-RENAMED" and renamed["rename_pending"] is True
    assert renamed["previous_hostname"] == "FIXTURE-WIN" and renamed["hostname_revision"] == 1
    assert len(support.devices()) == 1 and any(row["kind"] == "hostname_changed" for row in support.history(DEVICE))
    finalized = []

    def fail(root, request):
        finalized.append(request)
        raise support.Rejected(503, "fixed fixture failure")

    monkeypatch.setattr(service, "_run_finalizer", fail)
    lease = fixture["identity"](job_id=queued["id"], lease=CLAIM, receipts=receipts(["registration.refresh"]))
    result = fixture["private"]("complete", lease)
    assert result.json()["state"] == "finalizing" and result.json()["error"] == "factory_finalization_unconfirmed"
    assert support.enrollment_state(DEVICE)["state"] == "registered" and len(fixture["built"]) == 1
    assert finalized == [{"version": 1, "job_id": queued["id"], "device_id": DEVICE, "plan_sha256": plan["plan_sha"]}]

    def finish(root, request):
        finalized.append(request)
        return {"version": 1, "status": "verified", **{key: request[key] for key in ("job_id", "device_id", "plan_sha256")},
                "new_grant_sha256": store.digest(fresh), "credential_updated": True, "package_sha256": "e" * 64,
                "package_revision": 2, "directory_published": True, "identity_preserved": True}

    monkeypatch.setattr(service, "_run_finalizer", finish)
    url = f"/api/helpnet/devices/{DEVICE}/maintenance/finalize"
    retry = call(fixture["operator"], "POST", url, json={"request_id": REQUEST, "plan_sha": plan["plan_sha"]})
    assert retry.json()["state"] == "verified" and retry.json()["attempt"] == 1
    assert len(fixture["built"]) == 1 and finalized[0] == finalized[1]
    assert TOKEN not in json.dumps(retry.json()) and fresh not in json.dumps(retry.json())


def test_offline_registration_package_waits_for_authentic_receipt_and_keeps_same_job(fixture, monkeypatch):
    support.revoke(DEVICE)
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    response = call(fixture["operator"], "POST", url + "/package-download", json={"request_id": REQUEST,
                    "kind": "recovery", "operations": ["registration.refresh"]})
    assert response.is_success
    job = store.state(DEVICE)["job"]
    assert job["state"] == "awaiting_receipt" and job["download_kind"] == "recovery" and support.enrollment_state(DEVICE)["state"] == "revoked"
    fresh = fixture["built"][-1]["new_registration_grant"]
    assert fixture["private"]("bootstrap", fixture["identity"](grant=TOKEN, request_id=REQUEST)).status_code == 403
    ticket = fixture["built"][-1]["recovery_ticket"]
    boot = fixture["private"]("bootstrap", fixture["identity"](grant=TOKEN, request_id=REQUEST, recovery_ticket=ticket))
    assert boot.is_success and boot.json()["recovery_only"] is True
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()["job"]["reconcile_only"] is True
    call(fixture["registrar"], "POST", "/register", port=8743, tls=True, address=ADDRESS,
         headers={"Authorization": "Bearer " + fresh}, json={"device": DEVICE, "installation": HANDLE, "hostname": "FIXTURE-WIN", "host_key": PIN})
    monkeypatch.setattr(service, "_run_finalizer", lambda *args: (_ for _ in ()).throw(support.Rejected(503, "fixed fixture failure")))
    boot = fixture["private"]("bootstrap", fixture["identity"](grant=fresh, request_id=REQUEST))
    assert boot.is_success and store.state(DEVICE)["job"]["state"] == "awaiting_receipt"
    hint = fixture["private"]("poll", offline_proof(fixture)).json()["job"]
    assert hint["request_id"] == REQUEST and hint["mode"] == "offline_recovery" and hint["attempt"] == 1
    complete = fixture["private"]("complete", fixture["identity"](job_id=job["id"], lease=CLAIM, receipts=receipts(["registration.refresh"])))
    assert complete.is_success and complete.json()["state"] == "finalizing"
    assert store.state(DEVICE)["job"]["id"] == job["id"] and len(fixture["built"]) == 1


def test_initial_patch_durable_redelivery_and_data_only_completion(fixture):
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    body = {"request_id": REQUEST, "kind": "initial_patch"}
    first = call(fixture["operator"], "POST", url + "/package-download", json=body)
    again = call(fixture["operator"], "POST", url + "/package-download", json=body)
    assert first.is_success and first.content == again.content and len(fixture["built"]) == 1
    assert fixture["built"][-1]["expected_ssh_host_key"] == PIN
    assert "restore_registration_config" not in fixture["built"][-1]
    public = store.state(DEVICE)["job"]
    assert public["state"] == "awaiting_receipt" and public["download_kind"] == "initial_patch"
    assert call(fixture["operator"], "POST", url + "/package-download", json={**body, "request_id": "2" * 32}).status_code == 409
    assert fixture["bootstrap"]().status_code == 409  # A full-install/no-RID context cannot adopt an offline job.
    assert fixture["bootstrap"](request_id="2" * 32).status_code == 409
    assert fixture["bootstrap"](request_id=REQUEST).is_success
    hint = fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()["job"]
    assert hint["reconcile_only"] is True and hint["attempt"] == 0 and hint["lease_until"] is None
    proof = offline_proof(fixture)
    for key in ("reconcile_request_id", "reconcile_manifest_sha256", "reconcile_request_sha256"):
        wrong = {**proof, key: ("2" * 32 if key.endswith("id") else "0" * 64)}
        assert fixture["private"]("poll", wrong).status_code == 409
    assert fixture["private"]("poll", {**proof, "inventory": inventory()}).status_code == 422
    partial = dict(proof); partial.pop("reconcile_manifest_sha256")
    assert fixture["private"]("poll", partial).status_code == 422
    accepted = fixture["private"]("poll", proof).json()["job"]
    lease = fixture["identity"](job_id=accepted["id"], lease=CLAIM)
    assert accepted["attempt"] == 1 and accepted["mode"] == "offline_recovery"
    assert fixture["private"]("package", lease).status_code == 409  # No repeat execution/data download.
    result = fixture["private"]("complete", {**lease, "receipts": receipts(accepted["operations"])})
    assert result.is_success and result.json()["state"] == "verified"
    assert fixture["private"]("complete", {**lease, "receipts": receipts(accepted["operations"])}).json() == result.json()


def test_expired_offline_job_has_one_late_report_lease_without_execution_ttl_extension(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    assert call(fixture["operator"], "POST", url + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"}).is_success
    assert fixture["bootstrap"](request_id=REQUEST).is_success
    proof = offline_proof(fixture)
    deadline = store.state(DEVICE)["job"]["expires"]
    clock[0] += 3601
    assert store.state(DEVICE)["job"]["state"] == "unconfirmed"
    assert call(fixture["operator"], "POST", url + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"}).status_code == 410
    accepted = fixture["private"]("poll", proof).json()["job"]
    assert accepted["expires"] == deadline < clock[0] and accepted["lease_until"] == clock[0] + 900
    assert fixture["private"]("poll", {**proof, "claim": "q" * 43}).status_code == 409
    clock[0] += 901
    assert fixture["private"]("poll", proof).status_code == 409  # Never renew the report lease.
    assert fixture["private"]("complete", fixture["identity"](job_id=accepted["id"], lease=CLAIM,
           receipts=receipts(accepted["operations"]))).status_code == 409
    assert store.state(DEVICE)["job"]["state"] == "unconfirmed"


def test_revoked_late_receipt_is_only_data_and_full_retirement_always_denies(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    assert fixture["bootstrap"]().is_success
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    assert call(fixture["operator"], "POST", url + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"}).is_success
    proof = offline_proof(fixture)
    support.revoke(DEVICE)
    clock[0] += 3601
    blocked = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory())).json()
    assert blocked["state"] == "blocked" and blocked["job"] is None
    assert store.context(DEVICE)["inventory"] is None
    data = fixture["private"]("poll", proof).json()
    assert data["state"] == "blocked" and data["allowed_operations"] == [] and data["job"]["reconcile_only"] is True
    lease = fixture["identity"](job_id=data["job"]["id"], lease=CLAIM)
    response = fixture["private"]("complete", {**lease, "receipts": receipts(data["job"]["operations"])})
    assert response.json()["state"] == "unconfirmed" and support.enrollment_state(DEVICE)["state"] == "revoked"
    support.retire(DEVICE, TOKEN, ADDRESS, HANDLE, full=True)
    assert fixture["private"]("poll", proof).status_code == 403
    assert fixture["private"]("complete", {**lease, "receipts": receipts(data["job"]["operations"])}).status_code == 403


def test_first_registration_binds_unknown_offline_installation_only_after_real_receipt(fixture):
    with support._connection(write=True) as conn:
        conn.execute("UPDATE devices SET registered=NULL,installation=NULL,hostname=NULL WHERE id=?", (DEVICE,))
        conn.execute("DELETE FROM host_keys WHERE device=?", (DEVICE,))
        conn.execute("DELETE FROM events WHERE device=?", (DEVICE,))
    url = f"/api/helpnet/devices/{DEVICE}/maintenance/package-download"
    assert call(fixture["operator"], "POST", url, json={"request_id": REQUEST, "kind": "initial_patch"}).is_success
    assert fixture["built"][-1]["expected_installation"] is None
    assert fixture["bootstrap"]().status_code == 403
    registered = call(fixture["registrar"], "POST", "/register", port=8743, tls=True, address=ADDRESS,
         headers={"Authorization": "Bearer " + TOKEN}, json={"device": DEVICE, "installation": HANDLE, "hostname": "FIRST-WIN", "host_key": PIN})
    assert registered.json() == {"registered": True, "device": DEVICE}
    assert fixture["bootstrap"](request_id=REQUEST).is_success
    result = fixture["private"]("poll", offline_proof(fixture)).json()["job"]
    assert result["installation"] == HANDLE
    assert fixture["private"]("poll", {**offline_proof(fixture), "installation": "9" * 32}).status_code == 403
    result = fixture["private"]("complete", fixture["identity"](job_id=result["id"], lease=CLAIM, receipts=receipts(result["operations"])))
    assert result.json()["state"] == "verified"


def test_offline_cancel_never_frees_possible_local_worker_and_manifest_uses_raw_bytes(fixture):
    url = f"/api/helpnet/devices/{DEVICE}/maintenance"
    response = call(fixture["operator"], "POST", url + "/package-download", json={"request_id": REQUEST, "kind": "initial_patch"})
    assert response.is_success
    assert fixture["bootstrap"](request_id=REQUEST).is_success
    with support._connection() as conn:
        plan = json.loads(conn.execute("SELECT plan_json FROM maintenance_jobs").fetchone()[0])
    with zipfile.ZipFile(fixture["root"] / plan["package"]["path"]) as archive:
        raw = archive.read("manifest.json")
    assert hashlib.sha256(raw).hexdigest() == plan["manifest_sha256"]
    assert store.digest(store.canonical(json.loads(raw))) != plan["manifest_sha256"]
    assert call(fixture["operator"], "DELETE", url + "/job").json()["state"] == "cancel_requested"
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()["allowed_operations"] == []
    assert call(fixture["operator"], "POST", url + "/package-download", json={"request_id": "2" * 32, "kind": "initial_patch"}).status_code == 409


def test_unlisted_installer_payload_blocks_readiness_and_builder_before_any_mutation(fixture):
    assert service.source_status()["maintenance_source_ready"] is True
    (fixture["root"] / "client-package/Foreign.ps1").write_bytes(b"# unlisted inert fixture\n")
    assert service.source_status()["maintenance_source_ready"] is False
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                    json={"request_id": REQUEST, "kind": "initial_patch"})
    assert response.status_code == 503 and fixture["built"] == [] and store.state(DEVICE)["job"] is None


def test_revoked_offline_bootstrap_accepts_exact_pending_grant_ticket_without_unrevoking(fixture):
    support.revoke(DEVICE)
    url = f"/api/helpnet/devices/{DEVICE}/maintenance/package-download"
    assert call(fixture["operator"], "POST", url, json={"request_id": REQUEST, "kind": "recovery", "operations": ["registration.refresh"]}).is_success
    request = fixture["built"][-1]
    assert request["restore_registration_config"] is True and request["expected_ssh_host_key"] == PIN
    body = fixture["identity"](grant=request["new_registration_grant"], recovery_ticket=request["recovery_ticket"], request_id=REQUEST)
    assert fixture["private"]("bootstrap", {**body, "request_id": "2" * 32}).status_code == 403
    assert fixture["private"]("bootstrap", {**body, "installation": "2" * 32}).status_code == 403
    assert fixture["private"]("bootstrap", {**body, "recovery_ticket": "z" * 43}).status_code == 403
    assert fixture["private"]("bootstrap", body).json()["recovery_only"] is True
    assert fixture["private"]("bootstrap", body).json()["registration_active"] is False
    assert fixture["private"]("bootstrap", body).is_success  # Same persisted credential after lost bootstrap ACK.
    assert fixture["private"]("bootstrap", {**body, "credential": "n" * 43}).status_code == 403
    assert support.enrollment_state(DEVICE)["state"] == "revoked"
    poll = fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()
    assert poll["state"] == "active" and poll["allowed_operations"] == ["registration.refresh"]
    assert poll["job"]["reconcile_only"] is True and store.context(DEVICE)["inventory"] is None


def test_unused_old_ticket_cannot_replace_key_during_different_offline_job(fixture):
    assert fixture["bootstrap"]().is_success
    old_ticket, _ = store.recovery_ticket(DEVICE)
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                    json={"request_id": REQUEST, "kind": "initial_patch"})
    assert response.is_success
    current_ticket = fixture["built"][-1]["recovery_ticket"]
    replacement = fixture["identity"](grant=TOKEN, credential="n" * 43, request_id=REQUEST)
    assert fixture["private"]("bootstrap", {**replacement, "recovery_ticket": old_ticket}).status_code == 409
    assert fixture["private"]("bootstrap", {**replacement, "request_id": "2" * 32, "recovery_ticket": current_ticket}).status_code == 409
    assert fixture["bootstrap"]().is_success  # Same original persisted credential remains idempotent.
    assert fixture["private"]("bootstrap", {**replacement, "recovery_ticket": current_ticket}).is_success
    assert fixture["private"]("bootstrap", {**replacement, "recovery_ticket": current_ticket}).is_success
    with support._connection() as conn:
        assert conn.execute("SELECT token_hash FROM maintenance_credentials").fetchone()[0] == store.digest("n" * 43)
        assert conn.execute("SELECT used FROM maintenance_recovery_tickets WHERE token_hash=?", (store.digest(old_ticket),)).fetchone()[0] is None


@pytest.mark.parametrize("kind,operations", [("initial_patch", ["registration.refresh", "module.update"]), ("recovery", ["vpn.repair"])])
def test_stale_factory_grant_blocks_only_active_cfg_restore_not_local_bootstrap_or_other_packets(fixture, kind, operations):
    path = fixture["root"] / f"secrets/wireguard/credentials/{DEVICE}.json"
    saved = json.loads(path.read_text())
    saved["elira_grant"] = "z" * 43
    write_json(path, saved)
    assert fixture["bootstrap"]().is_success  # Actual LOCAL grant is authoritative for healthy client auth.
    url = f"/api/helpnet/devices/{DEVICE}/maintenance/package-download"
    rejected = call(fixture["operator"], "POST", url, json={"request_id": REQUEST, "kind": "recovery", "operations": ["registration.refresh"]})
    assert rejected.status_code == 409 and fixture["built"] == [] and store.state(DEVICE)["job"] is None
    with support._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM maintenance_recovery_tickets").fetchone()[0] == 0
    assert support.enrollment_state(DEVICE)["state"] == "registered"
    assert call(fixture["operator"], "POST", url, json={"request_id": "2" * 32, "kind": kind, "operations": operations}).is_success


def test_active_cfg_restore_request_pins_actual_active_grant_without_fresh_reissue(fixture):
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download",
                    json={"request_id": REQUEST, "kind": "recovery", "operations": ["registration.refresh", "module.update"]})
    assert response.is_success
    request = fixture["built"][-1]
    assert request["restore_registration_config"] is True and request["expected_active_grant_sha256"] == store.digest(TOKEN)
    assert request["expected_ssh_host_key"] == PIN and "new_registration_grant" not in request


def test_active_client_with_stale_factory_grant_bootstraps_but_never_reregisters(fixture):
    support.revoke(DEVICE)
    token = "v" * 43
    support.reserve_reenrollment(DEVICE, "Factory label", ADDRESS, support.devices()[0]["revoked"], store.digest(token))
    support.register(DEVICE, token, ADDRESS, HANDLE, "FIXTURE-WIN", PIN)
    assert fixture["private"]("bootstrap", fixture["identity"](grant=token)).is_success
    rows = call(fixture["operator"], "GET", "/api/helpnet/maintenance/devices").json()
    assert rows[0]["registration_state"] == "registered" and rows[0]["can_reregister"] is False
    assert rows[0]["package_sync_required"] is True
    assert json.loads((fixture["root"] / f"secrets/wireguard/credentials/{DEVICE}.json").read_text())["elira_grant"] == TOKEN


def test_two_claims_race_only_one_attempt_wins_and_factory_drift_stops_next_component(fixture):
    fixture["ready"]()
    plan_apply(fixture)
    gate = threading.Barrier(2)

    def claim(value):
        gate.wait(timeout=5)
        return fixture["private"]("poll", fixture["identity"](claim=value, inventory=inventory()))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, [CLAIM, "q" * 43]))
    assert sorted(item.status_code for item in results) == [200, 409]
    winning = CLAIM if results[0].is_success else "q" * 43
    path = fixture["root"] / "clients.json"
    clients = json.loads(path.read_text())
    clients[0]["package_revision"] = 2
    write_json(path, clients)
    auth = fixture["private"]("poll", fixture["identity"](claim=winning)).json()
    assert auth["allowed_operations"] == [] and auth["job"]["state"] == "cancel_requested" and auth["job"]["attempt"] == 1


def test_expired_recovery_ticket_cannot_rotate_key_and_wrong_software_identity_never_bootstraps(fixture, monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    assert fixture["bootstrap"]().is_success
    ticket, _ = store.recovery_ticket(DEVICE)
    clock[0] += 3601
    assert fixture["private"]("bootstrap", fixture["identity"](grant=TOKEN, credential="n" * 43, recovery_ticket=ticket)).status_code == 409
    assert fixture["private"]("bootstrap", fixture["identity"](grant=TOKEN, installation="2" * 32)).status_code == 403
    assert fixture["private"]("bootstrap", fixture["identity"](grant="y" * 43)).status_code == 403
    assert fixture["private"]("bootstrap", fixture["identity"](grant=TOKEN, protocol=True)).status_code == 422
    with support._connection() as conn:
        assert conn.execute("SELECT token_hash FROM maintenance_credentials").fetchone()[0] == store.digest(CREDENTIAL)


def test_matching_manifest_for_an_old_unknown_argv_builder_is_still_rejected_before_execution(fixture):
    fixture["ready"]()
    entry = fixture["root"] / "scripts/build-endpoint-update.py"
    entry.write_bytes(b"# old script without the maintenance dispatch marker\n")
    path = fixture["root"] / "secrets/maintenance/source-manifest.json"
    manifest = json.loads(path.read_text())
    manifest["files"]["scripts/build-endpoint-update.py"] = hashlib.sha256(entry.read_bytes()).hexdigest()
    write_json(path, manifest)
    assert service.source_status()["maintenance_source_ready"] is False
    with pytest.raises(support.Rejected):
        service.plan(DEVICE, REQUEST, ["branding.repair"])
    assert fixture["built"] == []


def test_source_readiness_accepts_only_exact_legacy_or_platform_profiles(fixture):
    root = fixture["root"]
    path = root / "secrets/maintenance/source-manifest.json"
    current = json.loads(path.read_text())
    assert len(current["files"]) == 35
    assert service.source_status()["maintenance_source_ready"] is True
    platform = "client-package/Get-HelpnetPlatform.ps1"
    original = (root / platform).read_bytes()
    legacy = json.loads(path.read_text())
    del legacy["files"][platform]
    (root / platform).unlink()
    write_json(path, legacy)
    assert set(legacy["files"]) == service.LEGACY_REQUIRED_SOURCES
    assert service.source_status()["maintenance_source_ready"] is True
    (root / platform).write_bytes(original)
    assert service.source_status()["maintenance_source_ready"] is False  # unlisted executable
    write_json(path, current)
    assert service.source_status()["maintenance_source_ready"] is True
    (root / platform).write_bytes(original + b"changed")
    assert service.source_status()["maintenance_source_ready"] is False
    (root / platform).write_bytes(original)
    extra = root / "client-package/Unreviewed.ps1"
    extra.write_bytes(b"inert")
    current["files"]["client-package/Unreviewed.ps1"] = hashlib.sha256(b"inert").hexdigest()
    write_json(path, current)
    assert service.source_status()["maintenance_source_ready"] is False
    assert fixture["built"] == []


def test_source_profile_upgrade_does_not_schedule_update_or_rotate_bound_credentials(fixture):
    fixture["ready"]()
    root = fixture["root"]
    path = root / "secrets/maintenance/source-manifest.json"
    current = json.loads(path.read_text())
    platform = "client-package/Get-HelpnetPlatform.ps1"
    original = (root / platform).read_bytes()
    legacy = json.loads(path.read_text())
    del legacy["files"][platform]
    (root / platform).unlink()
    write_json(path, legacy)
    old_status = service.source_status()
    with support._connection() as conn:
        credentials = [tuple(row) for row in conn.execute("SELECT * FROM maintenance_credentials")]
        jobs = [tuple(row) for row in conn.execute("SELECT * FROM maintenance_jobs")]
    (root / platform).write_bytes(original)
    write_json(path, current)
    new_status = service.source_status()
    assert old_status["maintenance_source_ready"] is new_status["maintenance_source_ready"] is True
    assert old_status["maintenance_source_manifest_sha256"] != new_status["maintenance_source_manifest_sha256"]
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()["job"] is None
    with support._connection() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM maintenance_credentials")] == credentials
        assert [tuple(row) for row in conn.execute("SELECT * FROM maintenance_jobs")] == jobs
    assert fixture["built"] == []


def test_legacy_module_mixed_pull_plan_refuses_before_builder_job_or_lease(fixture):
    fixture["ready"]()
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(module={"version": "1"}))).is_success
    with support._connection() as conn:
        credentials = [tuple(row) for row in conn.execute("SELECT * FROM maintenance_credentials")]
    with pytest.raises(support.Rejected, match="needs_module_update") as error:
        service.plan(DEVICE, REQUEST, ["ssh.repair", "module.update"])
    assert error.value.status == 409
    assert fixture["built"] == []
    assert not (fixture["root"] / "secrets/maintenance/requests").exists()
    with support._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM maintenance_jobs").fetchone()[0] == 0
        assert [tuple(row) for row in conn.execute("SELECT * FROM maintenance_credentials")] == credentials


@pytest.mark.parametrize("profile", ["legacy_update_only", "platform_mixed", "old_source_mixed"])
def test_pull_platform_bridge_allows_only_the_supported_transition(profile, fixture):
    fixture["ready"]()
    old_module = profile != "platform_mixed"
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(module={"version": "1" if old_module else "1-platform-v1"}))).is_success
    if profile == "old_source_mixed":
        path = fixture["root"] / "secrets/maintenance/source-manifest.json"
        source = json.loads(path.read_text())
        del source["files"]["client-package/Get-HelpnetPlatform.ps1"]
        (fixture["root"] / "client-package/Get-HelpnetPlatform.ps1").unlink()
        write_json(path, source)
    operations = ["module.update"] if profile == "legacy_update_only" else ["ssh.repair", "module.update"]
    assert service.plan(DEVICE, REQUEST, operations)["state"] == "planned"
    assert len(fixture["built"]) == 1


@pytest.mark.parametrize("state", ["missing", "foreign", "unknown", "stale"])
def test_unproven_platform_module_cannot_plan_a_mixed_pull_repair(state, fixture):
    fixture["ready"]()
    change = {"status": "missing"} if state == "missing" else {"ownership": "foreign"} if state == "foreign" else {"status": "unknown"} if state == "unknown" else {}
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(module=change))).is_success
    if state == "stale":
        with support._connection(write=True) as conn:
            conn.execute("UPDATE maintenance_inventory SET last_seen=0 WHERE device=?", (DEVICE,))
    with pytest.raises(support.Rejected) as error:
        service.plan(DEVICE, REQUEST, ["ssh.repair", "module.update"])
    assert error.value.status == 409
    assert fixture["built"] == []
    with support._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM maintenance_jobs").fetchone()[0] == 0


@pytest.mark.parametrize("module_state", ["legacy", "unproven"])
def test_revoked_old_platform_pull_requires_offline_recovery_before_any_side_effect(module_state, fixture, monkeypatch):
    if module_state == "legacy":
        fixture["ready"]()
        assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(module={"version": "1"}))).is_success
    else:
        assert fixture["bootstrap"]().is_success
    support.revoke(DEVICE)
    with support._connection() as conn:
        credentials = [tuple(row) for row in conn.execute("SELECT * FROM maintenance_credentials")]
        grant = conn.execute("SELECT grant_hash FROM devices WHERE id=?", (DEVICE,)).fetchone()[0]
    monkeypatch.setattr(service.secrets, "token_urlsafe", lambda *_: pytest.fail("must refuse before creating a new grant"))
    with pytest.raises(support.Rejected, match="needs_offline_recovery") as error:
        service.plan(DEVICE, REQUEST, ["registration.refresh"])
    assert error.value.status == 409 and fixture["built"] == []
    assert not (fixture["root"] / "secrets/maintenance/requests").exists()
    with support._connection() as conn:
        for table in ("maintenance_jobs", "maintenance_recovery_tickets", "pending_enrollments"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert [tuple(row) for row in conn.execute("SELECT * FROM maintenance_credentials")] == credentials
        assert conn.execute("SELECT grant_hash FROM devices WHERE id=?", (DEVICE,)).fetchone()[0] == grant


def test_revoked_old_platform_module_keeps_existing_offline_recovery_download(fixture):
    fixture["ready"]()
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(module={"version": "1"}))).is_success
    support.revoke(DEVICE)
    archive = service.download(DEVICE, REQUEST, "recovery", ["registration.refresh"])
    assert archive.is_file() and len(fixture["built"]) == 1
    assert fixture["built"][0]["kind"] == "recovery"
    with support._connection() as conn:
        job = dict(conn.execute("SELECT * FROM maintenance_jobs").fetchone())
    assert job["state"] == "awaiting_receipt" and job["attempt"] == 0 and job["lease_hash"] is None
    assert json.loads(job["plan_json"])["mode"] == "offline_recovery"


def test_v3_to_v4_migration_preserves_existing_records_and_adds_only_empty_maintenance_tables(fixture):
    before = support.devices(), support.history(DEVICE), support.target(DEVICE)
    with sqlite3.connect(fixture["data"] / "helpnet_support.sqlite3") as conn:
        conn.executescript("""DROP TABLE maintenance_downloads; DROP TABLE maintenance_recovery_tickets;
            DROP TABLE maintenance_jobs; DROP TABLE maintenance_inventory; DROP TABLE maintenance_credentials;
            PRAGMA user_version=3;""")
    gate = threading.Barrier(4)
    def role(_):
        gate.wait(timeout=5)
        return support.devices()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(role, range(4)))
    assert all(rows == before[0] for rows in results)
    assert (support.devices(), support.history(DEVICE), support.target(DEVICE)) == before
    with support._connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table in ("maintenance_credentials", "maintenance_inventory", "maintenance_jobs", "maintenance_recovery_tickets", "maintenance_downloads"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_prepared_grant_is_reused_after_server_plan_interruption_not_minted_twice(fixture, monkeypatch):
    fixture["ready"]()
    support.revoke(DEVICE)
    original = store.plan
    monkeypatch.setattr(store, "plan", lambda *args, **kwargs: (_ for _ in ()).throw(support.Rejected(503, "fixture interruption before plan commit")))
    url = f"/api/helpnet/devices/{DEVICE}/maintenance/plan"
    body = {"request_id": "11111111-1111-1111-1111-111111111111", "operations": ["registration.refresh"]}
    assert call(fixture["operator"], "POST", url, json=body).status_code == 503
    assert len(fixture["built"]) == 1 and support.enrollment_state(DEVICE)["state"] == "revoked"
    grant = fixture["built"][0]["new_registration_grant"]
    monkeypatch.setattr(store, "plan", original)
    response = call(fixture["operator"], "POST", url, json=body)
    assert response.is_success and len(fixture["built"]) == 1
    with support._connection() as conn:
        row = conn.execute("SELECT request_id,plan_json FROM maintenance_jobs").fetchone()
        assert row["request_id"] == REQUEST and json.loads(row["plan_json"])["reenrollment_grant_hash"] == store.digest(grant)
        assert conn.execute("SELECT COUNT(*) FROM pending_enrollments").fetchone()[0] == 0  # Apply is still required.


def test_only_explicit_recovery_renews_an_expired_never_registered_issue(fixture, monkeypatch):
    with support._connection(write=True) as conn:
        conn.execute("DELETE FROM events WHERE device=?", (DEVICE,))
        conn.execute("DELETE FROM host_keys WHERE device=?", (DEVICE,))
        conn.execute("UPDATE devices SET installation=NULL,hostname=NULL,registered=NULL,expires=1 WHERE id=?", (DEVICE,))
    rows = call(fixture["operator"], "GET", "/api/helpnet/maintenance/devices").json()
    assert rows[0]["registration_state"] == "issued" and rows[0]["can_reregister"] is True
    assert support.enrollment_state(DEVICE)["expires"] == 1
    response = call(fixture["operator"], "POST", f"/api/helpnet/devices/{DEVICE}/maintenance/package-download", json={"request_id": REQUEST, "kind": "initial_patch"})
    assert response.is_success and support.enrollment_state(DEVICE)["expires"] > 1
    assert support.enrollment_state(DEVICE)["state"] == "issued" and support.devices() == []


def test_even_a_preissued_recovery_ticket_cannot_rotate_key_during_an_active_job(fixture):
    fixture["ready"]()
    ticket, _ = store.recovery_ticket(DEVICE)
    plan_apply(fixture)
    assert fixture["private"]("bootstrap", fixture["identity"](grant=TOKEN, credential="n" * 43, recovery_ticket=ticket)).status_code == 409
    assert fixture["bootstrap"]().is_success  # Idempotent bootstrap of the same accepted key stays safe.
    with support._connection() as conn:
        assert conn.execute("SELECT token_hash FROM maintenance_credentials").fetchone()[0] == store.digest(CREDENTIAL)
