"""PC chat: task → action → answer by its result (owner's decision 2026-11-11).

Two things let Elira write "done" in a PC chat without calling anything. The chat's history is a sliding window
kept by the server; once the chat outgrew it, the real tool calls of earlier turns were replaced by bare text, and
the model copied its own earlier answers. And the answer check never compared an answer with what the run did.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.application.code_agent import agent_loop
from app.application.code_agent.answer_acceptance import DEVICE_ANSWER_NOTE, AnswerAcceptance
from app.application.code_agent.run_evidence import RunEvidence
from app.application.code_agent.run_journal import RunJournal
from app.application.code_agent.task_outcomes import TaskOutcome
from app.application.it_ops import helpnet_agent, helpnet_diagnostics
from app.infrastructure.it_ops import support

DEVICE = "client-" + "c" * 24
TOKEN = "test-token"


def run_id(number: int) -> str:
    return f"{number:032x}"


@pytest.fixture
def pc_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "journals"))

    def data_subdir(name):
        directory = tmp_path / name
        directory.mkdir(exist_ok=True)
        return directory

    monkeypatch.setattr(helpnet_agent, "data_subdir", data_subdir)
    support.issue(DEVICE, "PC-A", "10.203.77.140", hashlib.sha256(TOKEN.encode()).hexdigest())
    support.register(DEVICE, TOKEN, "10.203.77.140", "c" * 32, "PC-A", "ssh-ed25519 test")
    pc_calls = []

    def invoke(device, name, args):
        pc_calls.append((device, name, args))
        return {"hostname": "PC-A", "exit_code": 0, "output": "PC-A\r\n"}

    monkeypatch.setattr(helpnet_diagnostics, "invoke", invoke)
    return pc_calls


def ask(number: int, question: str, chat, **options):
    prepared = helpnet_agent.prepare(run_id(number), DEVICE, question)
    stream = agent_loop.stream_code_agent(
        user_message=question, project_root=Path(prepared["project_root"]), session_id=prepared["session_id"],
        conversation_history=prepared["conversation_history"], history_run_id=prepared["history_run_id"],
        run_id=run_id(number), chat_fn=chat, auto_remember=False, permission_mode="bypass", **options)
    return prepared, list(helpnet_agent.track_stream(stream, run_id(number), DEVICE))


def final_text(events) -> str:
    return next(event["text"] for event in events if event["type"] == "final_response")


def pc_tool_call(script: str = "hostname") -> dict:
    return {"message": {"content": "", "tool_calls": [{"id": "pc-1", "function": {
        "name": "ssh_run_ps", "arguments": {"script": script}}}]}}


def test_real_tool_history_survives_the_history_window(pc_chat):
    """The window (24 rows, 20000 characters) slides and cuts its oldest row; the earlier tool calls stay."""
    seen: list[list[dict]] = []

    def chat(**kwargs):
        seen.append(list(kwargs["messages"]))
        asked_now = not any(message.get("role") == "tool" for message in kwargs["messages"][-2:])
        return pc_tool_call() if asked_now else {"message": {"content": "Имя ПК: PC-A", "tool_calls": []}}

    for number in range(1, 15):
        prepared, events = ask(number, f"Вопрос {number}: узнай имя ПК. " + "подробность " * 150, chat)
        assert events[-1]["ok"] is True
        assert any(event["type"] == "tool_call" and event["tool"] == "ssh_run_ps" for event in events)
    assert len(pc_chat) == 14
    # The last turn was asked with a window that no longer starts where the stored transcript starts …
    window = prepared["conversation_history"]
    assert len(window) < 26 and not window[0]["content"].startswith("Вопрос 1:")
    exact = RunJournal.history_for_next_message(
        prepared["history_run_id"], session_id=prepared["session_id"], project_root=prepared["project_root"],
        conversation_history=window)
    assert exact is None, "an exact match is expected to fail once the window has moved"
    # … and the model still received the turns the window shows as real calls with their results,
    last_request = seen[-2]
    turns_shown = sum(1 for row in window if row["role"] == "user")
    earlier_results = [message for message in last_request if message.get("role") == "tool"]
    assert len(earlier_results) == turns_shown >= 8
    assert sum(1 for message in last_request if message.get("role") == "assistant" and message.get("tool_calls")) == turns_shown
    # … and nothing older: a PC chat never ends, so its model history stays as bounded as its window.
    questions = [str(message.get("content")) for message in last_request if message.get("role") == "user"]
    assert len(questions) == turns_shown + 1 and not any(text.startswith("Вопрос 1:") for text in questions)


def test_a_changed_chat_is_not_taken_for_a_moved_window(pc_chat):
    stored = [{"role": "user", "content": "первый вопрос"}, {"role": "assistant", "content": "первый ответ"},
              {"role": "user", "content": "второй вопрос"}, {"role": "assistant", "content": "второй ответ"}]
    assert RunJournal._window_shows_tail(stored, stored[1:])
    assert RunJournal._window_shows_tail(stored, [{"role": "assistant", "content": "первый от"}, *stored[2:]])
    assert not RunJournal._window_shows_tail(stored, [{"role": "assistant", "content": "другой ответ"}, *stored[2:]])
    assert not RunJournal._window_shows_tail(stored, [stored[2], {"role": "assistant", "content": "подменённый"}])
    assert not RunJournal._window_shows_tail(stored, [{"role": "user", "content": "лишнее"}, *stored])
    assert not RunJournal._window_shows_tail(stored, [])


def healthy_turn(number: int, question: str) -> None:
    """One ordinary turn: the model calls the PC tool and answers by its result."""
    calls = []

    def chat(**kwargs):
        calls.append(True)
        return pc_tool_call() if len(calls) == 1 else {"message": {"content": "Имя ПК: PC-A", "tool_calls": []}}

    _, events = ask(number, question, chat)
    assert events[-1]["ok"] is True and len(calls) == 2


def texts(request: list[dict], role: str) -> list[str]:
    return [str(message.get("content")) for message in request if message.get("role") == role]


def test_answer_without_a_pc_action_goes_back_to_the_action_once(pc_chat):
    healthy_turn(1, "Первый вопрос: узнай имя ПК")
    requests: list[list[dict]] = []

    def chat(**kwargs):
        requests.append(list(kwargs["messages"]))
        if len(requests) == 1:
            return {"message": {"content": "выполнено", "tool_calls": []}}
        if len(requests) == 2:
            return pc_tool_call("whoami")
        return {"message": {"content": "Пользователь: helpnet-elira", "tool_calls": []}}

    _, events = ask(2, "Второй вопрос: узнай пользователя", chat)
    assert [event.get("contract") for event in events if event["type"] == "answer_format_correction"] == ["device_action"]
    assert pc_chat[-1] == (DEVICE, "powershell", {"script": "whoami"})
    assert final_text(events) == "Пользователь: helpnet-elira"
    assert events[-1]["ok"] is True and events[-1]["answer_status"] == "complete"
    first, second = requests[0], requests[1]
    assert any(text.startswith("Первый вопрос") for text in texts(first, "user"))
    # The return to the action is the runtime's own note: never a user turn, and the unbacked text is not
    # left standing as the model's reply.
    assert any("[Проверка действия]" in text for text in texts(second, "system") + texts(second, "tool"))
    assert not any("[Проверка действия]" in text for text in texts(second, "user"))
    assert "выполнено" not in texts(second, "assistant")
    # The repeated step sees the task alone: the earlier turns, which the first answer followed, are set aside.
    assert texts(second, "user") == ["Второй вопрос: узнай пользователя"] and not texts(second, "tool")
    state = RunJournal.load(run_id(2)).state
    assert state["device_action_correction_sent"] is True and state["called_tools"] == ["ssh_run_ps"]
    # The chat goes on from this real action: the next turn's history holds it with its tool call.
    later: list[list[dict]] = []

    def next_chat(**kwargs):
        later.append(list(kwargs["messages"]))
        return pc_tool_call() if len(later) == 1 else {"message": {"content": "Имя ПК: PC-A", "tool_calls": []}}

    ask(3, "Третий вопрос: узнай имя ПК", next_chat)
    assert any("Второй вопрос" in text for text in texts(later[0], "user"))
    assert any(message.get("role") == "assistant" and message.get("tool_calls") for message in later[0])


def test_second_answer_without_a_pc_action_is_accepted_and_says_so(pc_chat):
    healthy_turn(1, "Первый вопрос: узнай имя ПК")
    requests: list[list[dict]] = []

    def chat(**kwargs):
        requests.append(list(kwargs["messages"]))
        if len(requests) == 1:
            return {"message": {"content": "RDP Wrapper — надстройка над службой удалённых рабочих столов.", "tool_calls": []}}
        return {"message": {"content": "Это надстройка.", "tool_calls": []}}

    _, events = ask(2, "Что такое RDP Wrapper?", chat)
    assert len(requests) == 2 and len(pc_chat) == 1
    # A question, not a task: the answer written with the whole chat in view stands, and says what it is.
    assert final_text(events) == DEVICE_ANSWER_NOTE + "\n\nRDP Wrapper — надстройка над службой удалённых рабочих столов."
    assert events[-1]["ok"] is True
    # The chat keeps the statement too: the next turn's history holds no bare answer that looks like a result.
    assert support.history(DEVICE)[-1]["body"].startswith(DEVICE_ANSWER_NOTE)
    # The earlier turns were only set aside for the repeated step: the next turn has them back with their tool calls.
    later: list[list[dict]] = []

    def next_chat(**kwargs):
        later.append(list(kwargs["messages"]))
        return pc_tool_call() if len(later) == 1 else {"message": {"content": "Имя ПК: PC-A", "tool_calls": []}}

    ask(3, "Третий вопрос: узнай имя ПК", next_chat)
    assert any(text.startswith("Первый вопрос") for text in texts(later[0], "user"))
    assert any("PC-A" in text for text in texts(later[0], "tool"))
    assert any(text.startswith(DEVICE_ANSWER_NOTE) for text in texts(later[0], "assistant"))


def test_ordinary_chat_is_never_asked_for_a_pc_action(tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "journals"))
    project = tmp_path / "project"
    project.mkdir()
    calls = []

    def chat(**kwargs):
        calls.append(True)
        return {"message": {"content": "Готово: объяснила.", "tool_calls": []}}

    events = list(agent_loop.stream_code_agent(
        user_message="Объясни, что такое DNS", project_root=project, run_id=run_id(77), chat_fn=chat,
        auto_remember=False, permission_mode="bypass"))
    assert len(calls) == 1
    assert final_text(events) == "Готово: объяснила."
    assert not any(event["type"] == "answer_format_correction" for event in events)


def test_a_pc_action_before_a_pause_counts_after_resume():
    """Run evidence starts empty on Resume; the journal's list of called tools stands in for it."""
    arguments = dict(
        final_text="Имя ПК: PC-A", raw_user_message="Узнай имя ПК", pending_redirected_jobs=(),
        active_capability_groups=(), task_outcome=TaskOutcome(), run_evidence=RunEvidence(), code_input_epoch=0,
        quote_word_limit=None, step=3, run_id=run_id(5), device_tools={"ssh_run_ps"})
    resumed = AnswerAcceptance().evaluate(**arguments, called_tools=("ssh_run_ps",))
    assert resumed.action == "accept" and resumed.text == "Имя ПК: PC-A"
    fresh = AnswerAcceptance().evaluate(**arguments)
    assert fresh.action == "retry" and fresh.reason == "device_action" and "ssh_run_ps" in fresh.correction
    assert [message["role"] for message in fresh.messages] == ["user"] and len(fresh.messages) == 1


