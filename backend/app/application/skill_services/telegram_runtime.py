"""Application adapter to the mutable telegram skill; no domain implementation."""
import sys
from typing import Any
from app.core.skill_modules import load_skill_module

# What sealed code takes from the skill (app.application.telegram, release_runtime).
_implementation = load_skill_module('telegram', 'runtime.py', requires=(
    'DEFAULT_PROFILE', 'DEFAULT_WELCOME_MESSAGE', 'autostart_telegram_bot', 'get_telegram_config',
    'send_telegram_message', 'start_telegram_bot', 'stop_telegram_bot', 'telegram_bot_status',
    'test_telegram_connection',
))


def __getattr__(name: str) -> Any:
    """Expose the installed module dynamically; its API is validated by integration tests."""
    return getattr(_implementation, name)


sys.modules[__name__] = _implementation
