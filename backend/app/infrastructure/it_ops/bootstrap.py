"""One-time delivery authorization for existing Helpnet installer jobs, not an executor."""
from __future__ import annotations

import json
import re
import secrets
import time
import uuid

from app.infrastructure.it_ops import maintenance, support
from app.infrastructure.it_ops.maintenance_schema import BOOTSTRAP_SCHEMA

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RAW_CODE = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}\Z", re.ASCII | re.IGNORECASE)
_GROUPED_CODE = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{5}){3}-[0-9A-HJKMNP-TV-Z]{6}\Z", re.ASCII | re.IGNORECASE)
_DENIED = "Допуск установщика Helpnet отклонён."
_RATE = "Слишком много неуспешных запросов установщика Helpnet. Повторите позже."


def normalize_code(value):
    if not isinstance(value, str) or not value.isascii() or not (_RAW_CODE.fullmatch(value) or _GROUPED_CODE.fullmatch(value)):
        raise ValueError("Invalid bootstrap code")
    return value.replace("-", "").upper()


def _code():
    number = int.from_bytes(secrets.token_bytes(16), "big")
    result = "".join(_ALPHABET[(number >> shift) & 31] for shift in range(125, -1, -5))
    return result, "-".join((result[:5], result[5:10], result[10:15], result[15:20], result[20:]))


def _hash(kind, value):
    return maintenance.digest("helpnet-bootstrap-" + kind + "-v1:" + value)


def _schema(conn):
    # executescript would implicitly commit the surrounding BEGIN IMMEDIATE.
    for statement in BOOTSTRAP_SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_bootstrap_codes'").fetchone() is not None


def _active(conn, device):
    row = maintenance._live(conn, device)
    if row["revoked"] is not None or row["registered"] is None or row["installation"] is None:
        raise support.Rejected(409, "Код доступен только для действующей регистрации ПК Helpnet.")
    return row


def _latest(conn, device):
    return conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE device=? ORDER BY created DESC,rowid DESC LIMIT 1", (device,)).fetchone()


def _job(conn, issue):
    row = conn.execute("SELECT * FROM maintenance_jobs WHERE id=? AND device=?", (issue["job_id"], issue["device"])).fetchone()
    if not row or row["plan_sha"] != issue["plan_sha"]:
        raise support.Rejected(409, "Исходное задание установщика изменилось.")
    return row, json.loads(row["plan_json"])


def _metadata(conn, issue, *, now=None):
    now = time.time() if now is None else now
    job, plan = _job(conn, issue)
    row = support._device(conn, issue["device"])
    current = _latest(conn, issue["device"])
    invalid_identity = maintenance.identity(row) != issue["identity"] or row["revoked"] is not None
    state = ("revoked" if issue["revoked"] is not None or invalid_identity else "claimed" if issue["claimed"] is not None
             else "expired" if issue["expires"] <= now else "issued")
    mutable = (current["id"] == issue["id"] and issue["claimed"] is None and issue["revoked"] is None and not invalid_identity
               and issue["package_expires"] > now and job["state"] == "awaiting_receipt" and job["attempt"] == 0)
    package = plan["package"]
    return {"id": issue["id"], "device": issue["device"], "request_id": issue["request_id"],
            "package_request_id": issue["package_request_id"], "job_id": issue["job_id"], "kind": package["kind"],
            "operations": plan["operations"], "package_sha256": package["sha256"], "manifest_sha256": plan["manifest_sha256"],
            "request_sha256": package["request_sha256"], "source_manifest_sha256": package["source_manifest_sha256"],
            "created_at": issue["created"], "expires_at": issue["expires"], "package_expires_at": issue["package_expires"],
            "state": state, "claimed_at": issue["claimed"], "can_replace": bool(mutable), "can_revoke": bool(mutable)}


def status(device):
    with support._connection(write=True) as conn:
        support._device(conn, device)
        if not _exists(conn):
            return {"protocol": 1, "issue": None}
        maintenance._expire(conn, device, time.time())
        issue = _latest(conn, device)
        return {"protocol": 1, "issue": _metadata(conn, issue) if issue else None}


def replay(device, request_id):
    with support._connection() as conn:
        _active(conn, device)
        if not _exists(conn):
            return None
        old = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        return {"protocol": 1, "issue": _metadata(conn, old)} if old else None


