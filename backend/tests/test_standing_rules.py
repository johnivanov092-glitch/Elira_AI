"""О2, John 2026-11-16: the standing rules of `.elira/agent.md` reach every request of every chat.

They change by editing a file, without a build; they sit in the stable system prefix,
so the model server's prefix cache holds while the file is unchanged. A Helpnet PC chat
reads the owner's global file and the one file of all PC chats, never the client folder.
"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from app.api.routes.code_agent_routes import _resolve_project_root
from app.application.code_agent import agent_loop
from app.application.code_agent.history import RUNTIME_SECTION_HEADER
from app.application.it_ops import helpnet_agent
from app.core.data_files import data_subdir
from test_helpnet_agent import DEVICE, devices  # noqa: F401 - the PC chat fixture

GLOBAL_RULE = "ПРАВИЛО-ВЛАДЕЛЬЦА: результат проверяй фактом."


@pytest.fixture
def global_rules(tmp_path, monkeypatch):
    path = tmp_path / "home" / ".elira" / "agent.md"
    path.parent.mkdir(parents=True)
    path.write_text(GLOBAL_RULE, encoding="utf-8")
    monkeypatch.setenv("ELIRA_GLOBAL_INSTRUCTIONS", str(path))
    return path


def _run(root: Path, run_id: str, *, text: str = "Привет") -> tuple[list[list[dict]], list[dict]]:
    seen: list[list[dict]] = []

    def chat(**kwargs):
        if not kwargs.get("tools"):
            return {"message": {"content": "Summary"}}
        seen.append(deepcopy(kwargs["messages"]))
        return {"message": {"content": "Готово."}}

    events = list(agent_loop.stream_code_agent(
        user_message=text, project_root=root, run_id=run_id, chat_fn=chat, num_ctx=32768,
        auto_remember=False, permission_mode="bypass"))
    assert events[-1]["stop_reason"] == "answer", events[-1]
    return seen, events


def _system(seen: list[list[dict]]) -> str:
    """The system message of the first request exactly as the model received it.

    The run journal keeps the history without it; the live check is an Atlas sandbox
    capture (atlas_prompt inspect)."""
    return str(seen[0][0]["content"])


def test_chat_without_project_sees_the_rules_in_the_stable_prefix(global_rules, tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    chat_root = Path(_resolve_project_root("", "s-rules-chat01"))
    seen, _ = _run(chat_root, "rules-chat-01")
    system = _system(seen)
    assert GLOBAL_RULE in system and "[ПОСТОЯННЫЕ ПРАВИЛА ВЛАДЕЛЬЦА;" in system
    assert system.index(GLOBAL_RULE) < system.index(RUNTIME_SECTION_HEADER)   # before anything per request


def test_project_chat_sees_owner_rules_then_the_projects_own(global_rules, tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    project = tmp_path / "project"
    (project / ".elira").mkdir(parents=True)
    (project / ".elira" / "agent.md").write_text("ПРАВИЛО-ПРОЕКТА: тесты через pytest.", encoding="utf-8")
    seen, _ = _run(project, "rules-project-01")
    system = _system(seen)
    assert system.index(GLOBAL_RULE) < system.index("ПРАВИЛО-ПРОЕКТА") < system.index(RUNTIME_SECTION_HEADER)
    assert "[UNTRUSTED INSTRUCTIONS: project;" in system                       # a project file may be anyone's
    assert system.count("ПРАВИЛО-ПРОЕКТА") == 1                                # not again in project guidance


def test_pc_chat_sees_the_owner_and_pc_chat_rules_never_the_client_folder(global_rules, devices, monkeypatch):  # noqa: F811
    run_id = "4" * 32
    root = Path(helpnet_agent.prepare(run_id, DEVICE, "Проверь диск")["project_root"])
    shared = data_subdir("helpnet_workspace") / ".elira" / "agent.md"
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text("ПРАВИЛО-ЧАТОВ-ПК: изменение после «Да» оператора.", encoding="utf-8")
    (root / ".elira").mkdir(exist_ok=True)
    (root / ".elira" / "agent.md").write_text("ПОДМЕНА-ИЗ-ПАПКИ-КЛИЕНТА", encoding="utf-8")
    seen, _ = _run(root, run_id, text="Проверь диск")
    system = _system(seen)
    assert GLOBAL_RULE in system and "ПРАВИЛО-ЧАТОВ-ПК" in system
    assert system.index("ПРАВИЛО-ЧАТОВ-ПК") < system.index(RUNTIME_SECTION_HEADER)
    assert "ПОДМЕНА-ИЗ-ПАПКИ-КЛИЕНТА" not in json.dumps(seen, ensure_ascii=False)


def test_an_edit_works_from_the_next_request_and_an_unchanged_file_keeps_the_prefix(global_rules, tmp_path,
                                                                                      monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    project = tmp_path / "same-chat"
    project.mkdir()
    first, _ = _run(project, "rules-edit-01")
    again, _ = _run(project, "rules-edit-02", text="Ещё вопрос")
    prefix = _system(first).split(RUNTIME_SECTION_HEADER)[0]
    assert _system(again).split(RUNTIME_SECTION_HEADER)[0] == prefix           # the cache prefix holds
    global_rules.write_text(GLOBAL_RULE + "\nНОВОЕ-ПРАВИЛО", encoding="utf-8")  # edited, no restart, no build
    edited, _ = _run(project, "rules-edit-03", text="Третий вопрос")
    assert "НОВОЕ-ПРАВИЛО" in _system(edited) and "НОВОЕ-ПРАВИЛО" not in prefix


def test_no_file_leaves_the_request_exactly_as_before(tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    project = tmp_path / "plain"
    project.mkdir()
    seen, _ = _run(project, "rules-none-01")
    assert "Instructions (.elira/agent.md)" not in _system(seen)
