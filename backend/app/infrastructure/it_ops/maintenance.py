"""Bounded device installer jobs; never an agent executor or a second database."""
from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
import uuid

from app.infrastructure.it_ops import support, network_metric
from app.infrastructure.it_ops.maintenance_schema import LEGACY_OPERATIONS, OPERATIONS, PROGRESS_SCHEMA, RECEIPT_CODES
from app.infrastructure.it_ops.computer_inventory import ComputerInventory, POLL_MAX_BYTES

ACTIVE = ("planned", "queued", "running", "cancel_requested", "unconfirmed", "awaiting_receipt", "finalizing")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _live(conn, device):
    row = support._device(conn, device)
    if conn.execute("SELECT 1 FROM disconnections WHERE device=?", (device,)).fetchone():
        raise support.Rejected(410, "Подключение Helpnet отзывается или полностью удалено.")
    return row


def identity(row):
    return digest(canonical({key: row[key] for key in ("id", "address", "installation", "grant_hash", "revoked")}))


def _authenticate(conn, device, installation, credential, address):
    row = _live(conn, device)
    saved = conn.execute("SELECT * FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
    if (not saved or saved["disabled"] or row["address"] != address or saved["installation"] != installation
            or row["installation"] != installation or not secrets.compare_digest(saved["token_hash"], digest(credential))):
        raise support.Rejected(403, "Доступ модуля обслуживания отклонён.")
    return row


def _expire(conn, device, now):
    conn.execute("UPDATE maintenance_jobs SET state='expired',error='expired' WHERE device=? "
                 "AND state IN ('planned','queued') AND expires<=?", (device, now))
    conn.execute("UPDATE maintenance_jobs SET state='unconfirmed',error='lease_expired' WHERE device=? "
                 "AND state IN ('running','cancel_requested') AND json_extract(plan_json,'$.mode')='pull' "
                 "AND (lease_until<=? OR expires<=?)", (device, now, now))
    conn.execute("UPDATE maintenance_jobs SET state='unconfirmed',error='receipt_unconfirmed' WHERE device=? "
                 "AND state IN ('awaiting_receipt','cancel_requested') AND json_extract(plan_json,'$.mode')='offline_recovery' "
                 "AND ((attempt=0 AND expires<=?) OR (attempt>0 AND lease_until<=?))", (device, now, now))


def _job(conn, device):
    return conn.execute("SELECT * FROM maintenance_jobs WHERE device=? ORDER BY created DESC,rowid DESC LIMIT 1", (device,)).fetchone()


def _progress_payload(value, job):
    plan = json.loads(job["plan_json"])
    operations = plan["operations"]
    if (not isinstance(value, dict) or set(value) != {"version", "job_id", "plan_sha", "phase", "ordinal", "operation", "receipts"}
            or type(value["version"]) is not int or value["version"] != 1
            or value["job_id"] != job["id"] or value["plan_sha"] != job["plan_sha"]
            or type(value["ordinal"]) is not int or not 0 <= value["ordinal"] <= len(operations)
            or not isinstance(value["receipts"], list)):
        raise ValueError("progress_binding")
    ordinal = value["ordinal"]
    if value["phase"] == "package":
        valid = ordinal == 0 and value["operation"] is None and value["receipts"] == []
    elif value["phase"] == "operation":
        valid = (ordinal > 0 and value["operation"] == operations[ordinal - 1]
                 and len(value["receipts"]) == ordinal - 1)
    else:
        valid = False
    if not valid:
        raise ValueError("progress_position")
    for index, receipt in enumerate(value["receipts"]):
        if (not isinstance(receipt, dict) or set(receipt) != {"operation", "status", "code", "evidence"}
                or receipt["operation"] != operations[index]
                or receipt["status"] not in {"verified", "failed", "skipped"}
                or receipt["code"] not in RECEIPT_CODES or not isinstance(receipt["evidence"], dict)):
            raise ValueError("progress_receipt")
    return value


def public_progress(row, job, *, now=None):
    """Validate a saved telemetry snapshot; never infer execution or completion."""
    if row is None:
        return None
    now = time.time() if now is None else now
    try:
        if not isinstance(row["payload_json"], str) or len(row["payload_json"]) > 65536:
            return None
        value = _progress_payload(json.loads(row["payload_json"]), job)
        stamps = [row[key] for key in ("first_received_at", "phase_received_at", "last_received_at")]
        if (any(type(stamp) not in (int, float) or not math.isfinite(stamp) or not job["created"] <= stamp <= now + 60 for stamp in stamps)
                or not stamps[0] <= stamps[1] <= stamps[2] or row["job_id"] != job["id"]):
            return None
        receipts = []
        for receipt in value["receipts"]:
            # Progress never exposes logs, arbitrary strings, identity material or credentials.
            evidence = receipt["evidence"]
            safe = {key: evidence[key] for key in ("identity_preserved", "configuration_preserved", "service_running", "task_ready")
                    if type(evidence.get(key)) is bool}
            if type(evidence.get("native_exit_code")) is int and -2147483648 <= evidence["native_exit_code"] <= 2147483647:
                safe["native_exit_code"] = evidence["native_exit_code"]
            receipts.append({key: receipt[key] for key in ("operation", "status", "code")} | {"evidence": safe})
        return {key: value[key] for key in ("version", "phase", "ordinal", "operation")} | {
            "total": len(json.loads(job["plan_json"])["operations"]), "receipts": receipts,
            **{key: row[key] for key in ("first_received_at", "phase_received_at", "last_received_at")}}
    except (KeyError, IndexError, ValueError, TypeError, RecursionError):
        return None


def _saved_progress(conn, job):
    if job is None or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_job_progress'").fetchone():
        return None
    row = conn.execute("SELECT * FROM maintenance_job_progress WHERE job_id=?", (job["id"],)).fetchone()
    return public_progress(row, job)


def _record_progress(conn, job, value, now):
    try:
        _progress_payload(value, job)
        encoded = canonical(value)
        if len(encoded) > 65536:
            raise ValueError("progress_size")
    except (ValueError, TypeError, RecursionError) as exc:
        raise support.Rejected(422, "Сведения о ходе задания не соответствуют плану.") from exc
    conn.execute(PROGRESS_SCHEMA)
    previous = conn.execute("SELECT * FROM maintenance_job_progress WHERE job_id=?", (job["id"],)).fetchone()
    if previous:
        try:
            saved = _progress_payload(json.loads(previous["payload_json"]), job)
        except (ValueError, TypeError, KeyError, RecursionError) as exc:
            raise support.Rejected(409, "Сохранённый ход задания не подтверждён.") from exc
        if (value["ordinal"] < saved["ordinal"] or value["receipts"][:len(saved["receipts"])] != saved["receipts"]
                or value["ordinal"] == saved["ordinal"] and encoded != previous["payload_json"]):
            raise support.Rejected(409, "Ход задания противоречит уже принятому сообщению.")
        conn.execute("UPDATE maintenance_job_progress SET payload_json=?,phase_received_at=?,last_received_at=? WHERE job_id=?",
                     (encoded, previous["phase_received_at"] if encoded == previous["payload_json"] else now, now, job["id"]))
    else:
        conn.execute("INSERT INTO maintenance_job_progress VALUES (?,?,?,?,?)", (job["id"], encoded, now, now, now))


def public_job(row, progress=None):
    if row is None:
        return None
    plan = json.loads(row["plan_json"])
    return {"id": row["id"], "device": row["device"], "request_id": row["request_id"], "state": row["state"],
            "download_kind": plan["package"]["kind"] if plan.get("mode") == "offline_recovery" else None,
            "plan_sha": row["plan_sha"], "operations": plan["operations"], "created": row["created"], "expires": row["expires"],
            "lease_until": row["lease_until"], "attempt": row["attempt"], "receipts": json.loads(row["receipts_json"]), "error": row["error"],
            **({"network_metric": plan["network_metric"], "network_metric_snapshot": plan["network_metric_snapshot"]} if "network_metric" in plan else {}),
            **({"progress": progress} if progress is not None else {})}


def state(device):
    with support._connection(write=True) as conn:
        row = support._device(conn, device)
        _expire(conn, device, time.time())
        credential = conn.execute("SELECT disabled,installation FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
        inventory = conn.execute("SELECT * FROM maintenance_inventory WHERE device=?", (device,)).fetchone()
        components = json.loads(inventory["payload"]) if inventory else {"components": [], "capabilities": []}
        credential_ready = bool(credential and not credential["disabled"] and credential["installation"] == row["installation"])
        blocked = row["revoked"] is not None or conn.execute("SELECT 1 FROM disconnections WHERE device=?", (device,)).fetchone()
        status = ("blocked" if blocked else "needs_initial_patch" if not credential_ready else
                  "ready" if inventory and inventory["last_seen"] > time.time() - 300 else "offline")
        job = _job(conn, device)
        return {"state": status, "credential_ready": credential_ready, "last_seen": inventory["last_seen"] if inventory else None,
                "inventory_revision": inventory["revision"] if inventory else 0, **components, "job": public_job(job, _saved_progress(conn, job))}


def _inventory_payload(value, saved, now):
    """Computer telemetry does not authorize repairs or change their control revision."""
    control = {key: item for key, item in value.items() if key not in {"computer", "network_metric"}}
    previous = json.loads(saved["payload"]) if saved else {}
    old_control = {key: item for key, item in previous.items() if key not in {"computer", "computer_received_at", "network_metric"}}
    current = dict(control)
    if value.get("network_metric") is not None:
        try:
            current["network_metric"] = network_metric.NetworkMetricInventory.model_validate(value["network_metric"]).model_dump()
        except (ValueError, TypeError) as exc:
            raise support.Rejected(422, "Некорректный снимок сетевых интерфейсов.") from exc
    if value.get("computer") is not None:
        try:
            computer = ComputerInventory.model_validate(value["computer"]).model_dump()
        except (ValueError, TypeError, RecursionError) as exc:
            raise support.Rejected(422, "Некорректная инвентаризация компьютера.") from exc
        current.update(computer=computer, computer_received_at=now)
    elif "computer" in previous:
        # An old module can still maintain the PC. Its poll is not a new hardware observation.
        current.update(computer=previous["computer"], computer_received_at=previous.get("computer_received_at"))
    encoded = canonical(current)
    if len(encoded.encode("utf-8")) > POLL_MAX_BYTES:
        raise support.Rejected(422, "Превышен размер сведений обслуживания.")
    return encoded, int(not saved or canonical(old_control) != canonical(control))


def bootstrap(device, installation, grant, credential, address, recovery_ticket=None, request_id=None):
    if secrets.compare_digest(grant, credential):
        raise support.Rejected(422, "Модулю нужен отдельный ключ обслуживания.")
    with support._connection(write=True) as conn:
        row = _live(conn, device)
        now = time.time()
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone() if request_id else None
        value = json.loads(job["plan_json"]) if job else {}
        ticket = conn.execute("SELECT * FROM maintenance_recovery_tickets WHERE device=? AND installation=? "
                              "AND token_hash=? AND used IS NULL AND expires>?", (device, installation, digest(recovery_ticket or ""), now)).fetchone()
        recovery_only = bool(row["revoked"] is not None and job and job["state"] == "awaiting_receipt" and job["expires"] > now
                             and value.get("mode") == "offline_recovery" and value["operations"] == ["registration.refresh"]
                             and value.get("installation") == installation and value.get("old_grant_sha256") == row["grant_hash"]
                             and conn.execute("SELECT 1 FROM pending_enrollments WHERE device=? AND grant_hash=? AND expires>?",
                                              (device, value.get("reenrollment_grant_hash"), now)).fetchone())
        saved = conn.execute("SELECT * FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
        hashed = digest(credential)
        same_credential = bool(saved and not saved["disabled"] and saved["installation"] == installation and secrets.compare_digest(saved["token_hash"], hashed))
        exact_ticket = bool(ticket and secrets.compare_digest(value.get("recovery_ticket_hash") or "", digest(recovery_ticket or "")))
        current_grant = secrets.compare_digest(row["grant_hash"], digest(grant))
        pending_grant = bool(recovery_only and (exact_ticket or same_credential)
                             and secrets.compare_digest(value.get("reenrollment_grant_hash") or "", digest(grant)))
        if address != row["address"] or not (current_grant or pending_grant):
            raise support.Rejected(403, "Допуск этой установки к модулю не подтверждён.")
        if (row["revoked"] is not None and not recovery_only or row["registered"] is None or row["installation"] != installation):
            raise support.Rejected(403, "Для модуля нужна действующая регистрация этой установки.")
        if job and job["state"] == "failed":
            raise support.Rejected(409, "Неуспешное задание закрыто; требуется отдельный новый пакет.")
        if same_credential:
            return {"protocol": 1, "registered": True, "device": device, "registration_active": row["revoked"] is None,
                    **({"recovery_only": True} if recovery_only else {})}
        if recovery_only and not ticket:
            raise support.Rejected(403, "Требуется одноразовый билет этого восстановления.")
        if recovery_only and not secrets.compare_digest(value.get("recovery_ticket_hash") or "", digest(recovery_ticket or "")):
            raise support.Rejected(403, "Билет не принадлежит этому восстановлению.")
        busy = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND state IN "
                            "('planned','queued','running','cancel_requested','unconfirmed','awaiting_receipt','finalizing')", (device,)).fetchone()
        exact_offline = bool(job and busy and job["id"] == busy["id"] and job["state"] == "awaiting_receipt"
                             and job["expires"] > now and value.get("mode") == "offline_recovery"
                             and _offline_installation(conn, row, job, value))
        if busy and not (exact_offline and (not saved or exact_ticket)):
            raise support.Rejected(409, "Нельзя менять ключ модуля во время незавершённого обслуживания.")
        if saved:
            if not ticket:
                raise support.Rejected(409, "Для замены ключа модуля требуется отдельный пакет восстановления.")
        if ticket:
            conn.execute("UPDATE maintenance_recovery_tickets SET used=? WHERE id=?", (now, ticket["id"]))
        conn.execute("INSERT INTO maintenance_credentials VALUES (?,?,?,?,0) ON CONFLICT(device) DO UPDATE SET "
                     "installation=excluded.installation,token_hash=excluded.token_hash,created=excluded.created,disabled=0",
                     (device, installation, hashed, now))
        return {"protocol": 1, "registered": True, "device": device, "registration_active": row["revoked"] is None,
                **({"recovery_only": True} if recovery_only else {})}


def _initial_failure_job(conn, device, installation, grant, address, request_id):
    row = _live(conn, device)
    if (row["revoked"] is not None or row["registered"] is None or row["installation"] != installation
            or row["address"] != address or not secrets.compare_digest(row["grant_hash"], digest(grant))):
        raise support.Rejected(403, "Действующая регистрация этой установки не подтверждена.")
    return _bound_initial_failure_job(conn, row, installation, request_id)


def _bound_initial_failure_job(conn, row, installation, request_id, credential_sha256=None):
    """Shared incident bounds after the caller's distinct client/operator admission."""
    device = row["id"]
    job = _job(conn, device)
    if not job or job["request_id"] != request_id:
        raise support.Rejected(409, "Можно сообщить ошибку только последнего начального задания.")
    value = json.loads(job["plan_json"])
    credential = conn.execute("SELECT * FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
    retained_credential = bool(credential_sha256 and credential and not credential["disabled"]
                               and credential["installation"] == installation
                               and secrets.compare_digest(credential["token_hash"], credential_sha256))
    if (job["state"] not in {"awaiting_receipt", "cancel_requested", "unconfirmed", "failed"}
            or value.get("mode") != "offline_recovery" or value.get("request_id") != request_id
            or value.get("operations") != ["registration.refresh", "module.update"]
            or value.get("package", {}).get("kind") != "initial_patch" or value["package"].get("request_id") != request_id
            or value.get("reenrollment_grant_hash")
            or value.get("identity") != identity(row) or not _offline_installation(conn, row, job, value)
            or job["attempt"] != 0 or job["lease_hash"] is not None or job["lease_until"] is not None
            or job["receipts_json"] != "[]"
            or (not retained_credential if credential_sha256 else credential is not None)
            or conn.execute("SELECT 1 FROM maintenance_inventory WHERE device=?", (device,)).fetchone()):
        raise support.Rejected(409, "Задание не является непривязанной начальной попыткой без исполнения модулем.")
    return job, value


def _operator_initial_failure_job(conn, device, proof):
    row = _live(conn, device)
    if (row["revoked"] is not None or row["registered"] is None or row["installation"] != proof["installation"]
            or not row["hostname"] or row["hostname"].casefold() != proof["hostname"].casefold()):
        raise support.Rejected(409, "Регистрация или имя ПК изменились после отчёта владельца.")
    job, value = _bound_initial_failure_job(conn, row, proof["installation"], proof["request_id"],
                                           proof.get("credential_sha256") if proof.get("protocol") in {3, 4} else None)
    if (job["id"] != proof["job_id"] or job["plan_sha"] != proof["plan_sha"]
            or value["package"]["sha256"] != proof["package_sha256"]
            or value["package"]["source_manifest_sha256"] != proof["source_manifest_sha256"]
            or proof["observed_at"] > time.time() + 60):
        raise support.Rejected(409, "Отчёт владельца не соответствует исходному заданию или времени наблюдения.")
    return job, value


def _initial_failure_recorded(job, proof):
    # v4's existing generic lifecycle JSON is unused by initial_patch. A
    # dedicated envelope preserves rollback compatibility without schema DDL
    # or inventing component receipts / a successful installer journal.
    previous = json.loads(job["finalization_json"])
    if previous == {}:
        if job["state"] == "failed":
            raise support.Rejected(409, "Задание уже закрыто другим результатом.")
        return False
    incident = previous.get("initial_failure") if isinstance(previous, dict) and set(previous) == {"initial_failure"} else None
    encoded = canonical(proof)
    if (job["state"] == "failed" and job["error"] == "initial_bootstrap_failed" and isinstance(incident, dict)
            and set(incident) == {"version", "proof", "proof_sha256", "recorded_at"}
            and type(incident.get("version")) is int and incident["version"] == 1 and incident.get("proof_sha256") == digest(encoded)
            and canonical(incident.get("proof")) == encoded):
        return True
    raise support.Rejected(409, "Исходная отрицательная квитанция неизменяема.")


def initial_failure_context(device, installation, grant, address, proof):
    with support._connection() as conn:
        job, _ = _initial_failure_job(conn, device, installation, grant, address, proof["request_id"])
        _initial_failure_recorded(job, proof)
        return dict(job)


def initial_failure_resolution_context(device, proof):
    with support._connection() as conn:
        job, _ = _operator_initial_failure_job(conn, device, proof)
        _initial_failure_recorded(job, proof)
        return dict(job)


def partial_initial_failure_context(device, proof):
    with support._connection() as conn:
        row = _live(conn, device)
        job, _ = _bound_initial_failure_job(conn, row, proof["installation"], proof["request_id"], proof["credential_sha256"])
        if proof.get("plan_sha") is not None and proof["plan_sha"] != job["plan_sha"]:
            raise support.Rejected(409, "План исходного задания изменился.")
        admitted = {**proof, "plan_sha": job["plan_sha"]}
        _operator_initial_failure_job(conn, device, admitted)
        _initial_failure_recorded(job, admitted)
        return dict(job)


def _partial_initial_root(conn, row, job, *, root_only=False):
    """Resolve an accepted retry failure to its immutable original protocol-3 incident."""
    if not job or job["state"] != "failed" or job["error"] != "initial_bootstrap_failed":
        return None
    incident = json.loads(job["finalization_json"])
    proof = incident.get("initial_failure", {}).get("proof", {}) if isinstance(incident, dict) else {}
    protocol = proof.get("protocol")
    if (protocol not in ({3} if root_only else {3, 4}) or proof.get("origin") != "operator_attestation"
            or proof.get("reason") != ("metadata_update_failed" if protocol == 3 else "metadata_recovery_preflight_failed")):
        return None
    _initial_failure_recorded(job, proof)
    plan = json.loads(job["plan_json"])
    credential = conn.execute("SELECT * FROM maintenance_credentials WHERE device=?", (row["id"],)).fetchone()
    if (plan.get("identity") != identity(row) or digest(canonical(plan)) != job["plan_sha"]
            or plan.get("mode") != "offline_recovery" or plan.get("operations") != ["registration.refresh", "module.update"]
            or plan.get("package", {}).get("kind") != "initial_patch" or proof.get("plan_sha") != job["plan_sha"]
            or proof.get("job_id") != job["id"] or proof.get("request_id") != job["request_id"]
            or row["installation"] != proof.get("installation") or job["attempt"] != 0 or job["lease_hash"] is not None
            or job["lease_until"] is not None or job["receipts_json"] != "[]"
            or not credential or credential["disabled"] or credential["installation"] != proof["installation"]
            or not secrets.compare_digest(credential["token_hash"], proof["credential_sha256"])
            or conn.execute("SELECT 1 FROM maintenance_inventory WHERE device=?", (row["id"],)).fetchone()):
        raise support.Rejected(409, "Условия подтверждённого восстановления начальной попытки изменились.")
    if protocol == 3:
        return proof
    original = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=? AND id<>? AND created<=?",
                            (row["id"], proof.get("previous_initial_request_id"), job["id"], job["created"])).fetchone()
    root = _partial_initial_root(conn, row, original, root_only=True)
    if not root:
        raise support.Rejected(409, "Исходный принятый отчёт восстановления не найден.")
    _match_partial_initial_root(proof, root)
    return root


def _match_partial_initial_root(proof, root):
    if (proof.get("previous_initial_request_id") != root["request_id"]
            or any(proof.get(key) != root[key] for key in ("metadata_package_id", "worker_sha256", "platform_sha256", "credential_sha256"))
            or any(proof.get("reports", {}).get(key) != root["reports"][key]
                   for key in ("metadata_receipt_sha256", "migration_journal_sha256"))):
        raise support.Rejected(409, "Сохранённые метаданные и ключ не соответствуют исходному принятому отчёту.")


def _previous_partial_initial_root(conn, row, job, proof):
    previous = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND id<>? AND created<=? "
                            "ORDER BY created DESC,rowid DESC LIMIT 1", (row["id"], job["id"], job["created"])).fetchone()
    root = _partial_initial_root(conn, row, previous)
    if not root:
        raise support.Rejected(409, "Повторная попытка не следует за принятым частичным отказом.")
    _match_partial_initial_root(proof, root)
    return root


def partial_initial_preflight_failure_context(device, proof):
    with support._connection() as conn:
        row = _live(conn, device)
        job, _ = _bound_initial_failure_job(conn, row, proof["installation"], proof["request_id"], proof["credential_sha256"])
        if proof.get("plan_sha") is not None and proof["plan_sha"] != job["plan_sha"]:
            raise support.Rejected(409, "План повторной начальной попытки изменился.")
        admitted = {**proof, "plan_sha": job["plan_sha"]}
        _operator_initial_failure_job(conn, device, admitted)
        root = _previous_partial_initial_root(conn, row, job, admitted)
        _initial_failure_recorded(job, admitted)
        return {"job": dict(job), "root": root}


def partial_initial_recovery(device):
    """Only a recorded negative operator report can supply recovery pins."""
    with support._connection() as conn:
        job = _job(conn, device)
        row = _live(conn, device)
        proof = _partial_initial_root(conn, row, job)
        if not proof:
            return None
        return {"package_id": proof["metadata_package_id"], "receipt_sha256": proof["reports"]["metadata_receipt_sha256"],
                "worker_sha256": proof["worker_sha256"], "platform_sha256": proof["platform_sha256"],
                "request_id": proof["request_id"], "credential_sha256": proof["credential_sha256"]}


def initial_failure(device, installation, grant, address, proof, factory_binding, source_sha, plan_sha):
    with support._connection(write=True) as conn:
        job, value = _initial_failure_job(conn, device, installation, grant, address, proof["request_id"])
        return _record_initial_failure(conn, job, value, proof, factory_binding, source_sha, plan_sha)


def resolve_initial_failure(device, proof, factory_binding, source_sha, plan_sha):
    with support._connection(write=True) as conn:
        job, value = _operator_initial_failure_job(conn, device, proof)
        return _record_initial_failure(conn, job, value, proof, factory_binding, source_sha, plan_sha)


def resolve_partial_initial_preflight_failure(device, proof, factory_binding, source_sha, plan_sha):
    with support._connection(write=True) as conn:
        row = _live(conn, device)
        job, value = _operator_initial_failure_job(conn, device, proof)
        _previous_partial_initial_root(conn, row, job, proof)
        return _record_initial_failure(conn, job, value, proof, factory_binding, source_sha, plan_sha)


def _record_initial_failure(conn, job, value, proof, factory_binding, source_sha, plan_sha):
    if _initial_failure_recorded(job, proof):
        return public_job(job)
    now = time.time()
    if (job["plan_sha"] != plan_sha or value.get("binding") != factory_binding
            or value["package"].get("source_manifest_sha256") != source_sha
            or value.get("manifest_sha256") != proof["manifest_sha256"]
            or value["package"].get("request_sha256") != proof["request_sha256"]
            or proof["native_started_at"] < job["created"] - 60 or proof["native_started_at"] >= job["expires"]
            or proof["native_finished_at"] > now + 60):
        raise support.Rejected(409, "Исходные условия или время неуспешной начальной попытки изменились.")
    encoded = canonical(proof)
    proof_sha = digest(encoded)
    incident = {"initial_failure": {"version": 1, "proof": proof, "proof_sha256": proof_sha, "recorded_at": now}}
    conn.execute("UPDATE maintenance_jobs SET state='failed',finalization_json=?,error='initial_bootstrap_failed' WHERE id=?",
                 (canonical(incident), job["id"]))
    return public_job(conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job["id"],)).fetchone())


