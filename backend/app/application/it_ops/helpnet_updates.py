"""Saved update catalogue and deliberate, serial promotion of fixed maintenance plans."""
from __future__ import annotations

import ast
import logging
import re
import threading
import time

from app.application.it_ops import helpnet_fleet, helpnet_maintenance as maintenance
from app.infrastructure.it_ops import support, update_rollouts as store

LOGGER = logging.getLogger(__name__)
_LOCK = threading.Lock()
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_REQUEST = re.compile(r"[a-f0-9]{32}\Z")
_OPERATIONS = ("module.update", "branding.repair")
_FAILURES = {"failed", "cancelled", "expired", "unconfirmed", "cancel_requested", "awaiting_receipt", "finalizing"}


def _literal_version(root, filename):
    tree = ast.parse(maintenance._plain(root, filename).read_text(encoding="utf-8-sig"))
    values = [node.value.value for node in tree.body if isinstance(node, ast.Assign)
              and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets)
              and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)]
    if len(values) != 1 or not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", values[0]):
        raise support.Rejected(503, "Редакция исходника поставки не подтверждена.")
    return values[0]


def catalogue():
    source, branding = None, None
    try:
        root = maintenance._root()
        source = maintenance._sources(root)
        branding = _literal_version(root, "scripts/client_branding.py")
    except (support.Rejected, OSError, SyntaxError, ValueError):
        LOGGER.warning("Helpnet update catalogue source unavailable")
        source = None
    components = [
        {"component": "module", "title": "Модуль обслуживания", "operation": "module.update",
         "available_version": maintenance._PLATFORM_MODULE_VERSION if source else None, "comparison": "source",
         "description": "Точная редакция определяется SHA-256, переданным проверенным модулем, или подтверждённой квитанцией обновления. Маркер возможностей сам по себе не определяет редакцию файлов."},
        {"component": "branding", "title": "Оформление Helpnet", "operation": "branding.repair",
         "available_version": branding if source else None, "comparison": "version",
         "description": "Применяет оформление текущей поставки, сохраняя идентичность и ключи подключения."},
    ]
    for component, title in (("registration", "Регистрация"), ("ssh", "Диагностический SSH"),
                             ("vpn", "WireGuard"), ("rustdesk", "RustDesk"), ("endpoint", "Обновление адреса VPN")):
        components.append({"component": component, "title": title, "operation": None,
                           "available_version": None, "comparison": "unavailable",
                           "description": "Версия для автоматического сравнения не опубликована. Штатный ремонт доступен отдельно в карточке ПК; он не является общим обновлением версии программы."})
    return {"source_ready": source is not None, "source_sha256": source, "components": components,
            "release_notes": ["Обновления модуля и оформления выполняются раздельными планами.",
                              "Здоровые RustDesk и VPN не переустанавливаются этим выпуском.",
                              "Отдельного описания изменений файлов поставщик каталога не публикует; редакция закреплена SHA-256 исходников."]}


def _comparison(device, component, source):
    installed = next((item for item in device["maintenance"]["components"] if item["component"] == component["component"]), None)
    version = installed.get("version") if installed else None
    result = {"component": component["component"], "installed_version": version,
              "available_version": component["available_version"], "comparison": component["comparison"],
              "state": "unknown", "reason": "Редакция установленного компонента не подтверждена."}
    if not installed:
        result["reason"] = "Сохранённых сведений о компоненте нет."
    elif installed["ownership"] != "owned":
        result["reason"] = "Владение компонентом не подтверждено; замена из центра обновлений запрещена."
    elif installed["status"] in {"missing", "broken"}:
        result.update(state="repair_needed", reason="Компонент требует проверки или ремонта в карточке ПК.")
    elif installed["status"] != "ok":
        result["reason"] = "Состояние компонента не подтверждено."
    elif device["maintenance"]["state"] != "ready":
        result["reason"] = "Сведения модуля устарели. Указана сохранённая версия."
    elif component["comparison"] == "unavailable":
        result["reason"] = "Компонент исправен по сохранённым сведениям. Каталог доступных версий не опубликован; сравнение версий не выполняется."
    elif not source["source_ready"]:
        result["reason"] = "Текущая поставка фабрики не прошла сверку."
    elif component["comparison"] == "source":
        proof = device["maintenance"].get("module_source_sha256")
        delivery = device.get("component_deliveries", {}).get(component["component"])
        if not proof and delivery and (device["maintenance"]["last_seen"] or 0) > delivery["created_at"]:
            proof = delivery["source_sha256"]
        if proof and _SHA.fullmatch(proof) and version == component["available_version"]:
            current = proof == source["source_sha256"]
            result.update(state="current" if current else "update_available",
                          reason="Подтверждена текущая поставка." if current else "Подтверждённая поставка отличается от доступной.")
    elif component["comparison"] == "version" and version and component["available_version"]:
        current = version == component["available_version"]
        result.update(state="current" if current else "update_available",
                      reason="Версия совпадает с поставкой." if current else "Версия отличается от доступной; проверьте план применения.")
    return result