def prepared(device, request_id):
    with support._connection() as conn:
        download = conn.execute("SELECT * FROM maintenance_downloads WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if not download:
            raise support.Rejected(409, "Персональный пакет установщика не подготовлен.")
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE id=? AND device=?", (download["job_id"], device)).fetchone()
        if not job:
            raise support.Rejected(409, "Задание персонального пакета отсутствует.")
        return {"job": dict(job), "plan": json.loads(job["plan_json"]), "package": json.loads(download["descriptor_json"])}


def _partial_initial_recovery(conn, row, job, plan, credential):
    """The immediately preceding accepted failure owns the retained credential."""
    previous = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND id<>? AND created<=? "
                            "ORDER BY created DESC,rowid DESC LIMIT 1", (row["id"], job["id"], job["created"])).fetchone()
    if not previous or previous["state"] != "failed" or previous["error"] != "initial_bootstrap_failed":
        return None
    proof = maintenance._partial_initial_root(conn, row, previous)
    if (not proof or not credential or credential["disabled"] or credential["installation"] != row["installation"]
            or credential["token_hash"] != proof.get("credential_sha256") or proof.get("installation") != row["installation"]
            or json.loads(previous["plan_json"]).get("identity") != maintenance.identity(row)
            or plan.get("identity") != maintenance.identity(row) or plan.get("recovery_ticket_hash") is not None):
        return None
    return proof


def _insert(conn, device, request_id, job, plan, binding, now):
    # Retain the latest issue for operator diagnosis; prune only old superseded proof.
    conn.execute("DELETE FROM maintenance_bootstrap_codes WHERE package_expires<? AND id NOT IN "
                 "(SELECT newest.id FROM maintenance_bootstrap_codes newest WHERE newest.rowid="
                 "(SELECT latest.rowid FROM maintenance_bootstrap_codes latest WHERE latest.device=newest.device "
                 "ORDER BY latest.created DESC,latest.rowid DESC LIMIT 1))", (now - 7 * 86400,))
    row = _active(conn, device)
    credential = conn.execute("SELECT installation,disabled,token_hash FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
    ready = bool(credential and not credential["disabled"] and credential["installation"] == row["installation"])
    kind, operations = ("recovery", ["module.update"]) if ready else ("initial_patch", ["registration.refresh", "module.update"])
    if ready and plan.get("package", {}).get("kind") == "initial_patch" and _partial_initial_recovery(conn, row, job, plan, credential):
        kind, operations = "initial_patch", ["registration.refresh", "module.update"]
    if (job["state"] != "awaiting_receipt" or job["attempt"] != 0 or job["expires"] <= now or plan.get("mode") != "offline_recovery"
            or plan["identity"] != maintenance.identity(row) or plan["binding"] != binding
            or plan["package"]["kind"] != kind or plan["operations"] != operations):
        raise support.Rejected(409, "Предусловия исходного задания установщика изменились.")
    raw, displayed = _code()
    issue_id = "bootstrap-" + uuid.uuid4().hex
    conn.execute("INSERT INTO maintenance_bootstrap_codes "
                 "(id,device,request_id,package_request_id,job_id,plan_sha,code_hash,identity,binding,created,expires,package_expires) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (issue_id, device, request_id, plan["request_id"], job["id"], job["plan_sha"],
                 _hash("code", raw), maintenance.identity(row), binding, now, min(now + 900, job["expires"]), job["expires"]))
    issue = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE id=?", (issue_id,)).fetchone()
    return {"protocol": 1, "issue": _metadata(conn, issue, now=now), "code": displayed}


