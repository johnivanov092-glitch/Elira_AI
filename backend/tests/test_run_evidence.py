from __future__ import annotations

import hashlib
from pathlib import Path
import os
import shlex
import subprocess
import sys

import pytest

from app.application.code_agent.run_evidence import EvidenceKind, RunEvidence
from app.application.code_agent.taskspec import CriteriaTracker, TaskSpec, requirement_id


def test_named_pytest_checks_bind_current_native_results_to_exact_requirements(monkeypatch):
    pause = "Пауза останавливает планету, проверка pytest `checks/test_orbit.py::test_pause[360]`"
    catalog = "Поиск и фильтр каталога работают вместе"
    evidence = RunEvidence(task_spec=TaskSpec(goal="Проверить сайт", success_criteria=[pause, catalog]))
    monkeypatch.setattr(evidence, "_checks_since_ms", 100)
    tracker = evidence.criteria
    catalog_tag = tracker.items[1]["requirement_id"].removeprefix("req-")
    pause_id = "checks/test_orbit.py::test_pause[360]"
    catalog_id = f"checks/test_orbit.py::test_elira_requirement_{catalog_tag}"

    observation = {"test_exit_code": 1, "test_exit_source": "runner", "test_pid": 23,
                   "test_progress": {"pytest_cases": [
                       {"pid": 23, "name": pause_id, "status": "failed", "phase": "call",
                        "started_at_ms": 101, "message": "планета продолжает движение"},
                       {"pid": 23, "name": catalog_id, "status": "passed", "started_at_ms": 102},
                       {"pid": 99, "name": pause_id, "status": "passed", "started_at_ms": 103},
                   ]}}
    assert evidence.record_criterion_check("run_bash", {"command": "pytest"}, observation, "", False)
    assert tracker.completion_status() == "failed"
    assert [row["status"] for row in tracker.report()] == ["failed", "confirmed"]
    assert tracker.report()[0]["evidence"].endswith("планета продолжает движение")

    evidence.invalidate_checks()
    assert not evidence.record_criterion_check("run_bash", {"command": "pytest"}, observation, "", False)
    assert tracker.completion_status() == "unverified"


def test_named_pytest_check_ignores_unrelated_case_stdout_and_incomplete_runner(monkeypatch):
    criterion = "Пауза работает, проверка pytest `checks/test_orbit.py::test_pause`"
    evidence = RunEvidence(task_spec=TaskSpec(goal="Проверить сайт", success_criteria=[criterion]))
    monkeypatch.setattr(evidence, "_checks_since_ms", 100)
    args = {"command": "pytest checks/test_orbit.py::test_pause"}
    text = "checks/test_orbit.py::test_pause PASSED"
    assert not evidence.record_criterion_check("run_bash", args, {"exit_code": 0}, text, True)

    case = {"pid": 23, "name": "other/test_orbit.py::test_pause", "status": "passed", "started_at_ms": 101}
    output = {"test_exit_code": 0, "test_exit_source": "runner", "test_pid": 23,
              "test_progress": {"pytest_cases": [case]}}
    assert not evidence.record_criterion_check("run_bash", args, output, text, True)
    case["name"] = "checks/test_orbit.py::test_pause"
    for incomplete in ({"test_exit_code": 2}, {"test_exit_source": "unverified"},
                       {"test_progress": {"pytest_cases": [case], "pytest_cases_truncated": True}}):
        assert not evidence.record_criterion_check("run_bash", args, {**output, **incomplete}, text, False)
    case["status"] = "skipped"
    assert not evidence.record_criterion_check("run_bash", args, output, text, True)
    assert evidence.criteria.completion_status() == "unverified"


