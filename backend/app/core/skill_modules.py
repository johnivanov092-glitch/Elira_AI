"""Load mutable skill implementations for application integrations.

This is module loading, not another executor or tool registry. Model actions
still go through run_bash and Workflow. Application consumers (preview, bot,
remote cleanup) share the exact same implementation with the skill CLI.

A release never overwrites the live skills in data/skills, so sealed code may meet
a skill older than itself (16.11.2026: every ssh_run_ps of a PC chat failed with an
AttributeError after the command had run on the PC). An adapter names what sealed
code takes from its skill (`requires`); a missing name is reported once at load and
answers any use with one plain error instead of an AttributeError mid-call.
"""
from __future__ import annotations
import importlib.util
import logging
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from threading import RLock
from types import ModuleType
from typing import Any

_LOCK = RLock()
_CACHE: dict[Path, ModuleType] = {}
logger = logging.getLogger(__name__)


class SkillOutdatedError(RuntimeError):
    """The live skill in data/skills is older than the sealed code that calls it."""


def outdated_message(skill: str, names: Iterable[str]) -> str:
    return (f"Навык {skill} в data/skills старее кода: нет {', '.join(names)}; "
            "приведите его к выпуску.")


class _OutdatedName:
    """Stands in for a name the live skill lacks: any use raises the plain error."""

    def __init__(self, skill: str, name: str) -> None:
        self._skill, self._name = skill, name

    def _fail(self, *args: Any, **kwargs: Any) -> Any:
        raise SkillOutdatedError(outdated_message(self._skill, [self._name]))

    __call__ = __iter__ = __len__ = __bool__ = __int__ = __float__ = __index__ = _fail
    __lt__ = __le__ = __gt__ = __ge__ = __add__ = __radd__ = __sub__ = __rsub__ = _fail
    __getitem__ = __contains__ = _fail

    def __getattr__(self, attribute: str) -> Any:
        if attribute.startswith("__"):
            raise AttributeError(attribute)
        return self._fail()

    def __repr__(self) -> str:
        return f"<{outdated_message(self._skill, [self._name])}>"


def _check_names(module: ModuleType, skill: str, requires: Iterable[str]) -> None:
    missing = [name for name in requires if not hasattr(module, name)]
    if not missing:
        return
    logger.warning("%s", outdated_message(skill, missing))
    known = tuple(getattr(module, "__elira_missing__", ()))
    module.__elira_skill__ = skill  # type: ignore[attr-defined]
    module.__elira_missing__ = tuple(dict.fromkeys((*known, *missing)))  # type: ignore[attr-defined]
    for name in missing:
        setattr(module, name, _OutdatedName(skill, name))


def require_current(module: ModuleType) -> None:
    """Before an action that cannot be undone: the plain error now, not after it ran."""
    missing = tuple(getattr(module, "__elira_missing__", ()))
    if missing:
        raise SkillOutdatedError(outdated_message(str(getattr(module, "__elira_skill__", "?")), missing))

def skill_root(skill: str) -> Path:
    if not re.fullmatch(r"[a-z][a-z0-9-]*", skill):
        raise ValueError("Invalid skill name")
    from app.core.config import DATA_DIR, ROOT_DIR
    explicit = os.getenv("ELIRA_SKILLS_ROOT")
    if explicit:
        return (Path(explicit).resolve() / skill)
    installed = DATA_DIR / "skills" / skill
    return installed if installed.is_dir() else ROOT_DIR / "skills" / skill

def load_skill_module(skill: str, filename: str, *, requires: Iterable[str] = ()) -> ModuleType:
    with _LOCK:
        module = _load(skill, filename)
        _check_names(module, skill, requires)
        return module


def _load(skill: str, filename: str) -> ModuleType:
    root = skill_root(skill).resolve()
    source = (root / filename).resolve()
    if not source.is_relative_to(root) or source.suffix != ".py":
        raise ValueError("Invalid skill module path")
    with _LOCK:
        if source in _CACHE:
            return _CACHE[source]
        # Missing installed files are errors; never silently substitute factory code.
        if not source.is_file():
            raise FileNotFoundError(f"Skill module unavailable: {skill}/{filename}")
        import hashlib
        module_name = "elira_skill_" + hashlib.sha256(str(source).encode("utf-8")).hexdigest()[:20]
        spec = importlib.util.spec_from_file_location(module_name, source)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load {skill}/{filename}")
        module = importlib.util.module_from_spec(spec)
        _CACHE[source] = module
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            _CACHE.pop(source, None)
            sys.modules.pop(module_name, None)
            raise
        return module
