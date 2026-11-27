"""Trusted per-call metadata, separate from model supplied tool arguments."""
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable, Iterator, Mapping

_CURRENT: ContextVar[Mapping[str, str]] = ContextVar("tool_runtime_context", default={})
_PROGRESS: ContextVar[Callable[[str], None] | None] = ContextVar("provider_progress", default=None)


@contextmanager
def observe_provider_progress(report: Callable[[str], None]) -> Iterator[None]:
    token = _PROGRESS.set(report)
    try:
        yield
    finally:
        _PROGRESS.reset(token)


def provider_stage(stage: str) -> None:
    report = _PROGRESS.get()
    if report is not None:
        report(stage)

# Tools that do the work itself: run a command or change a file.
WORK_TOOLS = frozenset({"run_bash", "run_server", "write_file", "edit_file"})
# Set for web tools once a work tool has run in the same run: the web is then a
# reference for the task, and each documentation lookup has its own budget. The
# value is the step at which the current lookup began; a step without web calls
# between two web calls starts a new lookup.
WEB_REFERENCE_KEY = "web_reference"

def current_runtime_context() -> Mapping[str, str]:
    return _CURRENT.get()

@contextmanager
def bind_runtime_context(values: Mapping[str, str]) -> Iterator[None]:
    token = _CURRENT.set(dict(values))
    try:
        yield
    finally:
        _CURRENT.reset(token)
