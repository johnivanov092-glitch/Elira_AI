"""Application adapter to the mutable linux-admin skill; no domain implementation."""
import sys
from typing import Any
from app.core.skill_modules import load_skill_module

# What sealed code takes from the skill: an older live copy answers with a plain error.
_implementation = load_skill_module('linux-admin', 'ssh_runtime.py', requires=(
    '_powershell_remote_command', '_powershell_streams', 'stop_remote_windows_process_tree', 'tool_ssh_run',
))


def __getattr__(name: str) -> Any:
    """Expose the installed module dynamically; its API is validated by integration tests."""
    return getattr(_implementation, name)


sys.modules[__name__] = _implementation
