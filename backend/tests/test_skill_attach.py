"""О3, John 2026-11-16: a skill says in its header where the engine pins it.

Measured 16.11.2026: in Helpnet PC chats the model opened the environment skill in 0 of
192 runs. `metadata.attach: [pc-chat]` pins it in every PC chat, `tool:<name>` on the
first call of that tool — the same snapshot and budget as a skill the model read.
"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from app.application.code_agent import agent_loop, task_skills
from app.application.code_agent.run_journal import RunJournal
from app.application.code_agent.turn_context import TurnContext
from app.application.it_ops import helpnet_agent, helpnet_diagnostics
from test_helpnet_agent import DEVICE, devices  # noqa: F401 - the PC chat fixture


def _skill(root: Path, name: str, body: str, attach: list[str] | str | None = None) -> Path:
    meta = f"metadata:\n  attach: {json.dumps(attach, ensure_ascii=False)}\n" if attach is not None else ""
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: {name} skill\n{meta}---\n{body}\n", encoding="utf-8")
    return path


@pytest.fixture
def skills(tmp_path, monkeypatch):
    root = tmp_path / "shared-skills"
    root.mkdir()
    monkeypatch.setattr(task_skills, "SKILLS_ROOT", root)
    monkeypatch.setattr(task_skills, "ensure_skills_root", lambda: root)
    return root


def test_the_header_declares_conditions_and_a_skill_without_it_is_as_before(skills):
    _skill(skills, "pc-env", "Среда ПК", ["pc-chat", "tool:ssh_run_ps"])
    _skill(skills, "plain", "Обычный навык")
    assert task_skills.read_package("pc-env", skills / "pc-env")["attach"] == ["pc-chat", "tool:ssh_run_ps"]
    assert task_skills.read_package("plain", skills / "plain")["attach"] == []
    assert task_skills.attach_index() == {"pc-chat": ["pc-env"], "tool:ssh_run_ps": ["pc-env"]}
    for wrong in (["everywhere"], ["tool:"], [1], {"pc-chat": True}):
        _skill(skills, "broken", "x", wrong)
        with pytest.raises(ValueError):
            task_skills.read_package("broken", skills / "broken")
    assert "broken" in json.dumps(task_skills.discover_skills()["errors"])   # listed as an error, not silent


def _reply(content: str = "", calls: list | None = None) -> dict:
    return {"message": {"content": content, "tool_calls": calls or []}}


def test_pc_chat_pins_its_skill_without_a_read(skills, devices, monkeypatch):  # noqa: F811
    _skill(skills, "pc-env", "ПРАВИЛО-СРЕДЫ-ПК: команды через ssh_run_ps.", ["pc-chat"])
    _skill(skills, "plain", "ОБЫЧНЫЙ-НАВЫК")
    run_id = "3" * 32
    root = Path(helpnet_agent.prepare(run_id, DEVICE, "Сколько места на диске C?")["project_root"])
    monkeypatch.setattr(helpnet_diagnostics, "invoke",
                        lambda device, name, args: {"hostname": "PC-A", "exit_code": 0, "output": "C: 40 GB"})
    seen = []
    replies = iter([_reply(calls=[{"id": "c", "function": {"name": "ssh_run_ps",
                                                          "arguments": {"script": "Get-PSDrive C"}}}]),
                    _reply("На диске C свободно 40 ГБ.")])

    def chat(**kwargs):
        if not kwargs.get("tools"):
            return _reply("Summary")
        seen.append(deepcopy(kwargs["messages"]))
        return next(replies)

    events = list(agent_loop.stream_code_agent(
        user_message="Сколько места на диске C?", project_root=root, run_id=run_id, chat_fn=chat,
        permission_mode="bypass", auto_remember=False))
    assert events[-1]["stop_reason"] == "answer", events[-1]
    assert not any(event["type"] == "tool_call" and event["tool"] == "read_file" for event in events)
    first = json.dumps(seen[0], ensure_ascii=False)
    assert "ПРАВИЛО-СРЕДЫ-ПК" in first and "ОБЫЧНЫЙ-НАВЫК" not in first       # in the very first request
    state = RunJournal.load(run_id).state
    assert [item["name"] for item in state["active_skills"]] == ["pc-env"]
    assert state["active_skills"][0]["reason"] == "подключён движком: pc-chat"
    attached = next(event for event in events if event["type"] == "skills_changed")
    assert attached["attached"] == ["pc-env"] and attached["condition"] == "pc-chat"


def test_an_ordinary_chat_does_not_pin_a_pc_chat_skill(skills, tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    _skill(skills, "pc-env", "ПРАВИЛО-СРЕДЫ-ПК", ["pc-chat"])
    seen = []

    def chat(**kwargs):
        seen.append(deepcopy(kwargs.get("messages") or []))
        return _reply("Привет.")

    list(agent_loop.stream_code_agent(user_message="Привет", project_root=tmp_path, run_id="attach-plain-01",
                                      chat_fn=chat, auto_remember=False, permission_mode="bypass"))
    assert "ПРАВИЛО-СРЕДЫ-ПК" not in json.dumps(seen, ensure_ascii=False)
    assert RunJournal.load("attach-plain-01").state["active_skills"] == []


def test_the_first_call_of_a_tool_pins_its_skill_for_the_next_turn(skills, tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    _skill(skills, "shell-way", "ПРАВИЛО-ОБОЛОЧКИ: cmd.exe, пути Windows.", ["tool:run_bash"])
    seen = []
    replies = iter([_reply(calls=[{"id": "a", "function": {"name": "run_bash", "arguments": {"command": "echo one"}}}]),
                    _reply(calls=[{"id": "b", "function": {"name": "run_bash", "arguments": {"command": "echo two"}}}]),
                    _reply("Готово.")])

    def chat(**kwargs):
        if not kwargs.get("tools"):
            return _reply("Summary")
        seen.append(deepcopy(kwargs["messages"]))
        return next(replies)

    events = list(agent_loop.stream_code_agent(
        user_message="Выполни две команды", project_root=tmp_path, run_id="attach-tool-01", chat_fn=chat,
        base_tools=["run_bash"], num_ctx=32768, auto_remember=False, permission_mode="bypass"))
    assert events[-1]["stop_reason"] == "answer", events[-1]
    assert "ПРАВИЛО-ОБОЛОЧКИ" not in json.dumps(seen[0], ensure_ascii=False)
    assert "ПРАВИЛО-ОБОЛОЧКИ" in json.dumps(seen[1], ensure_ascii=False)
    assert sum(1 for event in events if event["type"] == "skills_changed") == 1      # once per run
    assert [item["name"] for item in RunJournal.load("attach-tool-01").state["active_skills"]] == ["shell-way"]


def test_a_skill_that_does_not_fit_is_not_pinned_and_the_journal_says_why(skills, tmp_path, monkeypatch):
    _skill(skills, "small", "МАЛЫЙ", ["pc-chat"])
    _skill(skills, "large", "Б" * 400, ["pc-chat"])
    monkeypatch.setattr(task_skills, "MAX_ACTIVE_CHARS", 100)
    monkeypatch.setattr("app.application.it_ops.helpnet_agent.device_for_root", lambda root: "client-" + "a" * 24)
    context = TurnContext(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "задача"}],
                          raw_user_message="задача", root=tmp_path, working_dir=None, run_id="attach-budget")
    context.initialize_skills(resume=False)
    assert [item["name"] for item in context.skills.snapshots()] == ["small"]
    events = context.take_skill_events()
    skipped = next(event for event in events if event["type"] == "skill_attach_skipped")
    assert skipped["skill"] == "large" and "budget" in skipped["reason"] and skipped["condition"] == "pc-chat"
    assert context.take_skill_events() == []


def test_an_attached_skill_is_not_a_skill_the_model_read(skills, tmp_path):
    path = _skill(skills, "own-way", "Способ этой работы")
    _skill(skills, "env", "Среда", ["tool:run_bash"])
    context = task_skills.SkillContext()
    context.attach("tool:run_bash", ["env"])
    assert not context.has_read_skill()
    assert context.activate_path(path) and context.has_read_skill()
