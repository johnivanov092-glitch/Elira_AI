"""Local, saved fleet projection. This module never probes or schedules a client."""
from __future__ import annotations

import json
import math
import re
import time

from app.infrastructure.it_ops import fleet, maintenance
from app.infrastructure.it_ops.maintenance_schema import COMPONENTS, OPERATIONS, RECEIPT_CODES
from app.infrastructure.it_ops.computer_inventory import POLL_MAX_BYTES


CONTACT_STALE_SECONDS = 15 * 60
DISK_STALE_SECONDS = 24 * 60 * 60
LOW_DISK_BYTES = 10 * 1024 ** 3
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_DEVICE = re.compile(r"client-[a-f0-9]{24}\Z")
_FOLDER = re.compile(r"folder-[a-f0-9]{32}\Z")
_JOB_STATES = {"planned", "queued", "running", "cancel_requested", "verified", "failed", "unconfirmed", "cancelled", "expired", "awaiting_receipt", "awaiting_registration", "finalizing"}


def _number(value, *, maximum=253402300799):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= maximum


def _text(value, limit=160):
    return isinstance(value, str) and len(value) <= limit and not any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)


def _json(value, maximum=65536):
    if not isinstance(value, str) or len(value) > maximum:
        return None
    try:
        return json.loads(value, parse_constant=lambda value: None)
    except (ValueError, TypeError, RecursionError):
        return None


def _issue(issues, code, message, severity="warning"):
    if not any(item["code"] == code for item in issues):
        issues.append({"code": code, "severity": severity, "message": message})


def _folders(rows):
    return {row["id"]: row for row in rows if isinstance(row.get("id"), str) and _FOLDER.fullmatch(row["id"])
            and _text(row.get("name"), 120) and row["name"].strip()
            and (row.get("parent_id") is None or isinstance(row["parent_id"], str) and _FOLDER.fullmatch(row["parent_id"]))}


def _ancestry(identifier, folders):
    chain = []
    seen = set()
    while identifier is not None:
        if identifier in seen or len(chain) >= 8 or identifier not in folders:
            return None
        seen.add(identifier)
        row = folders[identifier]
        chain.append(row)
        identifier = row["parent_id"]
    return list(reversed(chain))


def _inventory(row, issues, now):
    empty = {"components": [], "capabilities": []}
    if row is None:
        return empty, None, 0
    value = _json(row.get("payload"), maximum=POLL_MAX_BYTES)
    revision = row.get("revision")
    seen = row.get("last_seen")
    valid = (isinstance(value, dict) and value.get("version") == 1 and type(value.get("version")) is int
             and isinstance(value.get("components"), list) and len(value["components"]) <= 8
             and isinstance(value.get("capabilities"), list) and len(value["capabilities"]) <= 9
             and all(isinstance(item, str) and item in OPERATIONS for item in value["capabilities"])
             and len(set(value["capabilities"])) == len(value["capabilities"])
             and type(revision) is int and revision >= 0 and _number(seen, maximum=now + 60))
    components = []
    if valid:
        for item in value["components"]:
            if (not isinstance(item, dict) or not isinstance(item.get("component"), str) or item["component"] not in COMPONENTS
                    or not isinstance(item.get("status"), str) or item["status"] not in {"ok", "missing", "broken", "unknown"}
                    or not isinstance(item.get("ownership"), str) or item["ownership"] not in {"owned", "absent", "foreign", "unknown"}
                    or not _text(item.get("version"), 80)
                    or item.get("fingerprint") is not None and (not isinstance(item["fingerprint"], str) or not _HASH.fullmatch(item["fingerprint"]))
                    or "account_absent" in item and (item["component"] != "ssh" or type(item["account_absent"]) is not bool)):
                valid = False
                break
            components.append({key: item[key] for key in ("component", "status", "ownership", "version")} | {"fingerprint": item.get("fingerprint")}
                              | ({"account_absent": item["account_absent"]} if "account_absent" in item else {}))
        valid = valid and len({item["component"] for item in components}) == len(components)
    if not valid:
        _issue(issues, "inventory_invalid", "Сохранённые сведения о компонентах повреждены.", "error")
        return empty, None, 0
    source = value.get("module_source_sha256")
    if source is not None and (not isinstance(source, str) or not _HASH.fullmatch(source) or not any(
            item["component"] == "module" and item["status"] == "ok" and item["ownership"] == "owned" for item in components)):
        _issue(issues, "inventory_invalid", "Сохранённые сведения об исходниках модуля повреждены.", "error")
        return empty, None, 0
    return {"components": components, "capabilities": value["capabilities"],
            **({"module_source_sha256": source} if source is not None else {})}, seen, revision


