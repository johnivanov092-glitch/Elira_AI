"""Minimal MCP (Model Context Protocol) stdio client.

Speaks JSON-RPC 2.0 over a child process's stdin/stdout pipes — the
transport every "local" MCP server (github, slack, postgres, ...)
ships with. HTTP transport is out of scope for this first pass.

Lifecycle:
    client = McpClient(command="npx", args=["-y", "@modelcontextprotocol/server-github"])
    client.start()                     # spawns subprocess + reader thread + handshake
    schemas = client.list_tools()      # tools/list — list of MCP tool descriptors
    resources = client.list_resources()
    resource = client.read_resource("file:///...")
    prompts = client.list_prompts()
    prompt = client.get_prompt("code_review", {"code": "..."})
    result = client.call_tool(name, args)
    client.stop()                      # closes stdin → server exits → reader thread joins

Thread model:
    One background reader thread per client, blocked on subprocess.stdout.readline().
    Every response carries the request `id`; the reader resolves a per-id
    threading.Event so the requester wakes up. Notifications (no `id`)
    are currently logged-and-dropped — we don't subscribe to any.

What we deliberately DON'T implement yet:
    * server-initiated requests (sampling, roots)
    * progress notifications
    * HTTP/SSE transport
These can grow on top of this client without changing its contract.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

from app.application.tool_providers.mcp_sanitize import (
    DEFAULT_CONTEXT_RESULT_LIMIT,
    sanitize_prompt_messages as _sanitize_prompt_messages,
    sanitize_resource_contents as _sanitize_resource_contents,
)
from app.application.code_agent.tools._shell import (
    _kill_proc_tree,
    _new_process_group_kwargs,
    register_run_process,
    unregister_run_process,
)


logger = logging.getLogger(__name__)


def _resolve_launch_argv(command: str, args: list[str]) -> list[str]:
    """Build the Popen argv for a stdio MCP server, robust on Windows.

    CreateProcess can't find a bare command name like "npx"/"uvx" and can't
    execute .cmd/.bat shims (npx.cmd) directly. Resolve through PATH
    (shutil.which honours PATHEXT, so "npx" -> "...\\npx.cmd") and wrap batch
    shims in `cmd /c`. On POSIX, which returns a real executable and no wrapper
    is added; if resolution fails we fall back to the bare command so the
    caller's FileNotFoundError handling still fires.
    """
    resolved = shutil.which(command) or command
    if sys.platform == "win32" and resolved.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", resolved, *args]
    return [resolved, *args]


# JSON-RPC protocol version is fixed for MCP.
JSONRPC_VERSION = "2.0"
# MCP protocol version we negotiate. 2024-11-05 is the spec used by
# the publicly-available reference servers (github, slack, postgres,
# filesystem) at the time this client was written.
MCP_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = (MCP_PROTOCOL_VERSION, "2024-10-07")

# Time we'll wait for a response to a given request before giving up.
# Server start-up itself can be slow (npm fetching a package the first
# time), so the initialize handshake gets a generous timeout.
DEFAULT_REQUEST_TIMEOUT = 30.0
INITIALIZE_TIMEOUT = 120.0
# DEFAULT_CONTEXT_RESULT_LIMIT is imported from mcp_sanitize (shared with the
# HTTP transport); re-exported above so existing `from mcp_client import ...`
# call sites keep working.


class McpError(Exception):
    """Raised on protocol-level failures (timeout, JSON-RPC error
    response, server crash). The MCP **provider** wraps these into
    `{"text": "ERROR: ..."}` so they never bubble out of dispatch."""

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


@dataclass
class _PendingRequest:
    event: threading.Event = field(default_factory=threading.Event)
    response: Optional[dict[str, Any]] = None


class McpClient:
    """One client = one MCP server subprocess.

    Construction is cheap; the subprocess is spawned by .start(). Each
    instance owns:
      * the Popen object
      * a background thread reading stdout line-by-line
      * a dict of in-flight request_id → _PendingRequest
    """

    def __init__(
        self,
        command: str,
        args: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
        *,
        cwd: Optional[str] = None,
    ) -> None:
        self._command = command
        self._args = list(args or [])
        self._env = env  # passed to Popen; None → inherit
        self._cwd = cwd
        self._proc: Optional[subprocess.Popen[str]] = None
        self._reader: Optional[threading.Thread] = None
        self._pending: dict[int, _PendingRequest] = {}
        self._pending_lock = threading.Lock()
        self._stdout_lock = threading.Lock()  # serializes writes to stdin
        self._next_id = 1
        self._id_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stopped = False
        self._run_id = ""
        # Cached after initialize so callers can introspect.
        self.server_info: dict[str, Any] = {}
        self.server_capabilities: dict[str, Any] = {}
        self.protocol_version: str = MCP_PROTOCOL_VERSION

    # ── Lifecycle ───────────────────────────────────────────────

    def start(self) -> None:
        """Spawn the subprocess + reader thread + run the initialize
        handshake. Raises McpError on any failure (process didn't start,
        handshake timed out, server returned an error)."""
        # Build env: by default inherit current; merge user-provided.
        import os
        full_env = dict(os.environ)
        if self._env:
            full_env.update(self._env)

        # Robust Windows launch (npx/uvx, .cmd shims) — see _resolve_launch_argv.
        argv = _resolve_launch_argv(self._command, list(self._args))

        with self._lifecycle_lock:
            if self._stopped:
                raise McpError("server stopped before start")
            if self._proc is not None:
                return
            try:
                self._proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    # MCP framing is UTF-8 JSON — force it, else text=True decodes with
                    # the Windows ANSI default (cp1251) and mangles non-ASCII payloads.
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,  # line-buffered
                    env=full_env,
                    cwd=self._cwd,
                    **_new_process_group_kwargs(),
                )
            except FileNotFoundError:
                raise McpError(f"command not found: {self._command!r}")
            except OSError as exc:
                raise McpError(f"failed to spawn {self._command!r}: {exc}")

            self._run_id = register_run_process(self._proc)

        self._reader = threading.Thread(
            target=self._read_loop,
            name=f"mcp-reader-{self._command}",
            daemon=True,
        )
        self._reader.start()

        # P9.2B: continuously drain stderr so the pipe never fills and blocks the
        # server. A bounded tail is kept for diagnostics; reading continues past
        # the cap (discarding) rather than stopping — stopping would deadlock.
        self._stderr_tail = []
        self._stderr_chars = 0
        self._stderr_reader = threading.Thread(
            target=self._drain_stderr,
            name=f"mcp-stderr-{self._command}",
            daemon=True,
        )
        self._stderr_reader.start()

        # MCP initialize handshake.
        try:
            init_response = self._request(
                method="initialize",
                params={
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "elira", "version": "0.1"},
                },
                timeout=INITIALIZE_TIMEOUT,
            )
        except McpError:
            # Failed to handshake — kill subprocess so we don't leak.
            self.stop()
            raise

        # A JSON-RPC server can reply with an "error" envelope to the
        # initialize call (bad protocolVersion, etc.). Treat that as
        # a handshake failure, otherwise the client would happily
        # proceed against a server that explicitly refused it.
        if "error" in init_response:
            err = init_response["error"] or {}
            msg = err.get("message", "?") if isinstance(err, dict) else "?"
            self.stop()
            raise McpError(f"server rejected initialize: {msg}")

        result = init_response.get("result", {}) or {}
        negotiated = str(result.get("protocolVersion") or "")
        if negotiated not in SUPPORTED_PROTOCOL_VERSIONS:
            self.stop()
            raise McpError(
                "unsupported MCP protocol version "
                f"{negotiated!r}; supported={list(SUPPORTED_PROTOCOL_VERSIONS)!r}"
            )
        self.protocol_version = negotiated
        self.server_info = result.get("serverInfo", {}) or {}
        self.server_capabilities = result.get("capabilities", {}) or {}

        # Per spec, client must send `notifications/initialized` after
        # the initialize handshake succeeds. No response expected.
        self._notify("notifications/initialized", {})

    def _drain_stderr(self) -> None:
        """Drain the child's stderr continuously (P9.2B).

        If stderr is piped but never read, the pipe buffer fills and the server
        blocks. This reads every line until EOF, keeping only a bounded tail for
        diagnostics and discarding the rest — but it never stops reading after the
        cap, which would re-introduce the deadlock.
        """
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        cap = 8000
        if not hasattr(self, "_stderr_tail"):
            self._stderr_tail = []
            self._stderr_chars = 0
        try:
            for line in proc.stderr:  # blocks per line until EOF
                self._stderr_tail.append(line)
                self._stderr_chars += len(line)
                while self._stderr_chars > cap and len(self._stderr_tail) > 1:
                    self._stderr_chars -= len(self._stderr_tail.pop(0))
        except Exception:
            pass

    def stop(self) -> None:
        """Tear the subprocess down. Idempotent and safe to call from
        any thread."""
        with self._lifecycle_lock:
            if self._stopped:
                return
            self._stopped = True
            proc = self._proc
            run_id, self._run_id = self._run_id, ""
        if proc is None:
            return
        # Closing stdin signals shutdown to most MCP servers.
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        # Give the server a moment to exit cleanly.
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc)
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        unregister_run_process(run_id, proc)
        # Reader thread should exit on EOF; daemon=True so we don't
        # care if it takes a beat extra.
        # Wake up any pending requesters with an error.
        with self._pending_lock:
            for pending in self._pending.values():
                if pending.response is None:
                    pending.response = {
                        "jsonrpc": JSONRPC_VERSION,
                        "id": -1,
                        "error": {"code": -32000, "message": "server stopped"},
                    }
                pending.event.set()
            self._pending.clear()

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    # ── Public API ──────────────────────────────────────────────

    def list_tools(self) -> list[dict[str, Any]]:
        """Returns the MCP `tools/list` result as a list of dicts with
        keys: name, description, inputSchema."""
        response = self._request("tools/list", {})
        result = response.get("result") or {}
        tools = result.get("tools") or []
        return [t for t in tools if isinstance(t, dict)]

    def list_resources(self, *, cursor: str | None = None) -> dict[str, Any]:
        """Return the MCP resources/list result.

        Raises McpError if the server did not negotiate the resources
        capability. The return shape is the JSON-RPC result body:
        {"resources": [...], "nextCursor": "..."}.
        """
        self._require_capability("resources")
        params = {"cursor": cursor} if cursor else {}
        result = self._request_result("resources/list", params)
        resources = [r for r in (result.get("resources") or []) if isinstance(r, dict)]
        out: dict[str, Any] = {"resources": resources}
        if result.get("nextCursor"):
            out["nextCursor"] = result.get("nextCursor")
        self._audit("mcp.resources.list", {"count": len(resources)})
        return out

    def list_resource_templates(self, *, cursor: str | None = None) -> dict[str, Any]:
        """Return the MCP resources/templates/list result."""
        self._require_capability("resources")
        params = {"cursor": cursor} if cursor else {}
        result = self._request_result("resources/templates/list", params)
        templates = [r for r in (result.get("resourceTemplates") or []) if isinstance(r, dict)]
        out: dict[str, Any] = {"resourceTemplates": templates}
        if result.get("nextCursor"):
            out["nextCursor"] = result.get("nextCursor")
        self._audit("mcp.resources.templates.list", {"count": len(templates)})
        return out

    def read_resource(self, uri: str, *, max_chars: int = DEFAULT_CONTEXT_RESULT_LIMIT) -> dict[str, Any]:
        """Read a resource and return bounded, untrusted-marked contents."""
        self._require_capability("resources")
        clean_uri = str(uri or "").strip()
        if not clean_uri:
            raise McpError("resource uri is required")
        result = self._request_result("resources/read", {"uri": clean_uri})
        contents, truncated = _sanitize_resource_contents(
            result.get("contents") or [],
            max_chars=max_chars,
            provenance=f"mcp-resource:{clean_uri}",
        )
        self._audit("mcp.resources.read", {"uri": clean_uri, "count": len(contents), "truncated": truncated})
        return {"contents": contents, "truncated": truncated}

    def list_prompts(self, *, cursor: str | None = None) -> dict[str, Any]:
        """Return the MCP prompts/list result."""
        self._require_capability("prompts")
        params = {"cursor": cursor} if cursor else {}
        result = self._request_result("prompts/list", params)
        prompts = [p for p in (result.get("prompts") or []) if isinstance(p, dict)]
        out: dict[str, Any] = {"prompts": prompts}
        if result.get("nextCursor"):
            out["nextCursor"] = result.get("nextCursor")
        self._audit("mcp.prompts.list", {"count": len(prompts)})
        return out

    def get_prompt(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        max_chars: int = DEFAULT_CONTEXT_RESULT_LIMIT,
    ) -> dict[str, Any]:
        """Return a bounded, untrusted-marked prompts/get result."""
        self._require_capability("prompts")
        clean_name = str(name or "").strip()
        if not clean_name:
            raise McpError("prompt name is required")
        params: dict[str, Any] = {"name": clean_name}
        if arguments:
            params["arguments"] = arguments
        result = self._request_result("prompts/get", params)
        messages, truncated = _sanitize_prompt_messages(
            result.get("messages") or [],
            max_chars=max_chars,
            provenance=f"mcp-prompt:{clean_name}",
        )
        out: dict[str, Any] = {"messages": messages, "truncated": truncated}
        if isinstance(result.get("description"), str):
            out["description"] = result.get("description")
        self._audit("mcp.prompts.get", {"name": clean_name, "count": len(messages), "truncated": truncated})
        return out

    @property
    def cwd(self) -> Optional[str]:
        """The server's working folder: relative paths in its results start here."""
        return self._cwd

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Invoke `tools/call` and return the server's result dict
        (the part inside the JSON-RPC `result` envelope, NOT the
        envelope itself).

        No product deadline: a 30 s cut reported "timeout" while a long Blender
        render / Unity build kept running, and the model repeated the
        non-idempotent action. Stop (run cancel → stop_server) and server exit
        wake this waiter with an error, so it cannot hang past either.
        """
        response = self._request(
            "tools/call",
            {"name": tool_name, "arguments": arguments or {}},
            timeout=None,
        )
        if response.get("id") == -1:
            detail = (response.get("error") or {}).get("message", "server disconnected")
            raise McpError(detail, outcome_unknown=True)
        if (
            response.get("jsonrpc") != JSONRPC_VERSION
            or ("result" in response) == ("error" in response)
        ):
            raise McpError("invalid JSON-RPC reply to MCP tool", outcome_unknown=True)
        if "error" in response:
            err = response["error"] or {}
            if not isinstance(err, dict):
                raise McpError("invalid JSON-RPC error from MCP tool", outcome_unknown=True)
            raise McpError(
                f"server rejected tools/call({tool_name!r}): "
                f"{err.get('message', '?')} (code {err.get('code', '?')})"
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise McpError("invalid MCP tool result", outcome_unknown=True)
        return result

    # ── Internals ───────────────────────────────────────────────

    def _next_request_id(self) -> int:
        with self._id_lock:
            rid = self._next_id
            self._next_id += 1
            return rid

    def _send(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.closed:
            raise McpError("server not running")
        # Catch the "process already exited" case BEFORE writing.
        # On Windows a closed pipe doesn't always raise BrokenPipeError
        # synchronously, so a write to a dead child can silently
        # succeed (bytes vanish into the OS buffer) and the requester
        # then waits for a response that's never coming.
        if proc.poll() is not None:
            raise McpError("server process has exited")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._stdout_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise McpError(
                    f"failed to write to server stdin: {exc}",
                    outcome_unknown=payload.get("method") == "tools/call",
                ) from exc

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = DEFAULT_REQUEST_TIMEOUT,
    ) -> dict[str, Any]:
        rid = self._next_request_id()
        pending = _PendingRequest()
        with self._pending_lock:
            self._pending[rid] = pending
        try:
            self._send({
                "jsonrpc": JSONRPC_VERSION,
                "id": rid,
                "method": method,
                "params": params,
            })
            if method == "tools/call":
                from app.application.agent_kernel.runtime_context import provider_stage
                provider_stage(f"MCP stdio: запрос {rid} передан процессу сервера, ожидается ответ.")
            if not pending.event.wait(timeout=timeout):
                raise McpError(f"timeout waiting for response to {method!r} (id={rid})")
            response = pending.response or {}
            return response
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)

    def _request_result(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> dict[str, Any]:
        response = self._request(method, params, timeout=timeout)
        if "error" in response:
            err = response["error"] or {}
            message = err.get("message", "?") if isinstance(err, dict) else "?"
            code = err.get("code", "?") if isinstance(err, dict) else "?"
            raise McpError(f"server rejected {method!r}: {message} (code {code})")
        result = response.get("result") or {}
        return result if isinstance(result, dict) else {}

    def _require_capability(self, capability: str) -> None:
        if capability not in self.server_capabilities:
            raise McpError(f"server does not support {capability!r} capability")

    def _audit(self, event_type: str, payload: dict[str, Any]) -> None:
        try:
            from app.application.event_bus import runtime as event_bus
            event_bus.emit_event(
                event_type=event_type,
                source_agent_id="mcp",
                payload={
                    "protocol_version": self.protocol_version,
                    "server": self.server_info,
                    **payload,
                },
            )
        except Exception:
            pass

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        """Fire-and-forget JSON-RPC notification (no `id`)."""
        try:
            self._send({
                "jsonrpc": JSONRPC_VERSION,
                "method": method,
                "params": params,
            })
        except McpError as exc:
            logger.debug("notify(%r) failed: %s", method, exc)

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        while True:
            try:
                line = proc.stdout.readline()
            except Exception:
                break
            if not line:
                # EOF — server exited. Wake any pending waiters.
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                # Some servers emit log lines on stdout; ignore non-JSON.
                logger.debug("non-JSON line from server: %r", line[:200])
                continue
            if not isinstance(msg, dict):
                continue
            rid = msg.get("id")
            if type(rid) is int:
                with self._pending_lock:
                    pending = self._pending.get(rid)
                if pending is not None:
                    pending.response = msg
                    pending.event.set()
            # else: notification — currently no subscribers.

        # Wake all pending requesters so callers don't hang.
        with self._pending_lock:
            for p in self._pending.values():
                if p.response is None:
                    p.response = {
                        "jsonrpc": JSONRPC_VERSION,
                        "id": -1,
                        "error": {"code": -32000, "message": "server stdout closed"},
                    }
                p.event.set()