@pytest.mark.parametrize(("remaining_case", "exit_code", "expected"), [
    ({"status": "passed"}, 1, "confirmed"),  # pytest may fail outside the bound module
    ({"status": "failed", "phase": "call", "message": "Неверный размер"}, 1, "failed"),
    ({"status": "failed", "phase": "setup"}, 1, "unverified"),
    ({"status": "skipped"}, 0, "unverified"),
    ({"status": "passed", "started_at_ms": 99}, 0, "unverified"),
])
def test_tagged_pytest_module_requires_current_cases_from_the_same_file(
    monkeypatch, remaining_case, exit_code, expected,
):
    evidence = RunEvidence(task_spec=TaskSpec(goal="Проверить", success_criteria=["Импортирует TIFF"]))
    monkeypatch.setattr(evidence, "_checks_since_ms", 100)
    tag = evidence.criteria.items[0]["requirement_id"].removeprefix("req-")
    module = f"tests/test_elira_requirement_{tag}.py"
    failing_nodeid = f"{module}::TestTiffImport::test_bigtiff"
    output = {
        "test_exit_code": exit_code, "test_exit_source": "windows_process", "test_pid": 23,
        "test_progress": {"pytest_collection": {"23": {"selected": 3, "filtered": False}}, "pytest_cases": [
            {"pid": 23, "name": f"{module}::TestTiffImport::test_tiff", "status": "passed", "started_at_ms": 101},
            {"pid": 23, "name": failing_nodeid.replace("/", "\\"), "started_at_ms": 102, **remaining_case},
            {"pid": 23, "name": "tests/test_unrelated.py::test_fn", "status": "failed", "started_at_ms": 103},
        ]},
    }
    evidence.record_criterion_check("run_bash", {"command": "python -m pytest"}, output, "", exit_code == 0)
    assert evidence.criteria.completion_status() == expected
    assert evidence.has_current_passing_verification == (expected == "confirmed")
    if expected == "failed":
        assert evidence.criteria.report()[0]["evidence"] == f"{failing_nodeid} — Неверный размер"


def test_ambiguous_tagged_pytest_modules_revoke_prior_confirmation(monkeypatch):
    evidence = RunEvidence(task_spec=TaskSpec(goal="Проверить", success_criteria=["Импортирует TIFF"]))
    monkeypatch.setattr(evidence, "_checks_since_ms", 100)
    tag = evidence.criteria.items[0]["requirement_id"].removeprefix("req-")
    module = f"test_elira_requirement_{tag}.py"
    first = {"pid": 23, "name": f"tests/{module}::test_read", "status": "passed", "started_at_ms": 101}
    output = {"test_exit_code": 0, "test_exit_source": "runner", "test_pid": 23,
              "test_progress": {"pytest_cases": [first], "pytest_collection": {"23": {
                  "selected": 1, "filtered": False,
              }}}}
    assert evidence.record_criterion_check("run_bash", {}, output, "", True)
    assert evidence.has_current_passing_verification

    output["test_progress"]["pytest_cases"].append({**first, "name": f"copied/{module}::test_read"})
    assert evidence.record_criterion_check("run_bash", {}, output, "", True)
    assert evidence.criteria.completion_status() == "unverified"
    assert not evidence.has_current_passing_verification


def test_file_tag_requires_collection_metadata_for_correct_runner(monkeypatch):
    evidence = RunEvidence(task_spec=TaskSpec(goal="Проверить", success_criteria=["Импортирует TIFF"]))
    monkeypatch.setattr(evidence, "_checks_since_ms", 100)
    tag = evidence.criteria.items[0]["requirement_id"].removeprefix("req-")
    case = {"pid": 23, "name": f"tests/test_elira_requirement_{tag}.py::test_read",
            "status": "passed", "started_at_ms": 101}
    output = {"test_exit_code": 0, "test_exit_source": "runner", "test_pid": 23,
              "test_progress": {"pytest_cases": [case], "pytest_collection": {"99": {
                  "selected": 1, "filtered": False,
              }}}}
    assert not evidence.record_criterion_check("run_bash", {}, output, "", True)
    assert not evidence.has_current_passing_verification
    assert evidence.criteria.completion_status() == "unverified"


