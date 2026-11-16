"""Application adapter to the mutable vision skill."""
import sys
from typing import Any
from app.core.skill_modules import load_skill_module

# What sealed code takes from the skill: an older live copy answers with a plain error.
_implementation = load_skill_module("vision", "runtime.py", requires=("describe_image", "vision_config"))


def __getattr__(name: str) -> Any:
    """Expose the installed module dynamically; its API is validated by integration tests."""
    return getattr(_implementation, name)


sys.modules[__name__] = _implementation
