"""A file-read action receipt proves reading, never result semantics."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.application.code_agent.run_observations import RunObservations
from app.application.code_agent.taskspec import derive_task_spec
from app.application.code_agent.tools._files import tool_read_file


def observed(task: str) -> RunObservations:
    return RunObservations(task_spec=derive_task_spec(task), durable_state={}, resume=False)


def feed(observations: RunObservations, path: str, output: dict, *, root: Path | None = None) -> None:
    if root is not None:
        observations.before_dispatch("read_file", {"path": path}, root=root)
    observations.complete_result(name="read_file", args={"path": path}, output=output,
        status="ok" if output["ok"] else "error", text=output.get("text", ""), ok=output["ok"],
        state_changed=False, verification="")


def test_successful_canonical_read_confirms_only_the_named_read_action(tmp_path):
    (tmp_path / "source.txt").write_text("total=wrong\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read\n- Total is correct")
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt"))
    assert [item["status"] for item in observations.criteria.items] == ["confirmed", "unconfirmed"]
    assert observations.criteria.items[0]["target"] == "source.txt"
    assert observations.criteria.items[0]["evidence"] == "source.txt"


def test_read_failure_wrong_target_and_raw_success_text_are_not_read_proof(tmp_path):
    (tmp_path / "other.txt").write_text("contents\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read")
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt"))
    feed(observations, "other.txt", tool_read_file(tmp_path, path="other.txt"))
    feed(observations, "source.txt", {"ok": True, "text": "Source is read"})
    assert observations.criteria.items[0]["status"] == "unconfirmed"


def test_a_named_other_file_cannot_borrow_the_goal_target(tmp_path):
    (tmp_path / "source.txt").write_text("contents\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- File other.txt is read")
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt"))
    assert observations.criteria.items[0]["status"] == "unconfirmed"


def test_complete_read_action_stays_unconfirmed_for_a_truncated_range(tmp_path):
    (tmp_path / "source.txt").write_text("a\nb\nc\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt", limit=1))
    assert observations.criteria.items[0]["status"] == "unconfirmed"
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt"))
    assert observations.criteria.items[0]["status"] == "confirmed"


def test_a_tail_read_does_not_prove_a_complete_file_read(tmp_path):
    (tmp_path / "source.txt").write_text("a\nb\nc\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    output = tool_read_file(tmp_path, path="source.txt", offset=2)
    observations.complete_result(name="read_file", args={"path": "source.txt", "offset": 2},
        output=output, status="ok", text=output["text"], ok=True, state_changed=False, verification="")
    assert observations.criteria.items[0]["status"] == "unconfirmed"


@pytest.mark.parametrize("absolute", [False, True])
def test_read_receipt_resolves_the_exact_named_path_against_the_known_root(tmp_path, absolute):
    source = tmp_path / "source.txt"
    source.write_text("contents\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    requested = str(source) if absolute else "source.txt"
    feed(observations, requested, tool_read_file(tmp_path, path=requested), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "confirmed"
    assert observations.criteria.items[0]["bound_target"] == str(source.resolve()).replace("\\", "/").lower()


@pytest.mark.parametrize("location", ["other/source.txt", "../outside/source.txt"])
def test_same_basename_in_a_different_directory_is_not_the_named_read_action(tmp_path, location):
    project = tmp_path / "project"
    project.mkdir()
    other = (project / location).resolve()
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("different contents\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    requested = str(other)
    feed(observations, requested, tool_read_file(tmp_path, path=requested), root=project)
    assert observations.criteria.items[0]["status"] == "unconfirmed"
    assert observations.criteria.items[0]["bound_target"] == ""


def test_a_bound_read_object_does_not_follow_a_later_project_root(tmp_path):
    original = tmp_path / "original"
    changed = tmp_path / "changed"
    for root in (original, changed):
        root.mkdir()
        (root / "source.txt").write_text("contents\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    feed(observations, "source.txt", tool_read_file(original, path="source.txt"), root=original)
    observations.criteria.invalidate_after_mutation()
    feed(observations, "source.txt", tool_read_file(changed, path="source.txt"), root=changed)
    assert observations.criteria.items[0]["status"] == "unconfirmed"
    feed(observations, str(original / "source.txt"),
         tool_read_file(tmp_path, path=str(original / "source.txt")), root=changed)
    assert observations.criteria.items[0]["status"] == "confirmed"


def test_complete_read_requires_delivered_coverage_without_middle_holes(tmp_path):
    (tmp_path / "source.txt").write_text("first\nmiddle\nlast\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt", limit=1), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt", offset=2), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"  # EOF alone cannot cover the middle.
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt", offset=1, limit=1), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "confirmed"


def test_contiguous_cursor_pages_confirm_complete_read_only_after_the_last_page(tmp_path):
    target = tmp_path / "source.txt"
    target.write_text("Я😀" * 15000, encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    cursor = None
    for _ in range(20):
        output = tool_read_file(tmp_path, path=target.name, cursor=cursor)
        feed(observations, target.name, output, root=tmp_path)
        page = output["read_page"]
        assert observations.criteria.items[0]["status"] == ("unconfirmed" if page["has_more"] else "confirmed")
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    else:
        pytest.fail("cursor pages did not finish")


def test_new_file_version_cannot_borrow_old_coverage_or_complete_verdict(tmp_path):
    target = tmp_path / "source.txt"
    target.write_text("old first\nold last\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    feed(observations, target.name, tool_read_file(tmp_path, path=target.name), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "confirmed"
    target.write_text("new first\nnew last\n", encoding="utf-8")
    feed(observations, target.name, tool_read_file(tmp_path, path=target.name, offset=1), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"
    feed(observations, target.name, tool_read_file(tmp_path, path=target.name, limit=1), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "confirmed"


def test_stale_cursor_new_sha_invalidates_only_matching_current_read_receipts(tmp_path):
    target = tmp_path / "source.txt"
    original = "first\nmiddle\nlast\n"
    target.write_text(original, encoding="utf-8")
    (tmp_path / "other.txt").write_text("other\n", encoding="utf-8")
    observations = observed("Read source.txt and other.txt.\nSuccess criteria:\n"
        "- File source.txt is read completely\n"
        "- File other.txt is read completely")
    first = tool_read_file(tmp_path, path=target.name)
    feed(observations, target.name, first, root=tmp_path)
    feed(observations, "other.txt", tool_read_file(tmp_path, path="other.txt"), root=tmp_path)
    # The same real read may also back an already accepted historical receipt.
    observations.criteria.items.insert(1, {**observations.criteria.items[0], "lifecycle": "historical"})
    assert [item["status"] for item in observations.criteria.items] == ["confirmed"] * 3
    assert observations.criteria.items[1]["lifecycle"] == "historical"
    target.write_text("changed\ncontents\n", encoding="utf-8")
    stale = tool_read_file(tmp_path, path=target.name, cursor=f"v1:{first['read_page']['sha256']}:1")
    assert stale["error"] == "stale_read_cursor"
    for rejected in ({**stale, "sha256": first["read_page"]["sha256"]},
                     {**stale, "sha256": "invalid"},
                     {**stale, "touched_path": "other.txt"},
                     {**stale, "error": "read_failed"}):
        feed(observations, target.name, rejected, root=tmp_path)
        assert [item["status"] for item in observations.criteria.items] == ["confirmed"] * 3
    feed(observations, target.name, stale, root=tmp_path)
    assert [item["status"] for item in observations.criteria.items] == ["unconfirmed", "confirmed", "confirmed"]
    # Even returning to the old bytes cannot reuse coverage discarded by the
    # observed version change; a new tail read still leaves a hole.
    target.write_text(original, encoding="utf-8")
    feed(observations, target.name, tool_read_file(tmp_path, path=target.name, offset=2), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"


def test_a_mutation_invalidates_old_read_coverage_even_with_identical_file_bytes(tmp_path):
    (tmp_path / "source.txt").write_text("first\nlast\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt", limit=1), root=tmp_path)
    observations.observe_result(name="write_file", args={"path": "source.txt"}, output={"ok": True, "touched_path": "source.txt"},
        status="ok", text="updated", state_changed=True, root=tmp_path)
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt", offset=1), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"


def test_page_completeness_is_runtime_computed_not_taken_from_a_tool_flag(tmp_path):
    (tmp_path / "source.txt").write_text("first\nlast\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    output = tool_read_file(tmp_path, path="source.txt", limit=1)
    feed(observations, "source.txt", {**output, "_runtime_read_complete": True}, root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"
    forged = {**output, "read_page": {**output["read_page"], "end": -1}, "_runtime_read_complete": True}
    feed(observations, "source.txt", forged, root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"


def test_read_page_cannot_borrow_another_targets_coverage(tmp_path):
    for name in ("source.txt", "other.txt"):
        (tmp_path / name).write_text("first\nlast\n", encoding="utf-8")
    observations = observed("Read source.txt.\nSuccess criteria:\n- Source is read completely")
    feed(observations, "source.txt", tool_read_file(tmp_path, path="source.txt", limit=1), root=tmp_path)
    feed(observations, "source.txt", tool_read_file(tmp_path, path="other.txt", offset=1), root=tmp_path)
    assert observations.criteria.items[0]["status"] == "unconfirmed"


def test_resume_does_not_assume_missing_page_spans_from_old_criteria_reports(tmp_path):
    (tmp_path / "source.txt").write_text("first\nlast\n", encoding="utf-8")
    task = "Read source.txt.\nSuccess criteria:\n- Source is read completely"
    original = observed(task)
    feed(original, "source.txt", tool_read_file(tmp_path, path="source.txt", limit=1), root=tmp_path)
    resumed = RunObservations(task_spec=derive_task_spec(task), durable_state={"criteria": original.criteria.report()}, resume=True)
    feed(resumed, "source.txt", tool_read_file(tmp_path, path="source.txt", offset=1), root=tmp_path)
    assert resumed.criteria.items[0]["status"] == "unconfirmed"
    feed(resumed, "source.txt", tool_read_file(tmp_path, path="source.txt", limit=1), root=tmp_path)
    assert resumed.criteria.items[0]["status"] == "confirmed"


def test_resume_preserves_existing_historical_read_action_receipts(tmp_path):
    target = tmp_path / "source.txt"
    target.write_text("contents\n", encoding="utf-8")
    task = "Read source.txt.\nSuccess criteria:\n- Source is read completely"
    spec = derive_task_spec(task)
    spec.criterion_contracts.setdefault(spec.success_criteria[0], {})["lifecycle"] = "historical"
    original = RunObservations(task_spec=spec, durable_state={}, resume=False)
    first = tool_read_file(tmp_path, path=target.name)
    feed(original, target.name, first, root=tmp_path)
    resumed = RunObservations(task_spec=spec, durable_state={"criteria": original.criteria.report()}, resume=True)
    assert resumed.criteria.items[0]["lifecycle"] == "historical"
    target.write_text("changed\ncontents\n", encoding="utf-8")
    stale = tool_read_file(tmp_path, path=target.name, cursor=f"v1:{first['read_page']['sha256']}:1")
    feed(resumed, target.name, stale, root=tmp_path)
    feed(resumed, target.name, tool_read_file(tmp_path, path=target.name, limit=1), root=tmp_path)
    assert resumed.criteria.items[0]["status"] == "confirmed"


@pytest.mark.parametrize("changed", [False, True])
def test_resume_current_complete_receipt_requires_known_page_coverage(tmp_path, changed):
    target = tmp_path / "source.txt"
    target.write_text("first\nlast\n", encoding="utf-8")
    task = "Read source.txt.\nSuccess criteria:\n- Source is read completely"
    original = observed(task)
    feed(original, target.name, tool_read_file(tmp_path, path=target.name), root=tmp_path)
    resumed = RunObservations(task_spec=derive_task_spec(task), durable_state={"criteria": original.criteria.report()}, resume=True)
    assert resumed.criteria.items[0]["status"] == "confirmed"
    assert resumed.criteria.items[0]["lifecycle"] == "current"
    if changed:
        target.write_text("new first\nnew last\n", encoding="utf-8")
    feed(resumed, target.name, tool_read_file(tmp_path, path=target.name, offset=1), root=tmp_path)
    assert resumed.criteria.items[0]["status"] == "unconfirmed"
    feed(resumed, target.name, tool_read_file(tmp_path, path=target.name, limit=1), root=tmp_path)
    assert resumed.criteria.items[0]["status"] == "confirmed"


def test_resume_stale_cursor_invalidates_current_receipt_with_unknown_coverage(tmp_path):
    target = tmp_path / "source.txt"
    target.write_text("first\nlast\n", encoding="utf-8")
    task = "Read source.txt.\nSuccess criteria:\n- Source is read completely"
    original = observed(task)
    first = tool_read_file(tmp_path, path=target.name)
    feed(original, target.name, first, root=tmp_path)
    resumed = RunObservations(task_spec=derive_task_spec(task), durable_state={"criteria": original.criteria.report()}, resume=True)
    assert resumed.criteria.items[0]["status"] == "confirmed"
    target.write_text("new first\nnew last\n", encoding="utf-8")
    stale = tool_read_file(tmp_path, path=target.name, cursor=f"v1:{first['read_page']['sha256']}:1")
    assert stale["error"] == "stale_read_cursor"
    feed(resumed, target.name, stale, root=tmp_path)
    assert resumed.criteria.items[0]["status"] == "unconfirmed"