def recovery_ticket(device):
    with support._connection(write=True) as conn:
        row = _live(conn, device)
        if not row["installation"]:
            raise support.Rejected(409, "Установка не подтверждена. Требуется проверка персонального пакета.")
        if conn.execute("SELECT 1 FROM maintenance_jobs WHERE device=? AND state IN ('planned','queued','running','cancel_requested','unconfirmed','awaiting_receipt','finalizing')", (device,)).fetchone():
            raise support.Rejected(409, "Сначала завершите прежнее обслуживание ПК.")
        value, now = secrets.token_urlsafe(32), time.time()
        conn.execute("INSERT INTO maintenance_recovery_tickets VALUES (?,?,?,?,?,?,NULL)",
                     (uuid.uuid4().hex, device, row["installation"], digest(value), now, now + 3600))
        return value, row["installation"]


def context(device):
    with support._connection() as conn:
        row = _live(conn, device)
        inventory = conn.execute("SELECT * FROM maintenance_inventory WHERE device=?", (device,)).fetchone()
        credential = conn.execute("SELECT disabled,installation FROM maintenance_credentials WHERE device=?", (device,)).fetchone()
        pinned = conn.execute("SELECT public_key FROM host_keys WHERE device=?", (device,)).fetchone()
        return {"identity": identity(row), "installation": row["installation"], "revoked": row["revoked"],
                "grant_sha256": row["grant_hash"],
                "ssh_host_key": pinned["public_key"] if pinned else None,
                "registered": row["registered"], "hostname": row["hostname"], "label": row["label"], "address": row["address"],
                "credential_ready": bool(credential and not credential["disabled"] and credential["installation"] == row["installation"]),
                "inventory_revision": inventory["revision"] if inventory else 0,
                "inventory": json.loads(inventory["payload"]) if inventory else None,
                "last_seen": inventory["last_seen"] if inventory else None}