def overview():
    saved, source = helpnet_fleet.project(), catalogue()
    devices = [{"device": device["id"], "components": [_comparison(device, item, source) for item in source["components"]]}
               for device in saved["devices"]]
    return {"as_of": saved["as_of"], **source, "devices": devices,
            "rollouts": [_project(row, saved) for row in store.list_rollouts()]}


def _devices(saved):
    return {item["id"]: item for item in saved["devices"]}


def _fresh_target(target, saved):
    device = _devices(saved).get(target["device"])
    if not device or not device["maintenance"]["credential_ready"] or device["maintenance"]["state"] != "ready":
        raise support.Rejected(409, "Для выбранного ПК нет свежих сведений действующего модуля.")
    if target["stage"] == "company" and device["company_id"] != target["company_id"]:
        raise support.Rejected(409, "ПК перемещён в другую компанию. Подготовьте новый выпуск.")
    for operation in target["operations"]:
        component = next((item for item in device["maintenance"]["components"] if item["component"] == operation.split(".")[0]), None)
        if not component or component["ownership"] != "owned" or component["status"] != "ok":
            raise support.Rejected(409, "Обновление требует исправного собственного компонента. Для ремонта откройте карточку ПК.")
    return device


def _job_ok(job):
    return bool(job and job["state"] == "verified" and job["receipts"] and
                len(job["receipts"]) == len(job["operations"]) and
                {item["operation"] for item in job["receipts"]} == set(job["operations"]) and
                all(item["status"] == "verified" and item["code"] in {"verified", "already_current"} for item in job["receipts"]))


def _can_advance(row, job, saved):
    if not _job_ok(job) or job["device"] != row["current"]["device"] or job["operations"] != row["current"]["operations"] or row["state"] in {"stopped", "completed"} or job["source_sha256"] != row["source_sha256"]:
        return False
    source = catalogue()
    if not source["source_ready"] or source["source_sha256"] != row["source_sha256"]:
        return False
    try:
        device = _fresh_target(row["current"], saved)
    except support.Rejected:
        return False
    state = device["maintenance"]
    # First explicit result check records when this operator observed the
    # terminal receipt. A later natural poll must pass this fence, even when
    # an already-current update leaves the inventory revision unchanged.
    if row["receipt_observed_at"] is None:
        return True
    if state["inventory_revision"] < job["inventory_revision"] or (state["last_seen"] or 0) <= row["receipt_observed_at"]:
        return False
    if "module.update" in job["operations"]:
        component = next(item for item in state["components"] if item["component"] == "module")
        if component.get("version") != maintenance._PLATFORM_MODULE_VERSION:
            return False
    if "branding.repair" in job["operations"]:
        component = next(item for item in state["components"] if item["component"] == "branding")
        if component.get("version") != catalogue()["components"][1]["available_version"]:
            return False
    return True


def _project(row, saved=None):
    saved = saved or helpnet_fleet.project()
    result = dict(row)
    # company_id is an internal membership fence; display targets remain public.
    job = store.step_job(row["id"], row["index"], row["current"]["device"]) if row["current"] else None
    result.update(job=job, plan=None, can_advance=False)
    if row["index"] > 0:
        target = row["targets"][row["index"] - 1]
        previous = store.step_job(row["id"], row["index"] - 1, target["device"])
        if previous and (previous["device"] != target["device"] or previous["operations"] != target["operations"] or previous["source_sha256"] != row["source_sha256"]):
            raise support.Rejected(503, "Сохранённый результат предыдущего этапа не соответствует выпуску.")
        result.update(last_completed_target=target, last_completed_job=previous)
    if job and (job["device"] != row["current"]["device"] or job["operations"] != row["current"]["operations"] or job["source_sha256"] != row["source_sha256"]):
        result.update(state="stopped" if row["state"] == "stopped" else "blocked", error="Сохранённое задание не соответствует выбранному этапу.")
        return result
    if job:
        expired = job["state"] in {"planned", "queued"} and job["expires"] <= time.time()
        lost_lease = job["state"] in {"running", "cancel_requested"} and (job.get("lease_until") is None or job["lease_until"] <= time.time())
        if (expired or lost_lease) and row["state"] not in {"stopped", "completed"}:
            result.update(state="blocked", error="Срок плана или аренды истёк; исход требует проверки.")
            return result
        if job["state"] == "planned":
            result["plan"] = {key: job[key] for key in ("id", "device", "request_id", "state", "plan_sha", "operations", "expires", "inventory_revision", "package_sha256")}
            result["plan"]["actions"] = [{"operation": operation, "action": "update" if operation == "module.update" else "repair"} for operation in job["operations"]]
            if row["state"] not in {"stopped", "completed"}:
                result["state"] = "planned" if job["expires"] > time.time() else "blocked"
        elif job["state"] in _FAILURES:
            result.update(state="stopped" if row["state"] == "stopped" else "blocked", error=job["error"] or job["state"])
        elif row["state"] not in {"stopped", "completed"}:
            result["state"] = "running"
        result["can_advance"] = _can_advance(row, job, saved)
    return result


def get(identifier):
    return _project(store.get(identifier))


