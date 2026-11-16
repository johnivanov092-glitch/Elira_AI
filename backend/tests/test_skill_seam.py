"""О7, 16.11.2026: sealed code and a live skill in data/skills older than the release.

After candidate 1 was installed, every ssh_run_ps of a PC chat failed with
`module 'elira_skill_…' has no attribute '_powershell_outcome'` — after the command had
already run on the PC: the release does not overwrite live skills, the tests took the
skill from the repository. Now sealed code keeps the verdict itself, an adapter names
what it takes from its skill, and a missing name is a plain error before the PC acts.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path

import pytest

from app.application.it_ops import helpnet_diagnostics, helpnet_mcp
from app.application.skill_services import ssh
from app.application.tool_providers.helpnet import HelpnetToolProvider
from app.core import skill_modules
from app.core.skill_modules import SkillOutdatedError, load_skill_module, require_current
from app.infrastructure.powershell import powershell_outcome
from app.infrastructure.it_ops import support
from test_helpnet_agent import DEVICE, devices  # noqa: F401 - the PC chat fixture

OUTDATED = "Навык {skill} в data/skills старее кода: нет {names}; приведите его к выпуску."


def test_a_skill_older_than_the_code_answers_with_one_plain_error(tmp_path, monkeypatch, caplog):
    root = tmp_path / "skills"
    (root / "old-skill").mkdir(parents=True)
    (root / "old-skill" / "mod.py").write_text("def present():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("ELIRA_SKILLS_ROOT", str(root))
    with caplog.at_level(logging.WARNING, logger="app.core.skill_modules"):
        module = load_skill_module("old-skill", "mod.py", requires=("present", "absent", "LIMIT"))
    try:
        assert module.present() == 1                                  # what is there works
        with pytest.raises(SkillOutdatedError) as called:
            module.absent("x")
        assert str(called.value) == OUTDATED.format(skill="old-skill", names="absent")
        with pytest.raises(SkillOutdatedError):
            _ = 3 >= module.LIMIT                                     # a constant too, not a TypeError
        with pytest.raises(SkillOutdatedError) as before:
            require_current(module)
        assert str(before.value) == OUTDATED.format(skill="old-skill", names="absent, LIMIT")
        assert OUTDATED.format(skill="old-skill", names="absent, LIMIT") in caplog.text   # said once at load
        assert "старее кода" in repr(module.absent)                   # logging it does not raise
    finally:
        skill_modules._CACHE.pop((root / "old-skill" / "mod.py").resolve(), None)


def test_a_current_skill_passes(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    (root / "new-skill").mkdir(parents=True)
    (root / "new-skill" / "mod.py").write_text("LIMIT = 3\ndef present():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("ELIRA_SKILLS_ROOT", str(root))
    try:
        module = load_skill_module("new-skill", "mod.py", requires=("present", "LIMIT"))
        require_current(module)
        assert module.LIMIT == 3
    finally:
        skill_modules._CACHE.pop((root / "new-skill" / "mod.py").resolve(), None)


def test_every_adapter_of_sealed_code_finds_its_names_in_the_shipped_skills():
    from app.application.skill_services import documents, telegram_runtime, vision, web_answers

    for module in (ssh, documents, telegram_runtime, vision):
        require_current(module)
    require_current(load_skill_module("web-research", web_answers._MODULE, requires=web_answers._REQUIRES))


def _pc_result(exit_code: int, ps_errors: list[str]) -> dict:
    return {"hostname": "PC-A", "exit_code": exit_code, "output": "done", "ps_errors": ps_errors}


def test_the_pc_chat_reads_a_result_without_the_skills_new_name(devices, tmp_path, monkeypatch):  # noqa: F811
    # The live skill of 16.11.2026 had no _powershell_outcome: the provider no longer needs it.
    monkeypatch.delattr(ssh, "_powershell_outcome")
    root = tmp_path / "pc"
    root.mkdir()
    provider = HelpnetToolProvider(root, DEVICE)
    calls = []

    def invoke(device, name, args):
        calls.append(args["script"])
        return _pc_result(*results.pop(0))

    results = [(0, []), (0, ["Get-Item : путь не найден"]), (3, [])]
    monkeypatch.setattr(helpnet_diagnostics, "invoke", invoke)
    ok = provider.dispatch("ssh_run_ps", {"script": "hostname"})
    hidden = provider.dispatch("ssh_run_ps", {"script": "Get-Item C:\\none; 'after'"})
    failed = provider.dispatch("ssh_run_ps", {"script": "cmd /c exit 3"})
    assert len(calls) == 3
    assert ok["ok"] is True and ok["exit_code"] == 0
    assert hidden["ok"] is False and hidden["error"] == "powershell_error"
    assert powershell_outcome(0, True)[1] in hidden["text"]
    assert failed["ok"] is False and failed["exit_code"] == 3


def test_the_new_skill_keeps_its_name_for_an_older_release_and_works_without_the_shared_one(monkeypatch):
    assert ssh._powershell_outcome is powershell_outcome            # one implementation with the code
    source = Path(ssh.__file__)
    monkeypatch.setitem(sys.modules, "app.infrastructure.powershell", None)   # a release before 16.11.2026
    spec = importlib.util.spec_from_file_location("elira_skill_ssh_runtime_old_release", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._powershell_outcome(0, True) == powershell_outcome(0, True)
    assert module._powershell_outcome(0, False) == (True, "")
    assert module._powershell_outcome(5, False) == (False, "")


@pytest.mark.skipif(os.name != "nt", reason="the PC worker builds a Windows SSH command line")
def test_an_outdated_skill_stops_the_pc_call_before_anything_runs(devices, tmp_path, monkeypatch):  # noqa: F811
    directory = tmp_path / "keys" / DEVICE
    directory.mkdir(parents=True)
    (directory / "identity").write_text("fixture-not-used", encoding="ascii")
    monkeypatch.setenv("ELIRA_HELPNET_SSH_ROOT", str(directory.parent))
    target = support.target(DEVICE)
    monkeypatch.setattr(support, "target", lambda device: target)
    monkeypatch.setattr(helpnet_mcp, "_execute", lambda *a, **k: pytest.fail("the PC must not run anything"))
    monkeypatch.setattr(ssh, "__elira_skill__", "linux-admin", raising=False)
    monkeypatch.setattr(ssh, "__elira_missing__", ("_powershell_streams",), raising=False)
    with pytest.raises(SkillOutdatedError) as stopped:
        helpnet_mcp.probe(DEVICE, "powershell", {"script": "Remove-Item C:\\Temp\\x.txt"})
    assert str(stopped.value) == OUTDATED.format(skill="linux-admin", names="_powershell_streams")