def _job(row, issues, now):
    if row is None:
        return None
    plan = _json(row.get("plan_json"))
    receipts = _json(row.get("receipts_json"))
    state = row.get("state")
    valid = (isinstance(plan, dict) and isinstance(plan.get("operations"), list) and 1 <= len(plan["operations"]) <= 9
             and ("device" not in plan or plan["device"] == row.get("device"))
             and all(isinstance(item, str) and item in OPERATIONS for item in plan["operations"])
             and len(set(plan["operations"])) == len(plan["operations"])
             and isinstance(receipts, list) and len(receipts) <= 9 and state in _JOB_STATES
             and _number(row.get("created"), maximum=now + 60) and _number(row.get("expires"))
             and (row.get("lease_until") is None or _number(row["lease_until"]))
             and type(row.get("attempt")) is int and 0 <= row["attempt"] <= 1
             and isinstance(row.get("plan_sha"), str) and _HASH.fullmatch(row["plan_sha"])
             and isinstance(row.get("id"), str) and re.fullmatch(r"maintenance-[a-f0-9]{32}", row["id"])
             and isinstance(row.get("request_id"), str) and re.fullmatch(r"[a-f0-9]{32}", row["request_id"]))
    safe_receipts = []
    if valid:
        for receipt in receipts:
            if (not isinstance(receipt, dict) or receipt.get("operation") not in plan["operations"]
                    or not isinstance(receipt.get("status"), str) or receipt["status"] not in {"verified", "failed", "skipped"}
                    or not isinstance(receipt.get("code"), str) or receipt["code"] not in RECEIPT_CODES
                    or not isinstance(receipt.get("evidence"), dict)):
                valid = False
                break
            evidence = receipt["evidence"]
            safe = {key: evidence[key] for key in ("identity_preserved", "configuration_preserved", "service_running", "task_ready")
                    if type(evidence.get(key)) is bool}
            if type(evidence.get("native_exit_code")) is int and -2147483648 <= evidence["native_exit_code"] <= 2147483647:
                safe["native_exit_code"] = evidence["native_exit_code"]
            if _text(evidence.get("version"), 80):
                safe["version"] = evidence["version"]
            safe_receipts.append({"operation": receipt["operation"], "status": receipt["status"], "code": receipt["code"], "evidence": safe})
        valid = valid and len({receipt["operation"] for receipt in safe_receipts}) == len(safe_receipts)
        if state == "verified":
            valid = valid and {receipt["operation"] for receipt in safe_receipts} == set(plan["operations"]) and all(
                receipt["status"] == "verified" and receipt["code"] in {"verified", "already_current"}
                and receipt["evidence"].get("identity_preserved") is True
                and receipt["evidence"].get("configuration_preserved") is True
                and (receipt["operation"] not in {"ssh.repair", "vpn.repair", "rustdesk.repair"} or receipt["evidence"].get("service_running") is True)
                and (receipt["operation"] not in {"endpoint.repair", "module.update"} or receipt["evidence"].get("task_ready") is True)
                for receipt in safe_receipts)
    if not valid:
        _issue(issues, "maintenance_job_invalid", "Сохранённое задание обслуживания повреждено.", "error")
        return None
    error = row["error"] if _text(row.get("error"), 160) else None
    # Match the existing lease rules without persisting expiry during a GET.
    if state in {"planned", "queued"} and row["expires"] <= now:
        state, error = "expired", "expired"
    elif (state in {"running", "cancel_requested"} and plan.get("mode") == "pull"
          and (row["lease_until"] is not None and row["lease_until"] <= now or row["expires"] <= now)):
        state, error = "unconfirmed", "lease_expired"
    elif (state in {"awaiting_receipt", "cancel_requested"} and plan.get("mode") == "offline_recovery"
          and (row["attempt"] == 0 and row["expires"] <= now or row["attempt"] > 0 and row["lease_until"] is not None and row["lease_until"] <= now)):
        state, error = "unconfirmed", "receipt_unconfirmed"
    package = plan.get("package")
    kind = package.get("kind") if isinstance(package, dict) else None
    progress = maintenance.public_progress(row.get("progress"), row, now=now)
    if row.get("progress") is not None and progress is None:
        _issue(issues, "maintenance_progress_invalid", "Сохранённые сведения о ходе задания повреждены.", "error")
    return {key: row[key] for key in ("id", "device", "request_id", "plan_sha", "created", "expires", "lease_until", "attempt")} | {
        "state": state, "operations": plan["operations"], "receipts": safe_receipts, "error": error,
        "download_kind": kind if plan.get("mode") == "offline_recovery" and kind in {"initial_patch", "recovery"} else None,
        **({"progress": progress} if progress is not None else {})}


