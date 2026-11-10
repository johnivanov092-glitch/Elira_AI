"""Deliver one immutable personal package through a short-lived code on the existing VPN."""
from __future__ import annotations

import json
from pathlib import Path
import re

from app.application.it_ops import helpnet_maintenance as maintenance
from app.infrastructure.it_ops import bootstrap as store, maintenance as jobs, support

normalize_code = store.normalize_code
_SHA = re.compile(r"[a-f0-9]{64}\Z")


def status(device):
    return store.status(device)


def _scope(device, request_id=None):
    current = jobs.context(device)
    if current["revoked"] is not None or current["registered"] is None or not current["installation"]:
        raise support.Rejected(409, "Код доступен только для действующей регистрации ПК Helpnet.")
    pending = jobs.state(device)["job"] if request_id else None
    if (pending and pending["request_id"] == request_id and pending["state"] == "awaiting_receipt"
            and pending["attempt"] == 0 and pending["download_kind"] in {"initial_patch", "recovery"}):
        return pending["download_kind"], pending["operations"]
    if jobs.partial_initial_recovery(device) is not None:
        return "initial_patch", ["registration.refresh", "module.update"]
    return ("recovery", ["module.update"]) if current["credential_ready"] else ("initial_patch", ["registration.refresh", "module.update"])


def issue(device, request_id):
    previous = store.replay(device, request_id)
    if previous:
        return previous
    binding = maintenance._binding(device)
    kind, operations = _scope(device, request_id)
    maintenance.download(device, request_id, kind, operations)
    prepared = store.prepared(device, request_id)
    _validate(prepared["plan"], binding["binding_sha"])
    return store.issue(device, request_id, binding["binding_sha"])


def issue_after_operator_cancel(device, request_id, *, job_id, plan_sha, row_sha256, operator_action):
    """Operator-only local repair; validates existing bytes before any state change."""
    binding = maintenance._binding(device)
    prepared = store.prepared(device, request_id)
    _validate(prepared["plan"], binding["binding_sha"])
    with support._connection() as conn:
        row = jobs._live(conn, device)
        credential = conn.execute("SELECT * FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
        proof = store._partial_initial_recovery(conn, row, prepared["job"], prepared["plan"], credential)
    if not proof:
        raise support.Rejected(409, "Подтверждённая предыдущая попытка не соответствует этой выдаче.")
    ledger = maintenance._json(maintenance._root(), "secrets/maintenance/ledger/" + request_id + ".json", 32768)
    expected = {"package_id": proof["metadata_package_id"], "receipt_sha256": proof["reports"]["metadata_receipt_sha256"],
                "worker_sha256": proof["worker_sha256"], "platform_sha256": proof["platform_sha256"],
                "request_id": proof["request_id"], "credential_sha256": proof["credential_sha256"]}
    if ledger.get("metadata_recovery") != expected:
        raise support.Rejected(409, "Пакет не сохраняет точные прежние метаданные и ключ обслуживания.")
    return store.issue_after_operator_cancel(device, request_id, binding["binding_sha"], job_id=job_id, plan_sha=plan_sha,
                                              row_sha256=row_sha256, operator_action=operator_action)


def replace(device, issue_id, request_id):
    binding = maintenance._binding(device)
    current = store.status(device)["issue"]
    if current and current["id"] == issue_id:
        _validate(store.prepared(device, current["package_request_id"])["plan"], binding["binding_sha"])
    return store.replace(device, issue_id, request_id, binding["binding_sha"])


def revoke(device, issue_id):
    return store.revoke(device, issue_id)


def _validate(plan, binding):
    root = maintenance._root()
    entry = plan["package"]
    source = maintenance._sources(root)
    if plan["binding"] != binding or plan["mode"] != "offline_recovery":
        raise support.Rejected(409, "Исходная выдача установщика изменилась.")
    path = maintenance._validate_package(root, entry, plan["device"], entry["kind"], plan["operations"], source)
    maintenance._delivery_expiry(entry)
    proof = maintenance._package_proof(entry)
    if proof["manifest_sha256"] != plan["manifest_sha256"]:
        raise support.Rejected(409, "Манифест исходного пакета установщика изменился.")
    return path


def _authorized(body, address, action):
    authorized = store.authorize(body, address, action=action)
    binding = maintenance._binding(body["device"], client=True)
    if binding["binding_sha"] != authorized["issue"]["binding"]:
        raise support.Rejected(403, "Допуск установщика Helpnet отклонён.")
    return authorized, binding


def _descriptor(authorized, path):
    issue, plan = authorized["issue"], authorized["plan"]
    entry = plan["package"]
    return {"issue_id": issue["id"], "job_id": issue["job_id"], "device": issue["device"], "installation": plan["installation"],
            "package_request_id": issue["package_request_id"], "kind": entry["kind"], "operations": plan["operations"],
            "package_sha256": entry["sha256"], "manifest_sha256": plan["manifest_sha256"], "request_sha256": entry["request_sha256"],
            "source_manifest_sha256": entry["source_manifest_sha256"], "size": path.stat().st_size,
            "expires_at": issue["package_expires"], "code_expires_at": issue["expires"]}


def redeem(body, address):
    authorized, binding = _authorized(body, address, "inspect")
    path = _validate(authorized["plan"], binding["binding_sha"])
    # The second locked check resolves parallel claimants and races during byte validation.
    authorized = store.authorize(body, address, action="claim", binding=binding["binding_sha"], plan_sha=authorized["job"]["plan_sha"])
    return {"protocol": 1, "descriptor": _descriptor(authorized, path), "job": jobs.public_job(authorized["job"])}


def package(body, address):
    authorized, binding = _authorized(body, address, "package")
    return _validate(authorized["plan"], binding["binding_sha"])


def client_status(body, address):
    authorized, _ = _authorized(body, address, "status")
    return {"protocol": 1, "issue": authorized["metadata"], "job": jobs.public_job(authorized["job"])}


def installer():
    root = Path(__file__).resolve().parents[4]
    relative = "integrations/helpnet/bootstrap/"
    try:
        receipt_path = maintenance._plain(root, relative + "artifact.json")
        path = maintenance._plain(root, relative + "Helpnet-Setup.exe")
        if not receipt_path.is_file() or receipt_path.stat().st_size > 32768 or not path.is_file():
            raise ValueError("artifact")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (not isinstance(receipt, dict) or receipt.get("protocol") != 1 or type(receipt.get("protocol")) is not int
                or receipt.get("filename") != "Helpnet-Setup.exe" or type(receipt.get("size")) is not int
                or not 1 <= receipt["size"] <= 16 * 1024 * 1024 or path.stat().st_size != receipt["size"]
                or not isinstance(receipt.get("sha256"), str) or not _SHA.fullmatch(receipt["sha256"])
                or maintenance._sha(path) != receipt["sha256"]):
            raise ValueError("receipt")
        return path
    except (OSError, ValueError, TypeError) as exc:
        raise support.Rejected(503, "Общий установщик Helpnet ещё не подготовлен или изменился.") from exc
