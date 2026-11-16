"""О5, John 2026-11-16: work that took many actions without a skill of its own hears once to keep the way.

«Пусть она сделает 50–100 шагов в новой задаче; если результат положительный, в следующие
разы она будет делать это быстро и качественно». The threshold — 25 actions — is his.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from app.application.code_agent import agent_loop, task_skills
from app.application.code_agent.turn_context import EXPERIENCE_HINT_ACTIONS, TurnContext


def _context(root: Path) -> TurnContext:
    context = TurnContext(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "задача"}],
                          raw_user_message="задача", root=root, working_dir=None, run_id="run")
    context.skills = task_skills.SkillContext()
    return context


def _skill(root: Path, name: str, attach: str = "") -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = f"metadata:\n  attach: [{attach}]\n" if attach else ""
    path.write_text(f"---\nname: {name}\ndescription: {name}\n{meta}---\nтело навыка\n", encoding="utf-8")
    return path


def test_the_threshold_is_johns_and_the_note_comes_once(tmp_path):
    assert EXPERIENCE_HINT_ACTIONS == 25
    context = _context(tmp_path)
    assert all(context.experience_hint(ok=True) == "" for _ in range(24))
    assert context.experience_hint(ok=False) == ""                 # the 25th failed: its error speaks first
    note = context.experience_hint(ok=True)
    assert note.startswith("[Заметка Elira] Задача заняла уже 26 шагов без навыка.")
    assert "Если пользователь подтвердит результат, сохрани рабочий путь навыком" in note
    assert "что сработало, что не сработало, как проверить результат" in note
    assert "Сведения о клиентах в навык не пиши." in note
    assert context.experience_hint(ok=True) == ""                   # once per run


def test_a_skill_the_model_read_means_the_work_had_its_way(tmp_path, monkeypatch):
    monkeypatch.setattr(task_skills, "SKILLS_ROOT", tmp_path / "skills")
    monkeypatch.setattr(task_skills, "ensure_skills_root", lambda: tmp_path / "skills")
    read = _context(tmp_path)
    read.skills.activate_path(_skill(tmp_path / "skills", "own-way"))
    assert all(read.experience_hint(ok=True) == "" for _ in range(40))
    # An environment skill the engine attached is not the way of this work.
    attached = _context(tmp_path)
    _skill(tmp_path / "skills", "env", "pc-chat")
    attached.skills.attach("pc-chat", ["env"])
    assert [attached.experience_hint(ok=True) for _ in range(25)][-1].startswith("[Заметка Elira]")


def test_in_a_pc_chat_the_note_keeps_client_details_out(tmp_path, monkeypatch):
    monkeypatch.setattr("app.application.it_ops.helpnet_agent.device_for_root", lambda root: "client-" + "a" * 24)
    context = _context(tmp_path)
    note = [context.experience_hint(ok=True) for _ in range(25)][-1]
    assert note.startswith("[Заметка Elira]")
    assert "Сведения о клиенте и его ПК (имена, адреса, пароли, ключи) в навык не пиши" in note


def _reply(tool=None, arguments=None):
    return {"message": {"content": "" if tool else "Готово.", "tool_calls":
        [{"id": "call", "function": {"name": tool, "arguments": arguments or {}}}] if tool else []}}


def test_real_loop_carries_the_note_in_the_25th_result(tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    seen = []

    def chat_fn(**kwargs):
        if not kwargs.get("tools"):
            return {"message": {"content": "Summary"}}
        seen.append(deepcopy(kwargs["messages"]))
        return _reply("glob", {"pattern": f"*{len(seen)}*.txt"}) if len(seen) <= 25 else _reply()

    events = list(agent_loop.stream_code_agent(
        user_message="Разбери папку", project_root=tmp_path, chat_fn=chat_fn,
        base_tools=["glob"], num_ctx=131072, auto_remember=False, permission_mode="bypass"))

    assert events[-1]["stop_reason"] == "answer", events[-1]
    tool_texts = [str(message.get("content")) for message in seen[-1] if message.get("role") == "tool"]
    assert len(tool_texts) == 25
    assert "[Заметка Elira] Задача заняла уже 25 шагов без навыка." in tool_texts[24]
    assert not any("Задача заняла" in text for text in tool_texts[:24])
    assert all(message.get("role") != "user" or "Заметка" not in str(message.get("content")) for message in seen[-1])
