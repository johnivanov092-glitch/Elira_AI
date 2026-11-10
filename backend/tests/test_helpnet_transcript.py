"""Read-only, device-owned projections of real journals; no model or SSH calls."""
import json

import pytest

from app.application.code_agent.run_journal import RunJournal
from app.application.it_ops import helpnet_agent
from app.infrastructure.it_ops import support
from test_helpnet_agent import devices, DEVICE, OTHER
from test_helpnet_support import call


def saved_run(run_id, device=DEVICE, question="same", answer="same answer"):
    prepared = helpnet_agent.prepare(run_id, device, question)
    journal = RunJournal(run_id)
    journal.state_path.write_text(json.dumps({"run_id": run_id, "request": prepared, "resumable": False}), encoding="utf-8")
    journal.append_external_event({"type": "delta", "step": 1, "text": "draft"})
    journal.append_external_event({"type": "reasoning_delta", "step": 1, "text": "PRIVATE REASONING"})
    journal.append_external_event({"type": "usage", "step": 1, "prompt_tokens": 40, "completion_tokens": 3,
                                   "cached_prompt_tokens": 20, "total_tokens": 43, "tokens_per_second": 4.5, "ttft_ms": 800})
    final = {"type": "final_response", "step": 1, "text": answer}
    journal.append_external_event(final)
    helpnet_agent.record_event(run_id, device, final)
    done = {"type": "done", "ok": True, "steps": 1, "stop_reason": "answer"}
    journal.append_external_event(done)
    helpnet_agent.record_event(run_id, device, done)
    return journal


def test_repeated_prompts_and_answers_use_exact_event_ids(devices):
    saved_run("1" * 32)
    saved_run("2" * 32)
    response = call(devices, "GET", f"/api/helpnet/devices/{DEVICE}/transcript")
    assert response.status_code == 200, response.text
    projection = response.json()
    assert projection["device"] == DEVICE
    one, two = projection["runs"]
    assert len(one["event_ids"]) == len(two["event_ids"]) == 2
    assert not set(one["event_ids"]).intersection(two["event_ids"])
    assert one["available"] and two["available"]
    assert "PRIVATE REASONING" not in response.text
    assert next(event for event in one["events"] if event["type"] == "usage")["ttft_ms"] == 800


def test_scope_cannot_read_other_device_or_foreign_context(devices):
    journal = saved_run("3" * 32, OTHER)
    assert call(devices, "GET", f"/api/helpnet/devices/{DEVICE}/transcript").json()["runs"] == []
    state = json.loads(journal.state_path.read_text())
    state["request"]["project_root"] = str(journal.run_dir)
    journal.state_path.write_text(json.dumps(state), encoding="utf-8")
    assert call(devices, "GET", f"/api/helpnet/devices/{OTHER}/transcript").status_code == 403


def test_legacy_or_incomplete_journal_does_not_invent_metrics_or_links(devices):
    saved_run("4" * 32)
    journal = saved_run("5" * 32)
    journal.events_path.write_text('{"type":', encoding="utf-8")
    projection = helpnet_agent.transcript(DEVICE)
    assert projection["runs"][-1]["events"] == []
    assert projection["runs"][-1]["event_ids"] == []
    assert projection["runs"][-1]["available"] is False
    assert len([event for event in projection["events"] if event["kind"] == "assistant"]) == 2


def test_legacy_valid_events_without_metadata_never_guess_equal_body(devices):
    journal = saved_run("6" * 32)
    lines = [json.loads(line) for line in journal.events_path.read_text().splitlines()]
    journal.events_path.write_text("\n".join(json.dumps(event) for event in lines if event["type"] != "helpnet_history"), encoding="utf-8")
    assert helpnet_agent.transcript(DEVICE)["runs"][0]["event_ids"] == []


def test_history_link_to_another_pc_is_rejected(devices):
    saved_run("7" * 32, OTHER)
    journal = saved_run("8" * 32)
    foreign = next(event for event in support.history(OTHER) if event["kind"] == "user")
    journal.append_external_event({"type": "helpnet_history", "event_id": foreign["id"], "kind": "user"})
    with pytest.raises(support.Rejected):
        helpnet_agent.transcript(DEVICE)


def test_projection_does_not_modify_existing_storage(devices):
    journal = saved_run("9" * 32)
    before = {path: path.read_bytes() for path in journal.run_dir.iterdir() if path.is_file()}
    events = support.history(DEVICE)
    assert helpnet_agent.transcript(DEVICE)["runs"][0]["available"]
    assert before == {path: path.read_bytes() for path in before}
    assert support.history(DEVICE) == events