def existing(device, request_id, operations, metric=None):
    with support._connection(write=True) as conn:
        _expire(conn, device, time.time())
        row = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if row and (json.loads(row["plan_json"])["operations"] != operations or json.loads(row["plan_json"]).get("network_metric") != metric):
            raise support.Rejected(409, "Идентификатор уже использован для другого плана.")
        return dict(row) if row else None


def ensure_available(device):
    with support._connection(write=True) as conn:
        _live(conn, device)
        _expire(conn, device, time.time())
        if conn.execute("SELECT 1 FROM maintenance_jobs WHERE device=? AND state IN ('planned','queued','running','cancel_requested','unconfirmed','awaiting_receipt','finalizing')", (device,)).fetchone():
            raise support.Rejected(409, "У ПК уже есть незавершённое обслуживание. Нужен результат прежней попытки.")


def plan(device, request_id, operations, package, binding, expected, *, reenrollment_grant_hash=None):
    if not operations or len(set(operations)) != len(operations) or any(op not in OPERATIONS for op in operations):
        raise support.Rejected(422, "Некорректные компоненты обслуживания.")
    metric = network_metric.intention(operations, expected.get("network_metric"))
    with support._connection(write=True) as conn:
        row = _live(conn, device)
        now = time.time()
        _expire(conn, device, now)
        old = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if old:
            if json.loads(old["plan_json"])["operations"] != operations or json.loads(old["plan_json"]).get("network_metric") != metric:
                raise support.Rejected(409, "Идентификатор уже использован для другого плана.")
            return dict(old)
        if conn.execute("SELECT 1 FROM maintenance_jobs WHERE device=? AND state IN ('planned','queued','running','cancel_requested','unconfirmed','awaiting_receipt','finalizing')", (device,)).fetchone():
            raise support.Rejected(409, "У ПК уже есть незавершённый план обслуживания.")
        if identity(row) != expected["identity"]:
            raise support.Rejected(409, "Регистрационная личность изменилась. Подготовьте новый план.")
        inventory = conn.execute("SELECT * FROM maintenance_inventory WHERE device=?", (device,)).fetchone()
        if not row["revoked"] and (not inventory or inventory["revision"] != expected["inventory_revision"]):
            raise support.Rejected(409, "Сведения о компонентах изменились. Подготовьте новый план.")
        if row["revoked"] is not None and (operations != ["registration.refresh"] or not reenrollment_grant_hash):
            raise support.Rejected(410, "Для отозванной регистрации нужен отдельный свежий допуск.")
        if metric:
            snapshot = network_metric.bind_snapshot(json.loads(inventory["payload"]), metric, operations[0], package["source_manifest_sha256"])
            if snapshot != expected["network_metric_snapshot"]:
                raise support.Rejected(409, "Сетевой снимок изменился во время подготовки плана.")
        expires = min(now + 3600, expected.get("package_expires", now + 3600))
        value = {"protocol": 1, "device": device, "installation": row["installation"], "operations": operations,
                 "request_id": request_id.replace("-", ""), "mode": "pull", "old_grant_sha256": row["grant_hash"],
                 "identity": expected["identity"], "inventory_revision": expected["inventory_revision"],
                 "components": (expected["inventory"] or {}).get("components", []), "binding": binding,
                 "package": package, "manifest_sha256": expected["manifest_sha256"],
                 "reenrollment_grant_hash": reenrollment_grant_hash, "created": now, "expires": expires}
        if metric:
            value.update(network_metric=metric, network_metric_snapshot=snapshot)
        encoded = canonical(value)
        identifier = "maintenance-" + uuid.uuid4().hex
        conn.execute("INSERT INTO maintenance_jobs(id,device,request_id,plan_json,plan_sha,state,created,expires) VALUES (?,?,?,?,?,'planned',?,?)",
                     (identifier, device, request_id, encoded, digest(encoded), now, expires))
        return dict(conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (identifier,)).fetchone())