def issue(device, request_id, binding):
    with support._connection(write=True) as conn:
        _schema(conn)
        _active(conn, device)
        old = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if old:
            return {"protocol": 1, "issue": _metadata(conn, old)}
        saved = conn.execute("SELECT job_id FROM maintenance_downloads WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (saved[0],)).fetchone() if saved else None
        if not job:
            raise support.Rejected(409, "Исходный пакет установщика не подтверждён.")
        return _insert(conn, device, request_id, job, json.loads(job["plan_json"]), binding, time.time())


def issue_after_operator_cancel(device, request_id, binding, *, job_id, plan_sha, row_sha256, operator_action):
    """Explicit operator repair of an exact issuance failure; never automatic.

    No-code history is an admission bound, not a claim that a direct ZIP was
    never run. Original client journals still forbid replay of native writes.
    """
    if not isinstance(operator_action, str) or not re.fullmatch(r"[a-f0-9]{32}", operator_action):
        raise support.Rejected(422, "Требуется явное новое поручение оператора на выдачу кода.")
    with support._connection(write=True) as conn:
        _schema(conn)
        row = _active(conn, device)
        job = maintenance._job(conn, device)
        now = time.time()
        if (not job or job["id"] != job_id or job["request_id"] != request_id or job["plan_sha"] != plan_sha
                or maintenance.digest(maintenance.canonical(dict(job))) != row_sha256
                or job["state"] != "cancel_requested" or job["attempt"] != 0 or job["lease_hash"] is not None or job["lease_until"] is not None
                or job["receipts_json"] != "[]" or job["finalization_json"] != "{}" or job["expires"] <= now
                or conn.execute("SELECT 1 FROM maintenance_bootstrap_codes WHERE job_id=?", (job_id,)).fetchone()
                or conn.execute("SELECT 1 FROM maintenance_inventory WHERE device=?", (device,)).fetchone()
                or conn.execute("SELECT 1 FROM maintenance_jobs WHERE device=? AND id<>? AND state NOT IN ('verified','failed','cancelled','expired')", (device, job_id)).fetchone()):
            raise support.Rejected(409, "Отменённая выдача изменилась или могла получить допуск исполнения.")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_job_progress'").fetchone() and conn.execute(
                "SELECT 1 FROM maintenance_job_progress WHERE job_id=?", (job_id,)).fetchone():
            raise support.Rejected(409, "Для задания уже получен ход исполнения.")
        plan = json.loads(job["plan_json"])
        credential = conn.execute("SELECT * FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
        if (plan.get("mode") != "offline_recovery" or plan.get("package", {}).get("kind") != "initial_patch"
                or plan.get("operations") != ["registration.refresh", "module.update"] or not _partial_initial_recovery(conn, row, job, plan, credential)):
            raise support.Rejected(409, "Выдача не связана с подтверждённым восстановлением прежней начальной попытки.")
        download = conn.execute("SELECT * FROM maintenance_downloads WHERE device=? AND request_id=? AND job_id=?", (device, request_id, job_id)).fetchone()
        if not download or json.loads(download["descriptor_json"]) != plan["package"]:
            raise support.Rejected(409, "Неизменяемый пакет выдачи не подтверждён.")
        conn.execute("UPDATE maintenance_jobs SET state='awaiting_receipt' WHERE id=?", (job_id,))
        result = _insert(conn, device, request_id, conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job_id,)).fetchone(), plan, binding, now)
        audit = {"origin": "operator_action", "action": "resume_code_issuance_after_failure", "operator_action": operator_action,
                 "job_id": job_id, "request_id": request_id, "before_state": "cancel_requested", "before_row_sha256": row_sha256,
                 "plan_sha": plan_sha, "expires_unchanged": job["expires"], "native_execution_asserted": False}
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)", (device, "bootstrap_issuance_resumed", maintenance.canonical(audit), now))
        return result


def replace(device, issue_id, request_id, binding):
    with support._connection(write=True) as conn:
        _schema(conn)
        _active(conn, device)
        previous = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE id=? AND device=?", (issue_id, device)).fetchone()
        old = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if old:
            if not previous or previous["replaced_by"] != old["id"]:
                raise support.Rejected(409, "Идентификатор уже использован для другого кода.")
            return {"protocol": 1, "issue": _metadata(conn, old)}
        now = time.time()
        maintenance._expire(conn, device, now)
        if not previous or not _metadata(conn, previous, now=now)["can_replace"] or previous["binding"] != binding:
            raise support.Rejected(409, "Заменить можно только текущий непринятый код этого задания.")
        job, plan = _job(conn, previous)
        result = _insert(conn, device, request_id, job, plan, binding, now)
        conn.execute("UPDATE maintenance_bootstrap_codes SET revoked=?,replaced_by=? WHERE id=? AND claimed IS NULL AND revoked IS NULL",
                     (now, result["issue"]["id"], issue_id))
        return result


