"""A support conversation uses only the selected device's transcript."""
import json
import hashlib
import re
import time
import uuid

from app.application.it_ops import helpnet_diagnostics, helpnet_watch
from app.infrastructure.it_ops import support


def request_key(device: str, request_id: str) -> str:
    return hashlib.sha256((device + uuid.UUID(request_id).hex).encode("ascii")).hexdigest()[:32]


def reply(device: str, question: str, request_id: str):
    previous, cached = support.prepare_reply(device, request_id, question)
    if cached is not None:
        return cached
    action = _explicit_action(question)
    if action:
        return _run_action(device, question, request_id, *action)
    raise support.Rejected(409, "Текстовый запрос требует общего агентного входа.")


def _explicit_action(question):
    text = " ".join(question.lower().strip(" .!").split())
    if text in ("/состояние","проверь состояние пк","покажи состояние пк"):
        return "snapshot", None
    if text in ("/журнал","покажи журнал windows","проверь журнал проводника"):
        return "events", None
    if text in ("/остановить","останови наблюдение","останови мониторинг"):
        return "stop", None
    match = re.fullmatch(r"(?:/наблюдать|(?:следи|наблюдай) за (?:ошибками проводника|проводником|журналом windows)) (\d{1,3})(?: мин(?:ут(?:у|ы)?|\.?)?)?", text)
    if match:
        minutes = int(match[1])
        if not 1 <= minutes <= 240:
            raise support.Rejected(422, "Выберите от 1 до 240 минут.")
        return "start", minutes
    return None


def _run_action(device, question, request_id, action, minutes):
    lease, cached = support.claim_chat_action(device, request_id, question)
    if cached is not None:
        return cached
    evidence = False
    try:
        if action == "start":
            state = support.start_watch(device, minutes)
            helpnet_watch.start_worker()
            answer = "Наблюдение за журналом активно до " + time.strftime("%H:%M %Z", time.localtime(state["until"])) + "."
        elif action == "stop":
            support.stop_watch(device)
            helpnet_diagnostics.cancel(device)
            answer = "Наблюдение остановлено."
        else:
            args = {} if action == "snapshot" else {"since":int(time.time())-10800}
            data = helpnet_diagnostics.collect(device, action, args)
            answer = json.dumps(data, ensure_ascii=False, indent=2)
            evidence = True
    except support.Rejected as exc:
        answer = "Проверка не подтверждена. " + str(exc)
    return support.finish_chat_action(device, request_id, question, lease, answer, evidence=evidence)