def apply(device, request_id, plan_sha, binding):
    with support._connection(write=True) as conn:
        row = _live(conn, device)
        now = time.time()
        _expire(conn, device, now)
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if not job or not secrets.compare_digest(job["plan_sha"], plan_sha):
            raise support.Rejected(409, "Контрольная сумма плана не совпала.")
        if job["state"] != "planned":
            return public_job(job)
        value = json.loads(job["plan_json"])
        if value["binding"] != binding or value["identity"] != identity(row):
            raise support.Rejected(409, "Предусловия плана изменились.")
        inventory = conn.execute("SELECT * FROM maintenance_inventory WHERE device=?", (device,)).fetchone()
        if row["revoked"] is None and (not inventory or inventory["revision"] != value["inventory_revision"] or inventory["last_seen"] <= now - 300):
            raise support.Rejected(409, "Нужен свежий снимок компонентов перед применением.")
        if value.get("network_metric"):
            snapshot = network_metric.bind_snapshot(json.loads(inventory["payload"]), value["network_metric"], value["operations"][0], value["package"]["source_manifest_sha256"])
            if snapshot != value["network_metric_snapshot"]:
                raise support.Rejected(409, "Состояние выбранного интерфейса изменилось. Подготовьте новый план.")
        if row["revoked"] is not None:
            if value["operations"] != ["registration.refresh"] or not value.get("reenrollment_grant_hash"):
                raise support.Rejected(410, "Отозванная регистрация не разрешает ремонт компонентов.")
            support._reserve_reenrollment(conn, device, row["label"], row["address"], row["revoked"], value["reenrollment_grant_hash"])
            conn.execute("UPDATE pending_enrollments SET expires=MIN(expires,?) WHERE device=?", (job["expires"], device))
        conn.execute("UPDATE maintenance_jobs SET state='queued' WHERE id=?", (job["id"],))
        return public_job(conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job["id"],)).fetchone())


