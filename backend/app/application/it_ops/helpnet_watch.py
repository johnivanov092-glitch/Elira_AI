"""Finite, explicitly requested watches. A SQLite lease prevents duplicate probes across workers."""
import json
import logging
import threading

from app.application.it_ops import helpnet_diagnostics
from app.infrastructure.it_ops import support

logger = logging.getLogger(__name__)
_guard = threading.Lock()
_shutdown = threading.Event()
_thread = None


def tick():
    job = support.claim_watch()
    if job is None:
        return False
    try:
        profile = job.get("profile", "service" if job["service"] else "legacy")
        if profile == "service":
            service = job["service"]
            result = helpnet_diagnostics.collect(job["device"],"service_status",{"service":service})
            if result.get("service","").casefold() != service.casefold() or not result.get("state"):
                raise ValueError("Имя службы в ответе не совпало.")
            permit = support.observe_service(job,result["state"])
            if permit:
                try:
                    result = helpnet_diagnostics.collect(job["device"],"service_start",{"service":service,"permit":permit})
                    if result.get("service","").casefold() != service.casefold() or result.get("state") != "Running":
                        raise ValueError("Состояние Running не подтверждено.")
                    note = f"Запуск {service} подтверждён: Running."
                except (ValueError, support.Rejected):
                    note = f"Запуск {service} не подтверждён. Повторный запуск этим наблюдением запрещён."
                support.finish_watch(job,[("service_start",note)])
            else:
                support.finish_watch(job,[])
            return True
        since = max(int(job["started"]), int(job["last_ok"] or job["started"]) - 2)
        args = {"since":since}
        if profile != "legacy":
            args["profile"] = profile
            if profile == "apps":
                args["applications"] = job["applications"]
        payload = helpnet_diagnostics.collect(job["device"], "events", args)
        helpnet_diagnostics.event_payload(payload, profile, job.get("applications") if profile == "apps" else None)
        entries = payload["events"]
        if not isinstance(entries, list):
            raise ValueError("Некорректный список событий Windows.")
        rows = []
        for event in entries:
            key = json.dumps(([event["channel"]] if profile != "legacy" else []) + [event["time"],event["record"],event["provider"]], ensure_ascii=False)
            text = f'{event["time"]} · ' + (event["channel"] + " · " if profile != "legacy" else "") + f'{event["provider"]} {event["code"]}\n{event["description"]}'
            rows.append((key, text[:2000]))
        support.finish_watch(job, rows, limited=bool(payload.get("limited")))
    except Exception as exc:
        note = str(exc) if isinstance(exc, support.Rejected) else "Проверку журнала не удалось подтвердить."
        support.finish_watch(job, [], error=note)
    return True


def _run():
    global _thread
    while not _shutdown.is_set():
        try:
            worked = tick()
        except Exception:
            logger.exception("Helpnet watch scheduler failed")
            worked = False
        if not worked:
            with _guard:
                if not support.has_active_watches():
                    _thread = None
                    return
            _shutdown.wait(3)


def start_worker():
    global _thread
    with _guard:
        if _thread and _thread.is_alive():
            return
        _shutdown.clear()
        _thread = threading.Thread(target=_run, name="helpnet-watches", daemon=True)
        _thread.start()


def stop_worker():
    with _guard:
        _shutdown.set()
        thread = _thread
    helpnet_diagnostics.cancel_all()
    if thread:
        thread.join(timeout=2)
