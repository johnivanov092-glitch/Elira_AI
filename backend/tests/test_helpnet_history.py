"""UI turns, genuine model tool history and fixed observations keep their channels."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.application.it_ops import helpnet_agent
from app.infrastructure.it_ops import support

DEVICE = "client-" + "a" * 24
OTHER = "client-" + "b" * 24
FIRST = "1" * 32
SECOND = "2" * 32
TOKEN = "test-token"


@pytest.fixture
def history_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "journals"))
    def data_subdir(name):
        directory = tmp_path / name
        directory.mkdir(exist_ok=True)
        return directory
    monkeypatch.setattr(helpnet_agent, "data_subdir", data_subdir)
    for device, address, hostname, installation in (
        (DEVICE, "10.203.77.133", "HN-W11-LAB", "a" * 32),
        (OTHER, "10.203.77.134", "OTHER-PC", "b" * 32),
    ):
        support.issue(device, hostname, address, hashlib.sha256(TOKEN.encode()).hexdigest())
        support.register(device, TOKEN, address, installation, hostname, "ssh-ed25519 test")
    return tmp_path


def test_only_ui_and_model_turns_enter_history_before_limit(history_scope):
    helpnet_agent.prepare(FIRST, DEVICE, "First owner question")
    support.agent_event(FIRST, DEVICE, "assistant", "Actual model reply")
    support.finish_agent_run(FIRST, DEVICE, ok=True)
    support.observation(DEVICE, '{"hostname":"HN-W11-LAB","fixed_observation":"REAL-SNAPSHOT"}')
    native = json.dumps({"tool": "ssh_run_ps", "arguments": {"script": "DENIED-NATIVE-MARKER"},
                         "ok": False, "result": "user declined"})
    for _ in range(40):
        support.agent_event(FIRST, DEVICE, "evidence", native)
    support.observation(OTHER, "OTHER-PRIVATE")
    old_events = support.history(DEVICE)
    prepared = helpnet_agent.prepare(SECOND, DEVICE, "Second owner question")
    assert prepared["history_run_id"] == FIRST
    assert prepared["conversation_history"] == [
        {"role": "user", "content": "First owner question"},
        {"role": "assistant", "content": "Actual model reply"},
    ]
    cache = Path(prepared["project_root"]) / helpnet_agent.OBSERVATIONS_PATH
    raw = cache.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"\n")
    payload = json.loads(raw)
    assert payload["device"] == DEVICE
    assert "REAL-SNAPSHOT" in raw.decode("utf-8")
    assert "DENIED-NATIVE-MARKER" not in raw.decode("utf-8")
    assert "OTHER-PRIVATE" not in raw.decode("utf-8")
    assert support.history(DEVICE)[:-1] == old_events
    # Explicit button/chat compatibility retains its former observation history.
    legacy, _ = support.prepare_reply(DEVICE, "3" * 32, "Legacy question")
    assert any(row["kind"] == "evidence" for row in legacy)


def test_fixed_observation_export_is_bounded(history_scope):
    support.observation(DEVICE, "я" * 50000)
    prepared = helpnet_agent.prepare(FIRST, DEVICE, "Inspect recent observations")
    payload = json.loads((Path(prepared["project_root"]) / helpnet_agent.OBSERVATIONS_PATH).read_text(encoding="utf-8"))
    assert payload["partial"] is True
    assert sum(len(item["body"]) for item in payload["events"]) <= 20000


def test_atomic_cache_failure_preserves_old_data_and_releases_claim(history_scope, monkeypatch):
    prepared = helpnet_agent.prepare(FIRST, DEVICE, "First question")
    support.finish_agent_run(FIRST, DEVICE)
    cache = Path(prepared["project_root"]) / helpnet_agent.OBSERVATIONS_PATH
    before = cache.read_bytes()
    def fail_replace(*args):
        raise OSError("fixture: cache target is unavailable")
    monkeypatch.setattr(helpnet_agent.os, "replace", fail_replace)
    with pytest.raises(support.Rejected) as raised:
        helpnet_agent.prepare(SECOND, DEVICE, "Second question")
    assert raised.value.status == 503
    assert cache.read_bytes() == before
    assert not list(cache.parent.glob(".observations-*"))
    assert support.active_agent_runs(DEVICE) == []


def test_bound_next_turn_reuses_real_paired_journal_tools(history_scope):
    from app.application.code_agent import agent_loop
    from app.application.code_agent.run_journal import RunJournal

    first = helpnet_agent.prepare(FIRST, DEVICE, "Read the state file")
    root = Path(first["project_root"])
    (root / "state.txt").write_text("GENUINE-TOOL-RESULT", encoding="utf-8")
    calls = []
    def first_chat(**kwargs):
        calls.append(True)
        if len(calls) == 1:
            return {"message": {"content": "", "tool_calls": [{"id": "real-read", "function": {
                "name": "read_file", "arguments": {"path": "state.txt"}}}]}}
        return {"message": {"content": "Actual read completed", "tool_calls": []}}
    stream = agent_loop.stream_code_agent(
        user_message="Read the state file", project_root=root, session_id=first["session_id"],
        conversation_history=first["conversation_history"], run_id=FIRST, chat_fn=first_chat,
        base_tools=["read_file"], auto_remember=False, permission_mode="bypass",
    )
    events = list(helpnet_agent.track_stream(stream, FIRST, DEVICE))
    assert events[-1]["ok"] is True
    second = helpnet_agent.prepare(SECOND, DEVICE, "What did that file contain?")
    restored = RunJournal.history_for_next_message(
        second["history_run_id"], session_id=second["session_id"], project_root=root,
        conversation_history=second["conversation_history"],
    )
    assert restored is not None
    assert any(row.get("role") == "assistant" and row.get("tool_calls") for row in restored)
    assert any(row.get("role") == "tool" and "GENUINE-TOOL-RESULT" in str(row.get("content")) for row in restored)
    assert not any(row.get("role") == "assistant" and str(row.get("content", "")).startswith("Наблюдение Helpnet")
                   for row in restored)
    model_history = []
    def second_chat(**kwargs):
        model_history.extend(kwargs["messages"])
        return {"message": {"content": "GENUINE-TOOL-RESULT", "tool_calls": []}}
    second_stream = agent_loop.stream_code_agent(
        user_message="What did that file contain?", project_root=root, session_id=second["session_id"],
        conversation_history=second["conversation_history"], history_run_id=second["history_run_id"],
        run_id=SECOND, chat_fn=second_chat, auto_remember=False, permission_mode="bypass",
    )
    second_events = list(helpnet_agent.track_stream(second_stream, SECOND, DEVICE))
    assert second_events[-1]["ok"] is True
    assert any(row.get("role") == "tool" and "GENUINE-TOOL-RESULT" in str(row.get("content")) for row in model_history)


THIRD = "3" * 32
FOURTH = "4" * 32
SERVICE_COMMAND = "'run=0123456789ab'; hostname"


def _answered(run_id, question, answer, *, service=False):
    prepared = helpnet_agent.prepare(run_id, DEVICE, question, service=service)
    support.agent_event(run_id, DEVICE, "assistant", answer)
    support.finish_agent_run(run_id, DEVICE, ok=True)
    return prepared


def test_service_runs_stay_out_of_the_model_window(history_scope):
    # Measured 17-18.11.2026: a PC chat full of operator-script commands taught the model to copy them.
    _answered(FIRST, "Owner complaint", "Owner answer")
    service = _answered(SECOND, SERVICE_COMMAND, "выполнено", service=True)
    assert service["conversation_history"] == [] and service["history_run_id"] is None
    # A resumed service run stays hidden: its new rows are marked too.
    support.resume_agent_run(SECOND, DEVICE)
    support.agent_event(SECOND, DEVICE, "evidence", json.dumps({"tool": "ssh_run_ps", "arguments": {},
                                                                "ok": True, "result": "HN-W11-LAB"}))
    support.agent_event(SECOND, DEVICE, "assistant", "снова выполнено")
    support.finish_agent_run(SECOND, DEVICE, ok=True)
    assert support.latest_agent_run(DEVICE)["run_id"] == SECOND
    third = helpnet_agent.prepare(THIRD, DEVICE, "Next owner question")
    assert third["conversation_history"] == [
        {"role": "user", "content": "Owner complaint"},
        {"role": "assistant", "content": "Owner answer"},
    ]
    assert third["history_run_id"] == FIRST
    # The operator still sees every row of the chat.
    shown = [row["body"] for row in support.history(DEVICE)]
    assert {SERVICE_COMMAND, "выполнено", "снова выполнено"} <= set(shown)


def test_ordinary_runs_leave_the_database_as_a_previous_build_knows_it(history_scope):
    _answered(FIRST, "Owner complaint", "Owner answer")
    _answered(SECOND, "Second complaint", "Second answer")
    with support._connection() as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    assert not tables & {"service_runs", "service_run_events"}
    third = helpnet_agent.prepare(THIRD, DEVICE, "Third complaint")
    assert [row["content"] for row in third["conversation_history"]] == [
        "Owner complaint", "Owner answer", "Second complaint", "Second answer"]
    assert third["history_run_id"] == SECOND
    support.finish_agent_run(THIRD, DEVICE)
    # The first operator-script run adds the tables and leaves the schema version alone.
    _answered(FOURTH, SERVICE_COMMAND, "выполнено", service=True)
    with support._connection() as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    assert {"service_runs", "service_run_events"} <= tables


def test_clean_slate_hides_earlier_turns_and_observations(history_scope):
    _answered(FIRST, "Old task", "Old answer")
    support.observation(DEVICE, '{"fixed_observation":"OLD-SNAPSHOT"}')
    helpnet_agent.prepare(SECOND, DEVICE, "Still running")
    with pytest.raises(support.Rejected) as raised:
        support.fresh_start(DEVICE)
    assert raised.value.status == 409
    support.finish_agent_run(SECOND, DEVICE)
    mark = support.fresh_start(DEVICE)
    assert support.fresh_start(DEVICE) == mark
    support.observation(DEVICE, '{"fixed_observation":"NEW-SNAPSHOT"}')
    third = helpnet_agent.prepare(THIRD, DEVICE, "New task")
    assert third["conversation_history"] == [] and third["history_run_id"] is None
    observations = (Path(third["project_root"]) / helpnet_agent.OBSERVATIONS_PATH).read_text(encoding="utf-8")
    assert "NEW-SNAPSHOT" in observations and "OLD-SNAPSHOT" not in observations
    support.agent_event(THIRD, DEVICE, "assistant", "New answer")
    support.finish_agent_run(THIRD, DEVICE, ok=True)
    fourth = helpnet_agent.prepare(FOURTH, DEVICE, "Follow-up")
    assert fourth["conversation_history"] == [
        {"role": "user", "content": "New task"},
        {"role": "assistant", "content": "New answer"},
    ]
    assert fourth["history_run_id"] == THIRD
    rows = support.history(DEVICE)
    assert [row["kind"] for row in rows].count(support.HISTORY_RESET) == 1
    assert {"Old task", "Old answer", support.HISTORY_RESET_TEXT} <= {row["body"] for row in rows}


def test_service_run_between_turns_keeps_the_real_tool_history(history_scope):
    from app.application.code_agent import agent_loop
    from app.application.code_agent.run_journal import RunJournal

    first = helpnet_agent.prepare(FIRST, DEVICE, "Read the state file")
    root = Path(first["project_root"])
    (root / "state.txt").write_text("GENUINE-TOOL-RESULT", encoding="utf-8")
    calls = []
    def first_chat(**kwargs):
        calls.append(True)
        if len(calls) == 1:
            return {"message": {"content": "", "tool_calls": [{"id": "real-read", "function": {
                "name": "read_file", "arguments": {"path": "state.txt"}}}]}}
        return {"message": {"content": "Actual read completed", "tool_calls": []}}
    stream = agent_loop.stream_code_agent(
        user_message="Read the state file", project_root=root, session_id=first["session_id"],
        conversation_history=first["conversation_history"], run_id=FIRST, chat_fn=first_chat,
        base_tools=["read_file"], auto_remember=False, permission_mode="bypass",
    )
    assert list(helpnet_agent.track_stream(stream, FIRST, DEVICE))[-1]["ok"] is True
    for run_id in (SECOND, THIRD):
        _answered(run_id, SERVICE_COMMAND, "выполнено", service=True)
    fourth = helpnet_agent.prepare(FOURTH, DEVICE, "What did that file contain?")
    assert fourth["history_run_id"] == FIRST
    restored = RunJournal.history_for_next_message(
        fourth["history_run_id"], session_id=fourth["session_id"], project_root=root,
        conversation_history=fourth["conversation_history"], windowed=True,
    )
    assert restored is not None
    assert any(row.get("role") == "tool" and "GENUINE-TOOL-RESULT" in str(row.get("content")) for row in restored)
    assert SERVICE_COMMAND not in json.dumps(restored, ensure_ascii=False)