def cancel(device, *, expected_job_id=None):
    with support._connection(write=True) as conn:
        support._device(conn, device)
        job = _job(conn, device)
        if expected_job_id is not None and (not job or job["id"] != expected_job_id):
            raise support.Rejected(409, "Задание ПК изменилось; чужой план не отменён.")
        _expire(conn, device, time.time())
        job = _job(conn, device)
        if job and job["state"] in ACTIVE:
            next_state = job["state"] if job["state"] in {"unconfirmed", "finalizing"} else "cancel_requested" if job["state"] in {"running", "cancel_requested", "awaiting_receipt"} else "cancelled"
            conn.execute("UPDATE maintenance_jobs SET state=? WHERE id=?", (next_state, job["id"]))
        if job and json.loads(job["plan_json"]).get("reenrollment_grant_hash"):
            conn.execute("DELETE FROM pending_enrollments WHERE device=? AND grant_hash=?",
                         (device, json.loads(job["plan_json"])["reenrollment_grant_hash"]))
        return public_job(_job(conn, device))


def close_unconfirmed(device, job_id):
    """The operator's own decision ends an attempt the client never confirmed (owner's decision 10.11.2026).

    An unconfirmed job qualifies: its time or its lease is over, so the server grants it no further
    execution. So does a cancelled job that the PC never took (attempt 0): until its hour ran out it blocked the
    module key and every new package (laptop LOOOT, 11.11.2026). Closed, a job stays failed: its package, its
    code and its pending grant never work again.
    """
    with support._connection(write=True) as conn:
        support._device(conn, device)
        now = time.time()
        _expire(conn, device, now)
        job = _job(conn, device)
        if not job or job["id"] != job_id:
            raise support.Rejected(409, "Задание ПК изменилось; закрывать нечего.")
        if job["state"] == "failed" and job["error"] == "operator_closed":
            return public_job(job)
        never_taken = job["state"] == "cancel_requested" and job["attempt"] == 0
        if job["state"] != "unconfirmed" and not never_taken:
            raise support.Rejected(409, "Закрыть можно только задание без подтверждённого результата или отменённое задание, которое ПК не взял.")
        value = json.loads(job["plan_json"])
        if value.get("reenrollment_grant_hash"):
            conn.execute("DELETE FROM pending_enrollments WHERE device=? AND grant_hash=?",
                         (device, value["reenrollment_grant_hash"]))
        closed = {"operator_close": {"version": 1, "closed_at": now, "previous_error": job["error"], "attempt": job["attempt"]}}
        conn.execute("UPDATE maintenance_jobs SET state='failed',finalization_json=?,error='operator_closed' WHERE id=?",
                     (canonical(closed), job["id"]))
        return public_job(conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job["id"],)).fetchone())


