"""Unified ToolExecutor — single execution path for all agent sources.

Flow per call:
  1. Resolve ToolSpec when available. Registry metadata controls presentation and
     output sizing; it is not a second authorization layer.
  2. Workflow permission — the selected UI mode either authorizes the exact call
     or returns a structured request for that UI. There is no second
     approval database or provider-specific approval channel. Deletion asks
     in every mode, bypass included (John 2026-11-16).
  3. Dispatch via caller-supplied dispatch_fn.
  4. Truncate text output to max_output_chars.
  5. Emit tool.executed to the event bus.
  6. Return ToolExecutionResult (ok | error | waiting_approval).

Design: dispatch_fn is injected by callers so that:
  - Chat/workflow passes a function backed by tool_registry database handlers.
  - Code-agent passes ToolRegistry.dispatch_raw (Builtin + SSH + MCP providers).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Callable

from app.application.agent_kernel.tool_result import ensure_tool_result
from app.application.agent_kernel.builtin_arguments import (
    normalize_builtin_arguments, validate_builtin_arguments,
)

DispatchFn = Callable[[str, dict[str, Any]], dict[str, Any]]

_TRUNCATION_SUFFIX = "\n[output truncated]"
logger = logging.getLogger(__name__)


def tool_args_sha256(args: dict[str, Any]) -> str:
    """Stable exact-call digest; raw arguments never need to enter Workflow state."""
    encoded = json.dumps(
        args,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def workflow_approval_matches(
    approval: dict[str, Any] | None,
    tool_name: str,
    args: dict[str, Any],
) -> bool:
    """Match one approved call without persisting its unredacted arguments."""
    if not isinstance(approval, dict):
        return False
    if str(approval.get("name") or "") != str(tool_name or ""):
        return False
    expected_digest = str(approval.get("args_sha256") or "")
    if expected_digest:
        return hmac.compare_digest(expected_digest, tool_args_sha256(args))
    # Compatibility with requests persisted before digest-based matching.
    return approval.get("arguments") == args


@dataclass
class ToolExecutionRequest:
    run_id: str
    agent_id: str
    project_scope_id: str
    tool_name: str
    args: dict[str, Any]
    source: str
    workflow_id: str = ""
    step_id: str = ""
    permission_mode: str = "ask"
    workflow_approved: bool = False
    runtime_context: dict[str, str] = field(default_factory=dict)


@dataclass
class ToolExecutionResult:
    status: str  # "ok" | "error" | "rejected" | "waiting_approval"
    output: dict[str, Any]
    error: str | dict[str, Any] | None = None


# Scripts a run wrote with deletion inside (John 2026-11-16): running one asks like
# the deletion itself. Run-local memory of this process, a few recent runs only.
_FILE_WRITE_TOOLS = frozenset({"write_file", "edit_file", "ssh_write", "ssh_replace"})
# Files that are run; a note or a README that mentions `rm` is only read. A file without a
# suffix is a script only when it starts with `#!` (a Dockerfile or a `run` note is not).
_SCRIPT_SUFFIXES = frozenset({".ps1", ".psm1", ".bat", ".cmd", ".sh", ".bash", ".py", ".js",
                              ".vbs", ".sql", ".rb", ".pl"})
_WRITTEN_SCRIPT_RUNS = 64
_written_scripts: "OrderedDict[str, dict[str, tuple[str, ...]]]" = OrderedDict()
_written_scripts_lock = threading.Lock()


# Tools whose read or change is decided per call, not by the registry flag.
_CALL_LEVEL_TOOLS = frozenset({"mcp", "run_server", "memory", "recall", "telegram", "itops_registry", "math"})


def written_deletion_scripts(run_id: str) -> dict[str, tuple[str, ...]]:
    """File name → deletion fragments of the files this run wrote with deletion in them."""
    with _written_scripts_lock:
        return dict(_written_scripts.get(str(run_id or "")) or {})


def _remember_written_script(request: ToolExecutionRequest, raw: dict[str, Any]) -> None:
    if request.tool_name not in _FILE_WRITE_TOOLS or not raw.get("ok") or not request.run_id:
        return
    path = str(request.args.get("path") or raw.get("touched_path") or "")
    name = PurePosixPath(path.replace("\\", "/")).name
    suffix = PurePosixPath(name).suffix.lower()
    if not name or (suffix and suffix not in _SCRIPT_SUFFIXES):
        return
    content = raw.get("new_content")
    partial = not isinstance(content, str) and request.tool_name == "ssh_replace"
    if not isinstance(content, str):
        content = str(request.args.get("content") or request.args.get("new") or "")
    from app.application.agent_kernel.impact_policy import deletion_fragments

    if not suffix and not partial and not content.lstrip("\ufeff").startswith("#!"):
        fragments: tuple[str, ...] = ()           # not a script: a Dockerfile, a note
    else:
        fragments = deletion_fragments(content)
    with _written_scripts_lock:
        scripts = _written_scripts.setdefault(request.run_id, {})
        _written_scripts.move_to_end(request.run_id)
        if fragments and (suffix or not partial or name in scripts):
            scripts[name] = fragments
        elif not partial:  # a partial remote edit cannot clear the file
            scripts.pop(name, None)
        while len(_written_scripts) > _WRITTEN_SCRIPT_RUNS:
            _written_scripts.popitem(last=False)


def deletion_in_request(request: ToolExecutionRequest) -> tuple[str, ...]:
    """What this call deletes, for the approval card; empty when it deletes nothing."""
    from app.application.agent_kernel.impact_policy import deletion_for_tool_call

    return deletion_for_tool_call(
        request.tool_name, request.args, written_deletion_scripts(request.run_id),
    )


def permission_mode_auto_approves(request: ToolExecutionRequest) -> bool:
    """Return whether the Workflow UI permission already authorizes this call.

    ``bypass`` is the workflow run's blanket product-level authorization. It
    does not manufacture a Windows token, but it removes internal approval,
    activation, scope, asset and risk-classification gates — all except
    deletion, which asks the operator in every mode (John 2026-11-16).
    """
    if request.workflow_approved:
        return True
    mode = str(request.permission_mode or "ask").strip().lower()
    try:
        from app.application.agent_kernel.impact_policy import tool_call_is_change

        call_level = request.tool_name in _CALL_LEVEL_TOOLS or "__" in request.tool_name
        if mode == "bypass":
            # Bypass is an explicit blanket authorization from Workflow UI. Its
            # meaning does not depend on registry metadata; only deletion asks,
            # and a read of a mixed tool (an MCP lookup) is never a deletion.
            if not deletion_in_request(request):
                return True
            return call_level and not tool_call_is_change(request.tool_name, request.args)
        from app.application.tool_registry.runtime import get_tool
        from app.application.agent_kernel.impact_policy import (
            AUTO,
            decide_approval,
            evidence_for_tool_call,
        )

        spec = get_tool(request.tool_name)
        is_change = True if spec is None else bool(spec.get("side_effect", False))
        if call_level:
            is_change = tool_call_is_change(request.tool_name, request.args)
        channel = (
            "remote"
            if request.agent_id == "telegram" or request.source == "telegram"
            else "local"
        )
        return decide_approval(
            mode,
            channel,
            evidence_for_tool_call(
                request.tool_name, request.args, written_deletion_scripts(request.run_id),
            ),
            is_change=is_change,
        ) == AUTO
    except Exception:
        logger.warning("permission mode classification failed", exc_info=True)
        return False


def execute_tool(
    request: ToolExecutionRequest,
    dispatch_fn: DispatchFn,
) -> ToolExecutionResult:
    """Execute one tool call through the unified policy and audit layer."""
    from app.application.tool_registry.runtime import get_tool
    tool_name = request.tool_name
    request.args = normalize_builtin_arguments(tool_name, request.args)
    argument_error = validate_builtin_arguments(tool_name, request.args)
    if argument_error is not None:
        _emit_executed(request, argument_error, "error")
        return ToolExecutionResult(status="error", output=argument_error,
                                   error=argument_error["error"])
    request.args = {k: v for k, v in request.args.items() if not str(k).startswith("_runtime_")}

    # ToolSpec is presentation/audit metadata, not an authorization boundary.
    # Unknown and legacy-disabled/classified tools still reach the single Workflow
    # permission decision. Handler/runtime validation remains the source of truth.
    spec = get_tool(tool_name)
    if spec is None:
        spec = {
            "side_effect": True,
            "max_output_chars": 50000,
        }

    max_chars: int = int(spec.get("max_output_chars") or 50000)
    # The only product authorization gate is the Workflow selector. ToolSpec's
    # legacy permission/scopes/classification columns are ignored here.
    _needs_approval = not (
        request.workflow_approved or permission_mode_auto_approves(request)
    )

    if _needs_approval:
        from app.core.redaction import redact_secrets

        display_args = redact_secrets(request.args)
        try:
            deletion = deletion_in_request(request)
        except Exception:
            logger.warning("deletion classification failed", exc_info=True)
            deletion = ()
        message = (
            f"Подтвердить действие {tool_name} с аргументами: "
            f"{json.dumps(display_args, ensure_ascii=False)}"
        )
        if deletion:
            # The card says what will be deleted; «Нет» is an ordinary refusal of this call.
            message = (
                f"Удаление — нужно ваше «Да» в любом режиме. {tool_name} удалит: "
                + "; ".join(redact_secrets(list(deletion)))
                + ". " + message
            )
        request_spec = {
            "kind": "approval",
            "message": message,
            "schema": {
                "x-elira-tool": {
                    "name": tool_name,
                    "arguments": display_args,
                    "args_sha256": tool_args_sha256(request.args),
                },
            },
            "sensitive": False,
        }
        return ToolExecutionResult(
            status="waiting_approval",
            output={
                "ok": False,
                "request": request_spec,
                "text": (
                    f"Действие '{tool_name}' ожидает решения в Workflow UI."
                ),
                "error": "waiting_approval",
            },
            error="waiting_approval",
        )

    # Dispatch runs in the agent loop's heartbeat worker. The runtime never stops
    # it on a product deadline; the Workflow Stop signal is the only run-level
    # termination control. Individual transports may still report their own I/O
    # failures when the OS/provider cannot complete an operation.
    _result_box: dict[str, Any] = {}

    def _runner() -> None:
        # Bind run_id on THIS worker thread so a cancellable tool (run_bash)
        # can register its live OS process against the run. The Stop route then
        # reaches in and kills it directly — a daemon worker thread cannot be
        # interrupted otherwise. Best-effort: tools that don't use it are
        # unaffected, and a missing helper must never break dispatch.
        _run_token = None
        try:
            from app.application.code_agent.tools import set_current_run_id
            _run_token = set_current_run_id(request.run_id)
        except Exception:
            _run_token = None
        try:
            from app.application.agent_kernel.runtime_context import bind_runtime_context
            with bind_runtime_context({**request.runtime_context, "run_id": request.run_id,
                                       "permission_mode": request.permission_mode}):
                _result_box["raw"] = dispatch_fn(tool_name, request.args)
        except Exception as exc:  # noqa: BLE001 — surfaced to the model as tool error
            _result_box["raw"] = {"ok": False, "text": f"ERROR: {exc}", "error": str(exc)}
        finally:
            if _run_token is not None:
                try:
                    from app.application.code_agent.tools import reset_current_run_id
                    reset_current_run_id(_run_token)
                except Exception:
                    pass

    _runner()

    raw = _result_box.get("raw", {"ok": False, "text": "ERROR: tool returned no result", "error": "no_result"})

    raw = ensure_tool_result(raw, source=f"tool {tool_name!r}")
    try:
        _remember_written_script(request, raw)
    except Exception:
        logger.warning("written script classification failed", exc_info=True)

    # Normalise: callers expect a "text" key for LLM feedback
    if "text" not in raw:
        import json as _json
        raw = {**raw, "text": _json.dumps(raw, ensure_ascii=False)}

    # 5. Truncate text output
    text = raw.get("text", "")
    if isinstance(text, str) and len(text) > max_chars:
        raw = {**raw, "text": text[:max_chars] + _TRUNCATION_SUFFIX}

    # 6. Emit audit event
    status = "ok" if raw["ok"] else "error"
    _emit_executed(request, raw, status)

    return ToolExecutionResult(
        status=status,
        output=raw,
        error=raw.get("error") if status == "error" else None,
    )


def _emit_executed(req: ToolExecutionRequest, result: dict, status: str) -> None:
    try:
        from app.application.event_bus import runtime as _eb
        _eb.emit_event(
            event_type="tool.executed",
            payload={
                "tool_name": req.tool_name,
                "agent_id": req.agent_id,
                "source": req.source,
                "project_scope_id": req.project_scope_id,
                "run_id": req.run_id,
                "workflow_id": req.workflow_id,
                "step_id": req.step_id,
                "status": status,
                "ok": result["ok"],
                "success": result["ok"],
                "error": result.get("error"),
            },
        )
    except Exception as exc:
        logger.debug("tool.executed event emission failed", exc_info=exc)