def test_chat_history_survives_a_run_that_never_started(pc_chat):
    """A run bound to the chat but refused or stopped before it started leaves only the chat link in its journal."""
    healthy_turn(1, "Первый вопрос: узнай имя ПК")
    helpnet_agent.prepare(run_id(2), DEVICE, "Второй вопрос, прогон так и не начался")
    support.finish_agent_run(run_id(2), DEVICE)
    shown = helpnet_agent.transcript(DEVICE)
    by_run = {row["run_id"]: row for row in shown["runs"]}
    assert by_run[run_id(1)]["available"] is True and by_run[run_id(1)]["events"]
    assert by_run[run_id(2)]["available"] is False and by_run[run_id(2)]["events"] == []


def test_a_run_waits_for_the_one_before_it(pc_chat, tmp_path, monkeypatch):
    """The runtime writes one run at a time; the next one is queued (heartbeats), not refused."""
    monkeypatch.setattr(agent_loop, "_WRITE_QUEUE_POLL_SECONDS", 0.01)
    first = RunJournal(run_id(50))
    project = tmp_path / "other-project"
    project.mkdir()
    first.start({"project_root": str(project), "user_message": "долгий прогон"}, {})
    calls = []

    def chat(**kwargs):
        calls.append(True)
        return pc_tool_call() if len(calls) == 1 else {"message": {"content": "Имя ПК: PC-A", "tool_calls": []}}

    prepared = helpnet_agent.prepare(run_id(51), DEVICE, "Узнай имя ПК")
    stream = helpnet_agent.track_stream(agent_loop.stream_code_agent(
        user_message="Узнай имя ПК", project_root=Path(prepared["project_root"]), session_id=prepared["session_id"],
        conversation_history=prepared["conversation_history"], history_run_id=prepared["history_run_id"],
        run_id=run_id(51), chat_fn=chat, auto_remember=False, permission_mode="bypass"), run_id(51), DEVICE)
    waiting = [next(stream) for _ in range(3)]
    assert all(event == {"type": "heartbeat", "phase": "queued"} for event in waiting) and not calls
    first.finish()
    first.release()
    events = list(stream)
    assert events[-1]["type"] == "done" and events[-1]["ok"] is True
    assert final_text(events) == "Имя ПК: PC-A" and pc_chat == [(DEVICE, "powershell", {"script": "hostname"})]


