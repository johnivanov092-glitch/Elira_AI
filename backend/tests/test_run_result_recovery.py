from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import code_agent_routes
from app.application.code_agent.loop_helpers import register_session, unregister_session
from app.application.code_agent.run_journal import RunJournal


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(code_agent_routes.helpnet_agent, "require_device", lambda *_a, **_kw: None)
    app = FastAPI()
    app.include_router(code_agent_routes.router)
    return TestClient(app)


def _result(client, run_id, *, session_id="chat-a", attempt=0):
    return client.get(f"/api/code-agent/runs/{run_id}/result", params={"session_id": session_id, "attempt": attempt})


def _event(frame):
    return json.loads(frame.removeprefix("data: "))


def _journal_stream(run_id, answer, done, *, resume=False):
    journal = RunJournal.load(run_id) if resume else RunJournal(run_id)
    if resume:
        journal.resume()
    else:
        journal.start({"session_id": "chat-a", "user_message": "hello"}, {})
    finished = False
    try:
        for event in [
            {"type": "run_resumed" if resume else "run_started", "run_id": run_id},
            answer,
            done,
        ]:
            journal.append_event(event)
            finished = event["type"] == "done"
            yield event
    finally:
        journal.finish(interrupted=not finished)


def test_disconnect_after_accepted_answer_recovers_full_answer_and_exact_done(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    run_id = "recovery-result"
    answer = {"type": "final_response", "run_id": run_id, "text": "answer " * 7000,
              "step": 1, "source_status": "matched", "citations": [{"source_id": "src-a"}]}
    done = {"type": "done", "run_id": run_id, "ok": True, "steps": 1,
            "stop_reason": "answer", "error": None, "completion_status": "partial",
            "resumable": True, "next_milestone": "verify result"}
    stream = code_agent_routes._recoverable_sse(
        _journal_stream(run_id, answer, done), run_id=run_id, session_id="chat-a", attempt=0,
    )
    assert _event(next(stream))["type"] == "run_started"
    assert _result(client, run_id).json() == {"status": "pending"}
    assert _event(next(stream)) == answer
    stream.close()  # No client ever receives done.

    assert _result(client, run_id).json() == {"status": "terminal", "final_response": answer, "done": done}
    assert _result(client, run_id, session_id="chat-b").status_code == 403


def test_manual_resume_without_new_result_cannot_reuse_previous_terminal(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    run_id = "resume-result"
    answer = {"type": "final_response", "run_id": run_id, "text": "old answer", "step": 1}
    done = {"type": "done", "run_id": run_id, "ok": True, "steps": 1,
            "stop_reason": "answer", "error": None, "resumable": True}
    list(code_agent_routes._recoverable_sse(
        _journal_stream(run_id, answer, done), run_id=run_id, session_id="chat-a", attempt=0,
    ))
    stream = code_agent_routes._recoverable_sse(
        _journal_stream(run_id, answer, done, resume=True), run_id=run_id, session_id="chat-a", attempt=1,
    )
    assert _event(next(stream)) == {"type": "run_resumed", "run_id": run_id, "attempt": 1}
    assert _result(client, run_id, attempt=1).json() == {"status": "pending"}
    stream.close()  # Genuine early disconnect: journal is resumable.

    assert _result(client, run_id, attempt=1).json() == {"status": "interrupted"}
    assert _result(client, run_id, attempt=0).json() == {"status": "interrupted"}
    assert RunJournal.load(run_id).state["resumable"] is True


def test_missing_journal_is_pending_only_for_its_queued_chat(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    run_id = "queued-result"
    assert _result(client, run_id).status_code == 404
    token = register_session(run_id, session_id="chat-a")
    try:
        assert _result(client, run_id).json() == {"status": "pending"}
        assert _result(client, run_id, session_id="chat-b").status_code == 404
    finally:
        unregister_session(run_id, token)