def revoke(device, issue_id):
    with support._connection(write=True) as conn:
        _schema(conn)
        support._device(conn, device)
        issue = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE id=? AND device=?", (issue_id, device)).fetchone()
        if not issue:
            raise support.Rejected(404, "Код установщика не найден.")
        if issue["revoked"] is not None:
            return {"protocol": 1, "issue": _metadata(conn, issue)}
        if not _metadata(conn, issue)["can_revoke"]:
            raise support.Rejected(409, "Отозвать можно только текущий непринятый код.")
        conn.execute("UPDATE maintenance_bootstrap_codes SET revoked=? WHERE id=?", (time.time(), issue_id))
        return {"protocol": 1, "issue": _metadata(conn, conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE id=?", (issue_id,)).fetchone())}


def _limited(conn, scope, key, now):
    limit, window = (5, 900) if scope == "issue" else (20, 300)
    row = conn.execute("SELECT started,attempts FROM maintenance_bootstrap_limits WHERE scope=? AND key=?", (scope, key)).fetchone()
    return bool(row and row["started"] + window > now and row["attempts"] >= limit)


def _failed(conn, scope, key, now):
    window = 900 if scope == "issue" else 300
    conn.execute("INSERT INTO maintenance_bootstrap_limits VALUES (?,?,?,1,?) ON CONFLICT(scope,key) DO UPDATE SET "
                 "attempts=CASE WHEN started+?>? THEN attempts+1 ELSE 1 END, "
                 "started=CASE WHEN started+?>? THEN started ELSE ? END,updated=excluded.updated",
                 (scope, key, now, now, window, now, window, now, now))


def authorize(body, address, *, action, binding=None, plan_sha=None):
    """Commit failed-attempt buckets before raising; never unwind them with Rejected."""
    failure, result = None, None
    with support._connection(write=True) as conn:
        if not _exists(conn):
            # No issued code can exist yet. Invalid callers must not initialize storage.
            raise support.Rejected(403, _DENIED)
        now = time.time()
        conn.execute("DELETE FROM maintenance_bootstrap_limits WHERE updated<?", (now - 86400,))
        # Fixed IP keys, authenticated existing-device keys and known issue IDs only.
        row = conn.execute("SELECT * FROM devices WHERE id=?", (body["device"],)).fetchone()
        known = bool(row and row["address"] == address and isinstance(row["grant_hash"], str)
                     and secrets.compare_digest(row["grant_hash"], maintenance.digest(body["grant"])))
        issue = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE code_hash=?", (_hash("code", body["code"]),)).fetchone()
        buckets = [("ip", address)] + ([("device", body["device"])] if known else [])
        if issue:
            buckets.append(("issue", issue["id"]))
        if any(_limited(conn, scope, key, now) for scope, key in buckets):
            failure = support.Rejected(429, _RATE)
        else:
            valid = bool(known and issue and issue["device"] == body["device"] and row["registered"] is not None
                         and row["revoked"] is None and row["installation"] == body["installation"]
                         and issue["identity"] == maintenance.identity(row) and issue["revoked"] is None
                         and issue["package_expires"] > now
                         and not conn.execute("SELECT 1 FROM disconnections WHERE device=?", (body["device"],)).fetchone())
            job, plan = (None, None)
            if valid:
                maintenance._expire(conn, body["device"], now)
                try:
                    job, plan = _job(conn, issue)
                except support.Rejected:
                    valid = False
            nonce_hash = _hash("nonce", body["nonce"])
            if valid:
                valid = (plan.get("mode") == "offline_recovery" and plan["binding"] == issue["binding"]
                         and plan["identity"] == issue["identity"] and plan["installation"] == body["installation"]
                         and (binding is None or binding == issue["binding"]) and (plan_sha is None or job["plan_sha"] == plan_sha))
                if issue["claimed"] is not None:
                    valid = valid and secrets.compare_digest(issue["nonce_hash"], nonce_hash)
                elif action != "status":
                    valid = valid and issue["expires"] > now and action != "package"
                if action != "status":
                    valid = valid and job["state"] == "awaiting_receipt" and job["attempt"] == 0 and job["expires"] > now
            if not valid:
                for scope, key in buckets:
                    _failed(conn, scope, key, now)
                failure = support.Rejected(403, _DENIED)
            else:
                if action == "claim" and issue["claimed"] is None:
                    conn.execute("UPDATE maintenance_bootstrap_codes SET claimed=?,nonce_hash=? WHERE id=? AND claimed IS NULL AND revoked IS NULL",
                                 (now, nonce_hash, issue["id"]))
                    issue = conn.execute("SELECT * FROM maintenance_bootstrap_codes WHERE id=?", (issue["id"],)).fetchone()
                result = {"issue": dict(issue), "job": dict(job), "plan": plan, "metadata": _metadata(conn, issue, now=now)}
    if failure:
        raise failure
    return result
