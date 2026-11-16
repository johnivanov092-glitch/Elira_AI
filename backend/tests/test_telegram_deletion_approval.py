"""О1 in Telegram (John 2026-11-16): the deletion question reaches the owner, it does not hang silently.

Nobody sees the app's Workflow tray from Telegram, so the card comes to the chat and the
owner's next text message is its answer: «да» runs the call, anything else refuses it.
"""
from __future__ import annotations

import threading
from unittest.mock import patch

import app.application.skill_services.telegram_runtime as tg_rt
import app.application.telegram.store as tg_store
from app.application.code_agent.run_control import begin_workflow_response, wait_workflow_response
from test_telegram_owner import OWNER, _message, bot  # noqa: F401 - the bot fixture


def _answer(response_id: str) -> str:
    waiting = wait_workflow_response(response_id=response_id, cancel_event=threading.Event(), step=1)
    try:
        while True:
            next(waiting)
    except StopIteration as stop:
        return str((stop.value.response or {}).get("action"))


def _run_with_card(reply: str, outcome: dict, *, kind: str = "approval"):
    def run_agent(**kwargs):
        response_id = f"tg-card-{reply}-{kind}"
        begin_workflow_response(response_id)
        kwargs["on_event"]({"type": "workflow_request", "status": "waiting_approval", "response_id": response_id,
                            "request": {"kind": kind, "message": "Удаление — нужно ваше «Да» в любом режиме. "
                                                                 "run_bash удалит: Remove-Item C:\\Temp\\x.txt"}})
        tg_rt.process_message("t", _message(OWNER, reply))     # the owner answers while the run waits
        outcome["action"] = _answer(response_id) if kind == "approval" else None
        return {"ok": True, "answer": "Готово.", "tool_results": []}
    return run_agent


def test_the_owner_sees_the_deletion_and_his_yes_runs_it(bot):  # noqa: F811
    tg_store.set_config_value("owner_chat_id", str(OWNER))
    outcome = {}
    with patch("app.application.chat.runtime.run_agent", _run_with_card("да", outcome)):
        tg_rt.process_message("t", _message(OWNER, "удали C:\\Temp\\x.txt"))
    texts = [text for chat_id, text in bot["sent"] if chat_id == OWNER]
    question = next(text for text in texts if text.startswith("❓"))
    assert "Remove-Item C:\\Temp\\x.txt" in question and "«да»" in question
    assert "✅ Подтверждено, выполняю." in texts and outcome["action"] == "accept"
    assert not any("Ещё работаю" in text for text in texts)        # the answer is not a new task


def test_any_other_answer_refuses_and_the_run_goes_on(bot):  # noqa: F811
    tg_store.set_config_value("owner_chat_id", str(OWNER))
    outcome = {}
    with patch("app.application.chat.runtime.run_agent", _run_with_card("нет, оставь", outcome)):
        tg_rt.process_message("t", _message(OWNER, "почисти временные файлы"))
    texts = [text for chat_id, text in bot["sent"] if chat_id == OWNER]
    assert outcome["action"] == "decline" and "⛔ Не выполняю — Элира выберет другой путь." in texts
    assert texts[-1] == "Готово."                                    # the run finished with its answer


def test_only_an_approval_card_becomes_a_question(bot):  # noqa: F811
    tg_store.set_config_value("owner_chat_id", str(OWNER))
    outcome = {}
    with patch("app.application.chat.runtime.run_agent", _run_with_card("да", outcome, kind="input")):
        tg_rt.process_message("t", _message(OWNER, "задача"))
    texts = [text for chat_id, text in bot["sent"] if chat_id == OWNER]
    assert not any(text.startswith("❓") for text in texts)
    assert any("Ещё работаю" in text for text in texts)             # unchanged behaviour of a busy chat