def _deliveries(jobs, now, device):
    result = {}
    for row in jobs:
        if row.get("device") != device or row.get("state") != "verified":
            continue
        checked = _job(row, [], now)
        plan = _json(row.get("plan_json"))
        source = (plan.get("package") or {}).get("source_manifest_sha256") if isinstance(plan, dict) and isinstance(plan.get("package"), dict) else None
        if not checked or not isinstance(source, str) or not _HASH.fullmatch(source):
            continue
        for receipt in checked["receipts"]:
            component = receipt["operation"].split(".")[0]
            if component not in result and receipt["status"] == "verified" and receipt["code"] in {"verified", "already_current"}:
                result[component] = {"source_sha256": source, "created_at": checked["created"], "job_id": checked["id"]}
    return result


def _window(rows, now):
    valid = [row for row in rows if _number(row.get("until"), maximum=now + 1440 * 60 + 60)
             and row["until"] > now and _text(row.get("reason"))]
    if not valid:
        return None
    chosen = max(valid, key=lambda row: row["until"])
    return {"until": chosen["until"], "reason": chosen["reason"], "scope": chosen["scope"], "id": chosen["scope_id"] or None}


def project(*, now=None):
    now = time.time() if now is None else now
    if not _number(now):
        raise ValueError("Invalid fleet clock")
    saved = fleet.snapshot()
    folders = _folders(saved["folders"])
    inventories = {row["device"]: row for row in saved["inventory"]}
    credentials = {row["device"]: row for row in saved["credentials"]}
    watches = {row["device"]: row for row in saved["watches"]}
    unread = {row["device"]: row["count"] for row in saved["unread"]}
    jobs = {}
    evidence = {}
    for row in saved["jobs"]:
        jobs.setdefault(row["device"], []).append(row)
    for row in saved["evidence"]:
        evidence.setdefault(row["device"], []).append(row)
    devices = []
    companies = {}
    # Include empty root folders too; company windows can be prepared explicitly.
    for folder in folders.values():
        if folder["parent_id"] is None:
            companies[folder["id"]] = {"id": folder["id"], "name": folder["name"], "device_count": 0, "attention_count": 0, "stale_count": 0, "window_until": None, "notify_unread": 0}
    for row in saved["devices"]:
        if not isinstance(row.get("id"), str) or not _DEVICE.fullmatch(row["id"]):
            continue
        identifier = row["id"]
        issues = []
        chain = _ancestry(row["folder_id"], folders)
        folder_id = row["folder_id"] if row["folder_id"] is None or isinstance(row["folder_id"], str) and _FOLDER.fullmatch(row["folder_id"]) else None
        company_id = chain[0]["id"] if chain else None
        company_name = chain[0]["name"] if chain else "Новые ПК"
        company_path = " / ".join(item["name"] for item in chain) if chain else ""
        if chain is None:
            _issue(issues, "folder_invalid", "Связь ПК с папкой повреждена.", "error")
        hostname = row["hostname"] if _text(row.get("hostname"), 64) and row["hostname"] else None
        description = row["display_name"] if _text(row.get("display_name"), 120) and row["display_name"] else row["label"] if _text(row.get("label"), 120) else ""
        if row["registered"] is None:
            _issue(issues, "registration_required", "Первая регистрация ПК ещё не подтверждена.")
        inventory, last_seen, revision = _inventory(inventories.get(identifier), issues, now)
        credential = credentials.get(identifier)
        credential_ready = bool(credential and credential["disabled"] == 0 and isinstance(row["installation"], str)
                                and re.fullmatch(r"[a-f0-9]{32}", row["installation"])
                                and credential["installation"] == row["installation"])
        maintenance_state = "needs_initial_patch" if not credential_ready else "ready" if last_seen is not None and last_seen > now - 300 else "offline"
        if not credential_ready:
            _issue(issues, "module_not_ready", "Установка модуля обслуживания не подтверждена.")
        elif maintenance_state == "offline":
            _issue(issues, "module_stale", "Нет свежих сохранённых сведений модуля обслуживания.")
        for component in inventory["components"]:
            if component["ownership"] == "foreign":
                _issue(issues, "component_foreign", "Есть компонент с чужим владельцем; автоматическая замена недоступна.", "error")
            elif component["status"] != "ok" or component["ownership"] in {"unknown", "absent"}:
                _issue(issues, "component_attention", "Сохранённая проверка компонента требует внимания.")
        watch = None
        saved_watch = watches.get(identifier)
        if saved_watch:
            valid_watch = (saved_watch.get("state") in {"active", "stopped", "expired"}
                           and (saved_watch.get("error") is None or _text(saved_watch["error"], 1024))
                           and (saved_watch.get("last_ok") is None or _number(saved_watch["last_ok"], maximum=now + 60))
                           and _number(saved_watch.get("until")))
            if valid_watch:
                watch = {key: saved_watch[key] for key in ("state", "error", "last_ok", "until")}
                if watch["state"] == "active" and watch["until"] <= now:
                    watch["state"] = "expired"
                if watch["error"]:
                    _issue(issues, "watch_error", "Последняя проверка наблюдения не подтверждена.", "error")
            else:
                _issue(issues, "watch_invalid", "Сохранённые сведения наблюдения повреждены.", "error")
        contacts = [(row.get("last_receipt_at"), "registration"), (last_seen, "maintenance"), (watch["last_ok"] if watch else None, "watch")]
        valid_contacts = [{"at": stamp, "source": source} for stamp, source in contacts if _number(stamp, maximum=now + 60)]
        contact = max(valid_contacts, key=lambda item: item["at"]) if valid_contacts else None
        stale = contact is None or contact["at"] <= now - CONTACT_STALE_SECONDS
        if contact is None:
            _issue(issues, "contact_unknown", "Время последнего подтверждённого контакта неизвестно.")
        elif stale:
            _issue(issues, "contact_stale", "Подтверждённого контакта не было более 15 минут.")
        disk = None
        for observation in evidence.get(identifier, []):
            payload = _json(observation.get("body"))
            if (isinstance(payload, dict) and isinstance(payload.get("hostname"), str) and _text(payload["hostname"], 64)
                    and payload["hostname"] and type(payload.get("free_bytes")) is int and 0 <= payload["free_bytes"] <= 2 ** 63 - 1
                    and _number(observation.get("created"), maximum=now + 60)):
                disk = {"free_bytes": payload["free_bytes"], "observed_at": observation["created"]}
                break
        if disk:
            if disk["observed_at"] <= now - DISK_STALE_SECONDS:
                _issue(issues, "disk_stale", "Сведения о свободном месте старше суток.")
            if disk["free_bytes"] < LOW_DISK_BYTES:
                _issue(issues, "disk_low", "В сохранённой проверке свободно меньше 10 ГиБ.")
        count = unread.get(identifier, 0)
        if type(count) is not int or count < 0:
            count = 0
        if count:
            _issue(issues, "unread_alerts", "В истории ПК есть непрочитанные оповещения.")
        device_jobs = jobs.get(identifier, [])
        job = _job(device_jobs[0], issues, now) if device_jobs else None
        if job and job["state"] in {"failed", "unconfirmed", "finalizing", "expired", "cancel_requested"}:
            _issue(issues, "maintenance_" + job["state"], {
                "failed": "Последнее обслуживание завершилось ошибкой.", "unconfirmed": "Результат обслуживания не подтверждён.",
                "finalizing": "Требуется завершить учёт персонального пакета.", "expired": "Срок последнего плана обслуживания истёк.",
                "cancel_requested": "Остановка обслуживания ещё не подтверждена.",
            }[job["state"]], "error" if job["state"] in {"failed", "unconfirmed"} else "warning")
        applicable = [window for window in saved["windows"] if window.get("scope") == "device" and window.get("scope_id") == identifier
                      or chain is not None and window.get("scope") == "company" and window.get("scope_id") == (company_id or "")]
        window = _window(applicable, now)
        device_window = _window([item for item in applicable if item["scope"] == "device"], now)
        notification_count = 0 if window else count
        devices.append({"id": identifier, "hostname": hostname, "description": description, "folder_id": folder_id,
                        "company_id": company_id, "company_name": company_name, "company_path": company_path,
                        "last_contact": contact, "disk": disk, "unread": count, "notify_unread": notification_count,
                        "watch": watch, "maintenance": {"state": maintenance_state, "credential_ready": credential_ready,
                            "last_seen": last_seen, "inventory_revision": revision, **inventory, "job": job},
                        "component_deliveries": _deliveries(device_jobs, now, identifier), "issues": issues,
                        "maintenance_window": window, "device_window": device_window})
        company = companies.setdefault(company_id, {"id": company_id, "name": company_name, "device_count": 0, "attention_count": 0,
                                                   "stale_count": 0, "window_until": None, "notify_unread": 0})
        company["device_count"] += 1
        company["attention_count"] += bool(issues)
        company["stale_count"] += stale
        company["notify_unread"] += notification_count
    for company in companies.values():
        window = _window([row for row in saved["windows"] if row.get("scope") == "company" and row.get("scope_id") == (company["id"] or "")], now)
        company["window_until"] = window["until"] if window else None
    return {"as_of": now, "folders": list(folders.values()), "devices": devices,
            "companies": sorted(companies.values(), key=lambda row: (row["name"].casefold(), row["id"] or ""))}


def set_window(scope, identifier, minutes, reason):
    return fleet.set_window(scope, identifier, minutes, reason)


def clear_window(scope, identifier):
    return fleet.clear_window(scope, identifier)