def test_a_queued_run_gives_up_after_the_limit(pc_chat, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_loop, "_WRITE_QUEUE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(agent_loop, "_WRITE_QUEUE_SECONDS", 0.05)
    first = RunJournal(run_id(60))
    project = tmp_path / "other-project"
    project.mkdir()
    first.start({"project_root": str(project), "user_message": "долгий прогон"}, {})
    try:
        prepared = helpnet_agent.prepare(run_id(61), DEVICE, "Узнай имя ПК")
        events = list(helpnet_agent.track_stream(agent_loop.stream_code_agent(
            user_message="Узнай имя ПК", project_root=Path(prepared["project_root"]), session_id=prepared["session_id"],
            conversation_history=prepared["conversation_history"], run_id=run_id(61),
            chat_fn=lambda **kwargs: pytest.fail("the model must not be called"), auto_remember=False,
            permission_mode="bypass"), run_id(61), DEVICE))
    finally:
        first.finish()
        first.release()
    assert events[-1]["type"] == "done" and events[-1]["ok"] is False
    assert "another write run is active" in str(events[-1].get("error"))
    # The chat stays readable after the refusal.
    assert helpnet_agent.transcript(DEVICE)["runs"][-1]["available"] is False


def test_the_same_pc_command_with_only_its_clock_changed_is_turned_elsewhere(pc_chat, monkeypatch):
    # Test stand 17.11.2026, run 7ce20c48 (bypass): one Defender query 18 times in a row until the run was cancelled;
    # its output differed only in now=. Proposed 18.11: the sixth is not sent to the PC, the model gets the earlier
    # output and a note to look elsewhere; ignored three times, the next turn has no tools and it answers.
    clock = iter(range(60))
    monkeypatch.setattr(helpnet_diagnostics, "invoke", lambda device, name, args: (
        pc_chat.append((device, name, args))
        or {"hostname": "PC-A", "exit_code": 0, "ps_errors": [],
            "output": f"host=PC-A now=2026-11-17T23:{next(clock):02d}:00\r\n=== Defender 1116 last 30 days\r\n"}))
    script = "'host='+$env:COMPUTERNAME+' now='+(Get-Date).ToString('s'); '=== Defender 1116 last 30 days'"
    tools_seen: list[bool] = []

    def chat(**kwargs):
        tools_seen.append(bool(kwargs.get("tools")))
        if not kwargs.get("tools"):
            return {"message": {"content": "Защитник за 30 дней угроз не находил; источник майнера пока не найден.",
                                "tool_calls": []}}
        return pc_tool_call(script)

    _, events = ask(1, "ПК вчера лечили от майнера, после перезагрузки он опять появился. Найди, откуда.", chat)
    receipts = [event for event in events if event["type"] == "tool_call" and event["tool"] == "ssh_run_ps"]
    assert len(pc_chat) == 5                                                  # five reached the PC, no more
    assert [event.get("dispatched") is not False for event in receipts] == [True] * 5 + [False] * 4
    assert receipts[5]["error"] == "repeated_command_result" and "другую сторону" in receipts[5]["result"]
    assert "Defender 1116" in receipts[5]["result"]                           # the earlier output comes with it
    assert tools_seen[-1] is False and all(tools_seen[:-1])                   # one last turn without tools
    assert final_text(events).startswith("Защитник за 30 дней") and "ВОССТАНОВЛЕНИЕ" not in final_text(events)
    assert events[-1]["stop_reason"] == "answer"