def create(body):
    request_id, source = body["request_id"], catalogue()
    if not _REQUEST.fullmatch(request_id) or not source["source_ready"] or body["source_sha256"] != source["source_sha256"]:
        raise support.Rejected(409, "Поставка обновления изменилась или не подтверждена.")
    operations = [item for item in _OPERATIONS if item in body["operations"]]
    if not operations or len(operations) != len(body["operations"]):
        raise support.Rejected(422, "Выберите обновление модуля или оформления без повторений.")
    lab, pilot, group = body["lab_device"], body.get("pilot_device"), body["group_devices"]
    identifiers = [lab] + ([pilot] if pilot else []) + group
    if len(identifiers) != len(set(identifiers)) or len(group) > 100 or (group and (not pilot or not body["company_id"])):
        raise support.Rejected(422, "Этап компании требует отдельного пилотного ПК; цели не должны повторяться.")
    saved, targets = helpnet_fleet.project(), []
    devices = _devices(saved)
    for device, stage in [(lab, "lab")] + ([(pilot, "pilot")] if pilot else []) + [(item, "company") for item in group]:
        if device not in devices:
            raise support.Rejected(409, "Цель выпуска отсутствует среди действующих сохранённых ПК.")
        if stage == "company" and devices[device]["company_id"] != body["company_id"]:
            raise support.Rejected(409, "Выбранный ПК не относится к указанной компании.")
        for operation in operations:
            targets.append({"device": device, "stage": stage, "operations": [operation],
                            **({"company_id": body["company_id"]} if stage == "company" else {})})
    with _LOCK:
        result = store.create(request_id, {"source_sha256": source["source_sha256"], "operations": operations, "targets": targets})
    LOGGER.info("Helpnet rollout prepared: %s, %d deliberate steps", result["id"], len(targets))
    return _project(result, saved)


def _current(identifier, position):
    row = store.get(identifier)
    if row["index"] != position or row["state"] in {"blocked", "stopped", "completed"} or row["current"] is None:
        raise support.Rejected(409, "Этап недоступен. Обновите сведения; остановленный выпуск не возобновляется автоматически.")
    if catalogue()["source_sha256"] != row["source_sha256"]:
        raise support.Rejected(409, "Поставка фабрики изменилась. Создайте новый выпуск.")
    _fresh_target(row["current"], helpnet_fleet.project())
    return row


def prepare(identifier, position):
    with _LOCK:
        row = _current(identifier, position)
        job = store.step_job(identifier, position, row["current"]["device"])
        if job and job["state"] != "planned":
            return _project(row)
        store.change(identifier, position, "preparing")
        try:
            maintenance.plan(row["current"]["device"], store.step_request(identifier, position), row["current"]["operations"])
        except Exception:
            # Keep durable intent; an explicit repeat reconciles the same request,
            # never an automatic second builder or a new request ID.
            LOGGER.exception("Helpnet rollout plan outcome requires reconciliation: %s", identifier)
            raise
        return _project(store.change(identifier, position, "planned"))


def apply(identifier, position, plan_sha):
    with _LOCK:
        row = _current(identifier, position)
        job = store.step_job(identifier, position, row["current"]["device"])
        if not job or job["plan_sha"] != plan_sha or job["source_sha256"] != row["source_sha256"] or job["device"] != row["current"]["device"] or job["operations"] != row["current"]["operations"]:
            raise support.Rejected(409, "План текущего этапа не подтверждён.")
        if job["state"] != "planned":
            return _project(row)
        store.change(identifier, position, "applying")
        maintenance.apply(row["current"]["device"], job["request_id"], plan_sha)
        LOGGER.info("Helpnet rollout step explicitly applied: %s/%d", identifier, position)
        return _project(store.change(identifier, position, "running"))


def advance(identifier, position):
    with _LOCK:
        row = _current(identifier, position)
        job = store.step_job(identifier, position, row["current"]["device"])
        if not _can_advance(row, job, helpnet_fleet.project()):
            raise support.Rejected(409, "Нет подтверждённого результата и свежих сведений после этого этапа. Следующий ПК не запускается.")
        if row["receipt_observed_at"] is None:
            return _project(store.observe_receipt(identifier, position))
        next_position = position + 1
        result = store.change(identifier, position, "completed" if next_position == row["total"] else "ready", next_position=next_position)
        return _project(result)


def stop(identifier):
    with _LOCK:
        row = store.get(identifier)
        if row["state"] == "completed":
            return _project(row)
        # Save stop before contacting the existing job state machine. Unknown
        # cancellation outcome must never allow a later device to start.
        store.change(identifier, row["index"], "stopped")
        job = store.step_job(identifier, row["index"], row["current"]["device"])
        if job and job["device"] == row["current"]["device"] and job["operations"] == row["current"]["operations"] and job["source_sha256"] == row["source_sha256"] and job["state"] in {"planned", "queued", "running", "cancel_requested"}:
            maintenance.cancel(row["current"]["device"], expected_job_id=job["id"])
        LOGGER.info("Helpnet rollout stopped by operator: %s", identifier)
        return get(identifier)