def test_history_link_cannot_be_reused_by_another_root_on_same_pc(devices):
    saved_run("a" * 32)
    journal = saved_run("b" * 32)
    old = next(event for event in support.history(DEVICE) if event["kind"] == "user")
    journal.append_external_event({"type": "helpnet_history", "event_id": old["id"], "kind": "user"})
    with pytest.raises(support.Rejected):
        helpnet_agent.transcript(DEVICE)


@pytest.mark.parametrize("saved_request", [[1], "malformed", {"project_root": ["wrong"]}])
def test_malformed_request_is_unavailable_not_server_error(devices, saved_request):
    journal = saved_run("c" * 32)
    journal.state_path.write_text(json.dumps({"run_id": "c" * 32, "request": saved_request}), encoding="utf-8")
    result = call(devices, "GET", f"/api/helpnet/devices/{DEVICE}/transcript")
    assert result.status_code == 200
    assert result.json()["runs"][0]["available"] is False


@pytest.mark.parametrize("event_id", [[], {}, True, "1", -1])
def test_malformed_history_id_is_unavailable_not_server_error(devices, event_id):
    journal = saved_run("d" * 32)
    journal.append_external_event({"type": "helpnet_history", "event_id": event_id, "kind": "user"})
    result = call(devices, "GET", f"/api/helpnet/devices/{DEVICE}/transcript")
    assert result.status_code == 200
    assert result.json()["runs"][0]["available"] is False


def test_history_remains_readable_after_revoke_without_live_target(devices, monkeypatch):
    saved_run("e" * 32)
    support.revoke(DEVICE)
    monkeypatch.setattr(support, "target", lambda *a, **k: pytest.fail("history attempted live target lookup"))
    result = call(devices, "GET", f"/api/helpnet/devices/{DEVICE}/transcript")
    assert result.status_code == 200
    assert result.json()["runs"][0]["available"]
    assert any(event["kind"] == "revoked" for event in result.json()["events"])


def test_failed_history_append_releases_pending_pc_request(devices, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("disk unavailable")
    monkeypatch.setattr(helpnet_agent, "_history_link", fail)
    with pytest.raises(support.Rejected):
        helpnet_agent.prepare("f" * 32, DEVICE, "question")
    assert support.latest_agent_run(DEVICE)["finished"] is not None


def test_live_final_committed_after_initial_history_read_is_reconciled_by_id(devices, monkeypatch):
    saved_run("1a" * 16)
    history = support.history(DEVICE)
    read = support.history
    calls = []
    def stale_once(device):
        calls.append(device)
        return history[:-1] if len(calls) == 1 else read(device)
    monkeypatch.setattr(support, "history", stale_once)
    result = helpnet_agent.transcript(DEVICE)
    assert len(calls) == 2
    assert result["events"] == history
    assert result["runs"][0]["event_ids"][-1] == history[-1]["id"]


def test_root_metadata_query_is_bounded_and_excludes_other_device(devices):
    support.bind_agent_run("2b" * 16, OTHER, "other")
    for number in range(52):
        run_id = f"{number:032x}"
        support.bind_agent_run(run_id, DEVICE, f"question {number}")
        support.finish_agent_run(run_id, DEVICE)
    rows = support.agent_history(DEVICE)
    assert len(rows) == 50
    assert all(row["device"] == DEVICE for row in rows)
    assert [row["question"] for row in rows] == [f"question {number}" for number in range(2, 52)]


@pytest.mark.parametrize("runs_per_timestamp", [3, 52])
def test_root_metadata_timestamp_collisions_preserve_insertion_order(devices, monkeypatch, runs_per_timestamp):
    # Windows wall-clock resolution can assign the same started value to
    # successive runs. IDs are deliberately opposite to insertion order.
    stamp = support.time.time()
    clock = [stamp]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    support.bind_agent_run("2b" * 16, OTHER, "other")
    for number in range(52):
        clock[0] = stamp + number // runs_per_timestamp
        run_id = f"{52 - number:032x}"
        support.bind_agent_run(run_id, DEVICE, f"question {number}")
        support.finish_agent_run(run_id, DEVICE)
    rows = support.agent_history(DEVICE)
    assert len(rows) == 50
    assert all(row["device"] == DEVICE for row in rows)
    assert [row["question"] for row in rows] == [f"question {number}" for number in range(2, 52)]
    assert support.latest_agent_run(DEVICE)["run_id"] == rows[-1]["run_id"] == f"{1:032x}"