def _offline_installation(conn, row, job, value):
    expected = value.get("installation")
    if expected is not None:
        return expected == row["installation"]
    # A missing/issued installation may bind only through the real first /register receipt.
    # That handler pins its random software installation once and rejects subsequent replacements.
    return bool(row["installation"] and row["registered"] is not None and row["registered"] >= job["created"]
                and row["grant_hash"] == value["old_grant_sha256"] and row["revoked"] is None
                and conn.execute("SELECT 1 FROM host_keys WHERE device=?", (row["id"],)).fetchone())


def _private_job(job, value, installation):
    return {"id": job["id"], "device": job["device"], "installation": installation,
            "request_id": value["request_id"], "mode": value["mode"], "reconcile_only": value["mode"] == "offline_recovery",
            "operations": value["operations"], "plan_sha": job["plan_sha"], "package_sha256": value["package"]["sha256"],
            "manifest_sha256": value["manifest_sha256"], "request_sha256": value["package"]["request_sha256"],
            "expires": job["expires"], "lease_until": job["lease_until"], "attempt": job["attempt"], "state": job["state"],
            **({"network_metric": value["network_metric"]} if "network_metric" in value else {}),
            "preconditions": {"inventory_revision": value["inventory_revision"], "components": value["components"]}}


def _offline_poll(conn, row, job, claim, installation, inventory, factory_binding, proof, now):
    value = json.loads(job["plan_json"])
    if any(operation in network_metric.METRIC_OPERATIONS for operation in value["operations"]):
        raise support.Rejected(409, "Сетевая метрика не допускает локального повторного исполнения.")
    blocked = row["revoked"] is not None
    result = {"protocol": 1, "state": "blocked" if blocked else "active", "allowed_operations": [], "job": None, "inventory_revision": 0}
    exact_binding = value.get("binding") == factory_binding and _offline_installation(conn, row, job, value)
    if proof is not None:
        if (inventory is not None or not exact_binding or proof != (value["request_id"], value["manifest_sha256"], value["package"]["request_sha256"])):
            raise support.Rejected(409, "Квитанция локального пакета не соответствует заданию.")
        if job["state"] not in {"awaiting_receipt", "cancel_requested", "unconfirmed"}:
            return result
        if job["attempt"] == 0:
            # One data-only report lease, including a late report. Never extends the execution TTL.
            conn.execute("UPDATE maintenance_jobs SET attempt=1,lease_hash=?,lease_until=? WHERE id=? AND attempt=0",
                         (digest(claim), now + 900, job["id"]))
            job = conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job["id"],)).fetchone()
        elif not secrets.compare_digest(job["lease_hash"] or "", digest(claim)):
            raise support.Rejected(409, "Квитанция уже принята другой попыткой модуля.")
        elif job["lease_until"] <= now:
            raise support.Rejected(409, "Срок единственной попытки передачи квитанции истёк.")
        result["job"] = _private_job(job, value, installation)
        return result
    recovering = bool(blocked and job["state"] == "awaiting_receipt" and now < job["expires"]
                      and value["operations"] == ["registration.refresh"]
                      and conn.execute("SELECT 1 FROM pending_enrollments WHERE device=? AND grant_hash=? AND expires>?",
                                       (row["id"], value.get("reenrollment_grant_hash"), now)).fetchone())
    if blocked and not recovering:
        return result  # No inventory ingestion or cached execution authorization while revoked.
    if not exact_binding:
        raise support.Rejected(409, "Предусловия локального пакета изменились.")
    if inventory is not None and blocked:
        raise support.Rejected(403, "Восстановление не принимает инвентаризацию до регистрации.")
    result["job"] = _private_job(job, value, installation)
    if recovering:
        result["state"] = "active"
    if job["state"] == "awaiting_receipt" and now < job["expires"]:
        result["allowed_operations"] = value["operations"]
    return result


