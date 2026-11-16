"""Shared skill blocks have one source (John 2026-11-16): skills/_shared/blocks/<name>.md.

A factory skill that marks <!-- shared:<name> --> must hold exactly the text of the source; the same module
backs skill-craft/check_skill.py (Elira) and the Claude skill export.
"""
import importlib.util
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[2] / "skills"


def _blocks():
    spec = importlib.util.spec_from_file_location("shared_blocks", SKILLS / "_shared" / "shared_blocks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("path", sorted(SKILLS.glob("*/SKILL.md")), ids=lambda p: p.parent.name)
def test_factory_skill_blocks_match_their_source(path):
    assert _blocks().problems(path.read_text(encoding="utf-8"), SKILLS / "_shared" / "blocks") == []


def test_shared_blocks_module_selftest():
    assert _blocks().selftest() == 0