def test_pytest_explicit_parameter_binding_takes_precedence_over_module_tag(monkeypatch):
    nodeid = "checks/test_import.py::test_read[big::le]"
    criterion = f"Импортирует TIFF, проверка pytest `{nodeid}`"
    evidence = RunEvidence(task_spec=TaskSpec(goal="Проверить", success_criteria=[criterion]))
    monkeypatch.setattr(evidence, "_checks_since_ms", 100)
    tag = evidence.criteria.items[0]["requirement_id"].removeprefix("req-")
    same_tag = f"tests/test_elira_requirement_{tag}.py::test_other"
    output = {"test_exit_code": 1, "test_exit_source": "runner", "test_pid": 23,
              "test_progress": {"pytest_cases": [
                  {"pid": 23, "name": nodeid, "status": "passed", "started_at_ms": 101},
                  {"pid": 23, "name": same_tag, "status": "failed", "phase": "call", "started_at_ms": 102},
              ]}}
    assert evidence.record_criterion_check("run_server", {}, output, "", False)
    assert evidence.criteria.completion_status() == "confirmed"


def test_gui_criterion_requires_matching_observation_in_the_bound_pytest_case(monkeypatch):
    criterion = "GUI `Сохранить` → `Готово`"
    spec = TaskSpec(goal="Проверить интерфейс", success_criteria=[criterion])
    evidence = RunEvidence(task_spec=spec)
    monkeypatch.setattr(evidence, "_checks_since_ms", 100)
    tag = evidence.criteria.items[0]["requirement_id"].removeprefix("req-")
    proof = {"action": "Сохранить", "result_kind": "text", "result": "Готово"}
    case = {"pid": 23, "name": f"tests/test_gui.py::test_elira_requirement_{tag}",
            "status": "passed", "started_at_ms": 101}
    unrelated = {**case, "name": "tests/test_gui.py::test_unrelated", "gui_actions": [proof]}
    output = {"test_exit_code": 0, "test_exit_source": "runner", "test_pid": 23,
              "test_progress": {"pytest_cases": [case, unrelated]}}
    text = "GUI Сохранить → Готово"
    assert not evidence.record_criterion_check("run_bash", {"command": "pytest"}, output, text, True)
    assert evidence.criteria.completion_status() == "unverified"

    for wrong in ({**proof, "action": "Открыть"}, {**proof, "result": "Не готово"},
                  {**proof, "result_kind": "canvas", "result": "canvas"}):
        case["gui_actions"] = [wrong]
        assert not evidence.record_criterion_check("run_bash", {}, output, text, True)
    case["gui_actions"] = [proof]
    assert evidence.record_criterion_check("run_server", {}, output, "", True)
    row = evidence.criteria.report()[0]
    assert row["status"] == "confirmed" and "GUI «Сохранить» → Готово" in row["evidence"]

    # A report from the older, name-only proof cannot survive a restore.
    tracker = CriteriaTracker.from_spec(spec)
    tracker.restore_report([{k: v for k, v in row.items() if not k.startswith("proof_")}])
    assert tracker.completion_status() == "unverified"
    tracker.restore_report([row])
    assert tracker.completion_status() == "confirmed"
    evidence.invalidate_checks()
    assert not evidence.record_criterion_check("run_server", {}, output, "", True)
    assert evidence.criteria.completion_status() == "unverified"


def test_regression_uses_same_native_test_and_changed_exact_source_across_resume(tmp_path):
    from app.application.code_agent.run_observations import RunObservations
    from app.application.code_agent.tools._run import tool_run_bash

    target = tmp_path / "formatter.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    criterion = "Регрессия `formatter.py`: форматтер возвращает правильный результат"
    spec = TaskSpec(goal="Исправить форматтер", success_criteria=[criterion])
    tag = requirement_id(criterion).removeprefix("req-")
    test_file = tmp_path / f"test_elira_requirement_{tag}.py"
    test_file.write_text("from formatter import VALUE\n\ndef test_value():\n    assert VALUE == 200\n",
                         encoding="utf-8")
    command_args = [sys.executable, "-B", "-m", "pytest", "-q", test_file.name]
    args = {"command": subprocess.list2cmdline(command_args) if os.name == "nt" else shlex.join(command_args)}

    def run(observations, exit_code):
        observations.before_dispatch("run_bash", args, root=tmp_path)
        result = tool_run_bash(tmp_path, **args)
        assert result["test_exit_code"] == exit_code, result["text"]
        status = "ok" if exit_code == 0 else "error"
        observations.observe_result(name="run_bash", args=args, output=result, status=status,
                                    text=result["text"], state_changed=False, root=tmp_path)
        observations.complete_result(name="run_bash", args=args, output=result, status=status,
                                     text=result["text"], ok=exit_code == 0, state_changed=False, verification="")
        return observations.outcome.completion(observations.evidence)["completion_status"]

    observations = RunObservations(task_spec=spec, durable_state={}, resume=False, project_root=tmp_path)
    assert run(observations, 1) == "failed"
    snapshot = observations.evidence.verification_snapshot()
    assert len(snapshot["regressions"]) == 1
    target.write_text("VALUE = 200\n", encoding="utf-8")
    resumed = RunObservations(task_spec=spec, durable_state={"verification_proofs": snapshot},
                              resume=True, project_root=tmp_path)
    assert run(resumed, 0) == "confirmed"
    target.write_text("VALUE = 300\n", encoding="utf-8")
    assert resumed.outcome.completion(resumed.evidence)["completion_status"] == "unverified"