def poll(device, installation, credential, address, claim, inventory=None, factory_binding=None, reconcile=None, progress=None):
    with support._connection(write=True) as conn:
        row = _authenticate(conn, device, installation, credential, address)
        now = time.time()
        _expire(conn, device, now)
        job = _job(conn, device)
        if progress is not None and (not job or json.loads(job["plan_json"]).get("mode") != "pull"):
            raise support.Rejected(409, "Ход выполнения допускается только для текущего задания модуля.")
        if job and json.loads(job["plan_json"]).get("mode") == "offline_recovery" and job["state"] in ACTIVE:
            return _offline_poll(conn, row, job, claim, installation, inventory, factory_binding, reconcile, now)
        if reconcile is not None:
            raise support.Rejected(409, "Локальное задание с этой квитанцией не найдено.")
        recovering = bool(row["revoked"] is not None and job and job["state"] in {"queued", "running", "cancel_requested"}
                          and json.loads(job["plan_json"])["operations"] == ["registration.refresh"]
                          and conn.execute("SELECT 1 FROM pending_enrollments WHERE device=? AND expires>?", (device, now)).fetchone())
        if row["revoked"] is not None and not recovering:
            return {"protocol": 1, "state": "blocked", "allowed_operations": [], "job": None, "inventory_revision": 0}
        saved = conn.execute("SELECT * FROM maintenance_inventory WHERE device=?", (device,)).fetchone()
        revision = saved["revision"] if saved else 0
        if inventory is not None:
            if recovering and (inventory.get("computer") is not None or inventory.get("network_metric") is not None or any(item["component"] != "registration" for item in inventory["components"])):
                raise support.Rejected(403, "Для восстановления разрешены только сведения регистрации.")
            encoded, changed = _inventory_payload(inventory, saved, now)
            revision += changed
            conn.execute("INSERT INTO maintenance_inventory VALUES (?,?,?,?) ON CONFLICT(device) DO UPDATE SET "
                         "revision=excluded.revision,payload=excluded.payload,last_seen=excluded.last_seen", (device, revision, encoded, now))
        capabilities = (inventory or (json.loads(saved["payload"]) if saved else {})).get("capabilities", [])
        allowed = (["registration.refresh"] if recovering else list(OPERATIONS) if all(operation in capabilities for operation in network_metric.METRIC_OPERATIONS)
                   else list(LEGACY_OPERATIONS))
        result = {"protocol": 1, "state": "active", "allowed_operations": allowed, "job": None, "inventory_revision": revision}
        if not job or job["state"] not in {"queued", "running", "cancel_requested", "unconfirmed"}:
            return result
        value = json.loads(job["plan_json"])
        if factory_binding is not None and value.get("binding") != factory_binding:
            next_state = "failed" if job["state"] == "queued" else "cancel_requested" if job["state"] == "running" else job["state"]
            conn.execute("UPDATE maintenance_jobs SET state=?,error='precondition_changed' WHERE id=?", (next_state, job["id"]))
            job = conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job["id"],)).fetchone()
            if next_state == "failed":
                return result
        if job["state"] == "queued":
            if inventory is None and not recovering:
                return result
            if value["identity"] != identity(row) or not recovering and revision != value["inventory_revision"]:
                conn.execute("UPDATE maintenance_jobs SET state='failed',error='precondition_changed' WHERE id=?", (job["id"],))
                return result
            if value.get("network_metric"):
                try:
                    selected = network_metric.bind_snapshot(inventory, value["network_metric"], value["operations"][0], value["package"]["source_manifest_sha256"])
                    if selected != value["network_metric_snapshot"]:
                        raise support.Rejected(409, "Network snapshot changed")
                except support.Rejected:
                    conn.execute("UPDATE maintenance_jobs SET state='failed',error='precondition_changed' WHERE id=?", (job["id"],))
                    return result
            conn.execute("UPDATE maintenance_jobs SET state='running',attempt=1,lease_hash=?,lease_until=? WHERE id=? AND state='queued'",
                         (digest(claim), min(now + 900, job["expires"]), job["id"]))
            job = conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job["id"],)).fetchone()
        elif not secrets.compare_digest(job["lease_hash"] or "", digest(claim)):
            raise support.Rejected(409, "Задание уже принято другой попыткой модуля.")
        if progress is not None and job["state"] == "running":
            if (job["attempt"] != 1 or not secrets.compare_digest(job["lease_hash"] or "", digest(claim))
                    or job["lease_until"] is None or job["lease_until"] <= now or job["expires"] <= now):
                raise support.Rejected(409, "Действующая попытка задания не подтверждена.")
            _record_progress(conn, job, progress, now)
        result["job"] = _private_job(job, value, installation)
        result["allowed_operations"] = value["operations"]
        if job["state"] in {"cancel_requested", "unconfirmed"}:
            result["allowed_operations"] = []
        return result


def leased(device, installation, credential, address, job_id, lease):
    with support._connection(write=True) as conn:
        _authenticate(conn, device, installation, credential, address)
        _expire(conn, device, time.time())
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE id=? AND device=?", (job_id, device)).fetchone()
        if not job or job["state"] not in {"running", "cancel_requested"} or not secrets.compare_digest(job["lease_hash"] or "", digest(lease)):
            raise support.Rejected(409, "Действующая попытка задания не подтверждена.")
        return dict(job)