def _record(
    evidence: RunEvidence,
    tool: str,
    *,
    args: dict | None = None,
    status: str = "ok",
    output: dict | None = None,
    text: str = "",
    state_changed: bool = False,
) -> None:
    evidence.record_tool_result(
        tool_name=tool,
        arguments=args or {},
        execution_status=status,
        output=output or {},
        text_result=text,
        state_changed=state_changed,
    )


def _verification(target: Path, status: str = "passed") -> dict:
    return {
        "kind": "command_check", "status": status, "command": "python check.py",
        "targets": [{"path": str(target), "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}],
        "checks": [{"name": "expected rows", "passed": status == "passed"}],
        "report_path": str(target.with_suffix(".report.json")), "report_sha256": "a" * 64,
    }


def test_non_verifier_shell_command_does_not_create_verification_receipt() -> None:
    evidence = RunEvidence()
    _record(
        evidence,
        "run_bash",
        args={"command": "mkdir test"},
        output={"exit_code": 0},
        text="exit=0",
    )
    assert not evidence.has_current_verification
    assert not evidence.has_current_passing_verification


@pytest.mark.parametrize("tool,args", [
    ("run_bash", {"command": "python check.py"}),
    ("run_bash", {"command": "npm test"}),
    ("run_server", {"action": "start", "command": "python app.py"}),
    ("run_server", {"action": "logs", "pid": 1234}),
    ("sandbox_run", {"code": "print(False)"}),
    ("ssh_run", {"command": "echo ok"}),
])
def test_process_success_is_not_semantic_verification(tool: str, args: dict) -> None:
    evidence = RunEvidence()
    _record(evidence, tool, args=args,
            output={"ok": True, "exit_code": 0, "verifier": True}, text="False\nERROR is a label")
    assert not evidence.has_current_verification


def test_typed_ssh_verdict_survives_and_failed_verdict_revokes_it() -> None:
    evidence = RunEvidence()
    _record(evidence, "ssh_read", args={"path": "result.txt"},
            output={"ok": True, "verifier": True, "evidence": "Observed page title"})
    assert evidence.has_current_passing_verification
    _record(evidence, "ssh_read", args={"path": "result.txt"}, status="error",
            output={"ok": False, "verifier": True, "evidence": "Interaction did not complete"})
    assert evidence.has_current_verification
    assert not evidence.has_current_passing_verification


@pytest.mark.parametrize("patch", [{"checks": []}, {"targets": []}, {"kind": "process_exit"},
                                   {"report_sha256": ""},
                                   {"checks": [{"name": "printed check", "passed": "True"}]}])
def test_incomplete_or_stringified_verification_is_not_a_pass(tmp_path: Path, patch: dict) -> None:
    target = tmp_path / "output.csv"
    target.write_bytes(b"a,b\n")
    evidence = RunEvidence()
    _record(evidence, "runtime_control", args={"operation": "result_verify"},
            output={"ok": True, "verification": {**_verification(target), **patch}})
    assert not evidence.has_current_passing_verification


def test_ssh_requires_executed_observation_and_postcheck_after_change() -> None:
    evidence = RunEvidence()

    _record(
        evidence,
        "ssh_read",
        args={"host": "ai-server", "path": "/etc/app.conf"},
        status="blocked",
        output={"ok": False, "error": "approval_rejected"},
    )
    assert not evidence.receipts_of_kind(EvidenceKind.OBSERVATION)

    _record(
        evidence,
        "ssh_read",
        args={"host": "ai-server", "path": "/etc/app.conf"},
        text="setting=true",
    )

    _record(
        evidence,
        "ssh_write",
        args={"host": "ai-server", "path": "/etc/app.conf"},
        output={"ok": True, "touched_path": "/etc/app.conf"},
        state_changed=True,
    )
    assert evidence.has_mutations
    assert not evidence.has_current_verification

    _record(
        evidence,
        "ssh_read",
        args={"host": "ai-server", "path": "/etc/app.conf"},
        output={"ok": True, "verifier": True},
        text="setting=true",
    )
    assert evidence.has_current_passing_verification


def test_retired_transcription_result_is_not_a_download_artifact() -> None:
    output = {
        "ok": True, "operation": "transcribe", "execution_target": "local_gpu",
        "resource": {"resource_id": "transcript-id", "kind": "document", "content_type": "text/plain", "size": 50000},
        "download_name": "transcript.txt", "download_url": "/api/skills/download/transcript.txt",
        "size": 50000, "sha256": "a" * 64,
    }
    evidence = RunEvidence()
    _record(evidence, "resource_process", args={"operation": "transcribe"}, output=output)
    assert not evidence.receipts_of_kind(EvidenceKind.ARTIFACT)

    for patch in ({"ok": False}, {"sha256": ""}, {"resource": {}}, {"execution_target": "server_cpu"}):
        invalid = RunEvidence()
        _record(invalid, "resource_process", args={"operation": "transcribe"}, output={**output, **patch})
        assert not invalid.receipts_of_kind(EvidenceKind.ARTIFACT)


def test_skill_transcript_published_as_an_ordinary_file_is_an_artifact() -> None:
    evidence = RunEvidence()
    _record(evidence, "resource_publish", output={
        "ok": True, "project_path": "transcript.txt",
        "download_name": "transcript.txt", "download_url": "/api/skills/download/transcript.txt",
        "sha256": "a" * 64,
    })
    receipts = evidence.receipts_of_kind(EvidenceKind.ARTIFACT)
    assert len(receipts) == 1
    assert receipts[0].target == "transcript.txt"
    assert receipts[0].sha256 == "a" * 64


def test_document_qa_receipt_must_match_published_artifact_hash() -> None:
    evidence = RunEvidence()

    _record(
        evidence,
        "resource_publish",
        output={
            "ok": True,
            "download_name": "proposal.docx",
            "download_url": "/api/skills/download/proposal.docx",
            "sha256": "a" * 64,
            "document_qa": {
                "status": "passed",
                "sha256": "b" * 64,
                "page_count": 1,
                "expected_page_count": 1,
                "renderer": "microsoft_word",
                "vision_status": "passed",
                "issues": [],
            },
        },
    )
    assert evidence.has_verified_document_artifacts is False

    matching = RunEvidence()
    _record(
        matching,
        "resource_publish",
        output={
            "ok": True,
            "download_name": "proposal.docx",
            "download_url": "/api/skills/download/proposal.docx",
            "sha256": "c" * 64,
            "document_qa": {
                "status": "passed",
                "sha256": "c" * 64,
                "page_count": 1,
                "expected_page_count": 1,
                "renderer": "microsoft_word",
                "vision_status": "passed",
                "issues": [],
            },
        },
    )
    assert matching.has_verified_document_artifacts is True


def test_skill_document_publication_qa_and_artifact_share_the_mutation_epoch() -> None:
    evidence = RunEvidence()
    digest = "f" * 64

    _record(
        evidence,
        "resource_publish",
        output={
            "ok": True,
            "download_name": "proposal.pdf",
            "download_url": "/api/skills/download/proposal.pdf",
            "sha256": digest,
            "touched_path": "generated/proposal.pdf",
            "document_qa": {
                "status": "passed",
                "target": "proposal.pdf",
                "sha256": digest,
            },
        },
        state_changed=True,
    )

    qa = evidence.receipts_of_kind(EvidenceKind.DOCUMENT_QA)[0]
    artifact = evidence.receipts_of_kind(EvidenceKind.ARTIFACT)[0]
    assert qa.project_epoch == artifact.project_epoch == evidence.project_epoch == 1
    assert evidence.has_verified_document_artifacts is True


def test_failed_document_qa_blocks_model_claim_without_artifact() -> None:
    evidence = RunEvidence()
    _record(
        evidence,
        "resource_publish",
        output={
            "ok": False,
            "project_path": "proposal.docx",
            "document_qa": {
                "status": "failed",
                "sha256": "d" * 64,
                "issues": [{"code": "layout_issue", "message": "Сломан заголовок."}],
            },
            "verifier": True,
        },
    )

    assert evidence.has_unverified_document_qa_claim("Оба КП проверены, QA passed")
    assert evidence.document_qa_backstop().startswith("Документ не опубликован")


def test_failed_document_qa_is_recorded_when_executor_status_is_error() -> None:
    evidence = RunEvidence()
    _record(
        evidence,
        "resource_publish",
        status="error",
        output={
            "ok": False,
            "document_qa": {
                "status": "failed",
                "sha256": "e" * 64,
                "target": "second.docx",
                "issues": [],
            },
        },
    )

    receipts = evidence.receipts_of_kind(EvidenceKind.DOCUMENT_QA)
    assert len(receipts) == 1
    assert receipts[0].target == "second.docx"
    assert receipts[0].passed is False


def test_web_search_is_discovery_not_external_source_evidence() -> None:
    evidence = RunEvidence()

    _record(evidence, "web_search", text="search snippets")
    assert not evidence.has_external_source

    _record(
        evidence,
        "playwright__browser_snapshot",
        status="error",
        output={"ok": False},
        text="fetch failed",
    )
    assert not evidence.has_external_source

    _record(evidence, "playwright__browser_snapshot", text="full source contents")
    assert evidence.has_external_source
    assert evidence.requires_external_source(
        "Проверь в интернете, кто основал компанию",
        "Компания основана Иваном.",
    )


def test_current_state_questions_require_external_source() -> None:
    evidence = RunEvidence()

    assert evidence.requires_external_source(
        "Что сейчас с Афганистаном?",
        "Талибы находятся у власти три года.",
    )
    assert evidence.requires_external_source(
        "Как обстоят дела на данный момент?",
        "Ситуация стабильна.",
    )
    assert evidence.requires_external_source(
        "Search the web and verify who founded Poolside AI.",
        "It was founded by two people.",
    )
    assert not evidence.requires_external_source(
        "Что сейчас с сервером?",
        "Load average равен 0.2 по результату ssh_run.",
    )


def test_niche_game_and_film_facts_require_external_source() -> None:
    evidence = RunEvidence()

    assert evidence.requires_external_source(
        "В Паньгу Проклятие души скил, какую руну посоветуешь поставить в умение. "
        "Игра Perfect World RU",
        "Поставь зелёную руну: она даёт +30%.",
    )
    assert evidence.requires_external_source(
        "Расскажи, что это за фильм и что за ситуация в «Четвёртом виде»",
        "Архивные записи настоящие.",
    )
    assert evidence.requires_external_source(
        "А настоящая доктор Эбигейл Тайлер существовала?",
        "Да, это реальный человек.",
    )


def test_crm_criterion_verdict_is_invalidated_after_later_mutation() -> None:
    criteria = CriteriaTracker.from_spec(TaskSpec(success_criteria=[
        "production build проходит",
    ]))
    changed = criteria.record(
        tool_name="run_bash",
        args={"command": "npm run build"},
        ok=True,
        evidence="exit=0",
        meta={"exit_code": 0},
    )
    assert changed
    assert criteria.completion_status() == "confirmed"

    assert criteria.invalidate_after_mutation() == 1
    assert criteria.completion_status() == "unverified"
    assert criteria.report()[0]["evidence"] is None