def complete(device, installation, credential, address, job_id, lease, receipts):
    with support._connection(write=True) as conn:
        row = _authenticate(conn, device, installation, credential, address)
        _expire(conn, device, time.time())
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE id=? AND device=?", (job_id, device)).fetchone()
        if not job or not secrets.compare_digest(job["lease_hash"] or "", digest(lease)):
            raise support.Rejected(409, "Попытка задания не подтверждена.")
        encoded = canonical(receipts)
        if job["state"] not in {"running", "cancel_requested", "unconfirmed", "awaiting_receipt"}:
            if job["receipts_json"] == encoded:
                return public_job(job)
            raise support.Rejected(409, "Задание уже закрыто или его результат не подтверждён.")
        value = json.loads(job["plan_json"])
        offline = value.get("mode") == "offline_recovery"
        if offline and (not job["attempt"] or not job["lease_until"] or job["lease_until"] <= time.time()
                        or not _offline_installation(conn, row, job, value)):
            if job["receipts_json"] == encoded:
                return public_job(job)
            raise support.Rejected(409, "Действующая попытка передачи локальной квитанции не подтверждена.")
        if {item["operation"] for item in receipts} != set(value["operations"]) or len(receipts) != len(value["operations"]):
            raise support.Rejected(422, "Нужна отдельная квитанция каждого компонента плана.")
        for receipt in receipts:
            network_metric.verify_receipt(value, receipt)
        verified = all(item["status"] == "verified" and item["code"] in {"verified", "already_current"}
                       and item["evidence"].get("identity_preserved") is True
                       and item["evidence"].get("configuration_preserved") is True
                       and (item["operation"] not in {"ssh.repair", "vpn.repair", "rustdesk.repair"} or item["evidence"].get("service_running") is True)
                       and (item["operation"] not in {"endpoint.repair", "module.update"} or item["evidence"].get("task_ready") is True)
                       for item in receipts)
        absent_account = any(item["component"] == "ssh" and item.get("account_absent") is True for item in value["components"])
        if absent_account:
            ssh = next((item["evidence"] for item in receipts if item["operation"] == "ssh.repair"), None)
            if ssh and (ssh.get("account_recreated") is not True or ssh.get("original_installer_sid_preserved") is not True
                        or not ssh.get("old_account_sid") or not ssh.get("new_account_sid") or ssh["old_account_sid"] == ssh["new_account_sid"]):
                verified = False
        registration_unconfirmed = (row["revoked"] is not None or row["registered"] is None or
                                    value.get("reenrollment_grant_hash") and row["grant_hash"] != value["reenrollment_grant_hash"])
        if registration_unconfirmed:
            verified = False  # A component report cannot replace the real fresh-grant /register receipt.
        uncertain = bool(offline and registration_unconfirmed) or any(item["code"] == "interrupted" or item["code"] == "native_failed" and
                        item["evidence"].get("native_exit_code") is None for item in receipts)
        state = ("finalizing" if value.get("reenrollment_grant_hash") else "verified") if verified else "unconfirmed" if uncertain else "cancelled" if job["state"] == "cancel_requested" and all(
            item["code"] == "cancelled" for item in receipts) else "failed"
        conn.execute("UPDATE maintenance_jobs SET state=?,receipts_json=?,error=? WHERE id=?", (state, encoded, None if verified else
                     "cancelled" if state == "cancelled" else "component_result_unconfirmed", job_id))
        return public_job(conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job_id,)).fetchone())


def downloaded(device, request_id, kind, operations):
    with support._connection() as conn:
        _live(conn, device)
        row = conn.execute("SELECT * FROM maintenance_downloads WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if row and (row["kind"] != kind or json.loads(row["operations_json"]) != operations):
            raise support.Rejected(409, "Идентификатор загрузки уже использован для другого пакета.")
        return json.loads(row["descriptor_json"]) if row else None


def save_download(device, request_id, kind, operations, descriptor, expected, reenrollment_grant_hash=None):
    if any(operation in network_metric.METRIC_OPERATIONS for operation in operations):
        raise support.Rejected(422, "Сетевая метрика доступна только через действующий модуль SYSTEM.")
    with support._connection(write=True) as conn:
        row = _live(conn, device)
        if identity(row) != expected["identity"]:
            raise support.Rejected(409, "Регистрационная личность изменилась во время подготовки пакета.")
        now = time.time()
        _expire(conn, device, now)
        if conn.execute("SELECT 1 FROM maintenance_jobs WHERE device=? AND state IN ('planned','queued','running','cancel_requested','unconfirmed','awaiting_receipt','finalizing')", (device,)).fetchone():
            raise support.Rejected(409, "Сначала завершите прежнее обслуживание ПК.")
        expires = min(now + 3600, expected["package_expires"])
        if reenrollment_grant_hash:
            support._reserve_reenrollment(conn, device, row["label"], row["address"], row["revoked"], reenrollment_grant_hash)
            conn.execute("UPDATE pending_enrollments SET expires=MIN(expires,?) WHERE device=?", (expires, device))
        value = {"protocol": 1, "device": device, "installation": row["installation"], "operations": operations,
                 "request_id": request_id.replace("-", ""), "mode": "offline_recovery", "old_grant_sha256": row["grant_hash"],
                 "identity": identity(row), "inventory_revision": expected["inventory_revision"],
                 "components": (expected["inventory"] or {}).get("components", []), "binding": expected["binding"],
                 "manifest_sha256": expected["manifest_sha256"], "recovery_ticket_hash": expected.get("recovery_ticket_hash"),
                 "package": descriptor, "reenrollment_grant_hash": reenrollment_grant_hash, "created": now, "expires": expires}
        job_id = "maintenance-" + uuid.uuid4().hex
        encoded = canonical(value)
        conn.execute("INSERT INTO maintenance_jobs(id,device,request_id,plan_json,plan_sha,state,created,expires) "
                     "VALUES (?,?,?,?,?,'awaiting_receipt',?,?)", (job_id, device, request_id, encoded, digest(encoded), now, expires))
        conn.execute("INSERT INTO maintenance_downloads VALUES (?,?,?,?,?,?,?)", (
            device, request_id, kind, canonical(operations), canonical(descriptor), time.time(), job_id))


def finalization_context(device, request_id):
    with support._connection() as conn:
        row = _live(conn, device)
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if not job:
            raise support.Rejected(404, "Подготовленное восстановление не найдено.")
        value = json.loads(job["plan_json"])
        if (job["state"] not in {"finalizing", "verified"} or value["operations"] != ["registration.refresh"]
                or not value.get("reenrollment_grant_hash") or row["revoked"] is not None or row["registered"] is None
                or row["grant_hash"] != value["reenrollment_grant_hash"] or row["installation"] != value["installation"]):
            raise support.Rejected(409, "Фактическое восстановление регистрации не подтверждено.")
        return dict(job)


def finalized(device, request_id, receipt=None):
    with support._connection(write=True) as conn:
        row = _live(conn, device)
        job = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if not job:
            raise support.Rejected(404, "Задание не найдено.")
        value = json.loads(job["plan_json"])
        if job["state"] != "finalizing" or row["revoked"] is not None or row["grant_hash"] != value.get("reenrollment_grant_hash"):
            return public_job(job)
        conn.execute("UPDATE maintenance_jobs SET state=?,finalization_json=?,error=? WHERE id=?", (
            "verified" if receipt else "finalizing", canonical(receipt or {}), None if receipt else "factory_finalization_unconfirmed", job["id"]))
        return public_job(conn.execute("SELECT * FROM maintenance_jobs WHERE id=?", (job["id"],)).fetchone())
