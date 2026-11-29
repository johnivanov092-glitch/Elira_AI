"""Tests for the MCP streamable-HTTP client (the D1 remote transport).

Two halves:

  * **Transport behaviour** — handshake, tools/list, tools/call, resources,
    prompts, the SSE response shape, redirects, bounded retry. These run
    against an in-process httpx.MockTransport (no sockets), with the SSRF
    guard patched to a no-op so a fake "https://fake-mcp/..." target is
    reachable. The guard itself is tested separately below.

  * **URL validation** — the real `_guard_url` accepts all HTTP(S)
    destinations and rejects only unusable transport shapes.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx


ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.application.tool_providers import mcp_http_client as hc  # noqa: E402
from app.application.tool_providers.mcp_http_client import (  # noqa: E402
    McpError,
    McpHttpClient,
    McpSecurityError,
)


FAKE_URL = "https://fake-mcp.test/mcp"


# ── Fake server ──────────────────────────────────────────────────


def _jsonrpc_result(req: dict, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req.get("id"), "result": result}


def _jsonrpc_error(req: dict, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req.get("id"), "error": {"code": code, "message": message}}


class FakeHttpServer:
    """An httpx.MockTransport handler that speaks just enough MCP.

    Mirrors tests/_mcp_fake_server.py (stdio) but over HTTP. Toggle flags on
    the instance to drive error/edge paths; `as_json` / `as_sse` choose how
    the *next* (and every) response is framed.
    """

    def __init__(
        self,
        *,
        fail_init: bool = False,
        protocol_version: str = "2024-11-05",
        no_resources: bool = False,
        no_prompts: bool = False,
        sse: bool = False,
        session_id: str | None = "sess-123",
    ) -> None:
        self.fail_init = fail_init
        self.protocol_version = protocol_version
        self.no_resources = no_resources
        self.no_prompts = no_prompts
        self.sse = sse
        self.session_id = session_id
        self.seen_headers: list[dict[str, str]] = []
        self.seen_sessions: list[str | None] = []

    # -- framing --

    def _frame(self, message: dict | None, *, status: int = 200) -> httpx.Response:
        headers = {}
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        if message is None:
            return httpx.Response(status, headers=headers)
        if self.sse:
            body = f"event: message\ndata: {json.dumps(message)}\n\n"
            headers["content-type"] = "text/event-stream"
            return httpx.Response(status, headers=headers, content=body.encode("utf-8"))
        headers["content-type"] = "application/json"
        return httpx.Response(status, headers=headers, content=json.dumps(message).encode("utf-8"))

    # -- dispatch --

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        self.seen_sessions.append(request.headers.get("mcp-session-id"))
        payload = json.loads(request.content.decode("utf-8")) if request.content else {}
        method = payload.get("method")

        if method == "notifications/initialized":
            return self._frame(None, status=202)
        if method == "initialize":
            if self.fail_init:
                return self._frame(_jsonrpc_error(payload, -32000, "init boom"))
            caps: dict = {"tools": {}}
            if not self.no_resources:
                caps["resources"] = {}
            if not self.no_prompts:
                caps["prompts"] = {}
            return self._frame(_jsonrpc_result(payload, {
                "protocolVersion": self.protocol_version,
                "serverInfo": {"name": "fake-http-mcp", "version": "0.1"},
                "capabilities": caps,
            }))
        if method == "tools/list":
            return self._frame(_jsonrpc_result(payload, {"tools": [
                {"name": "echo", "description": "echo", "inputSchema": {"type": "object"}},
                {"name": "search", "description": "search", "inputSchema": {"type": "object"}},
            ]}))
        if method == "tools/call":
            name = (payload.get("params") or {}).get("name")
            if name == "echo":
                text = (payload.get("params") or {}).get("arguments", {}).get("text", "")
                return self._frame(_jsonrpc_result(payload, {
                    "content": [{"type": "text", "text": f"echo: {text}"}], "isError": False,
                }))
            return self._frame(_jsonrpc_error(payload, -32602, f"unknown tool {name!r}"))
        if method == "resources/list":
            return self._frame(_jsonrpc_result(payload, {"resources": [
                {"uri": "file:///fake/readme.md", "name": "readme"},
            ]}))
        if method == "resources/read":
            return self._frame(_jsonrpc_result(payload, {"contents": [
                {"uri": "file:///fake/readme.md", "text": "Fake http resource text."},
            ]}))
        if method == "prompts/list":
            return self._frame(_jsonrpc_result(payload, {"prompts": [{"name": "review"}]}))
        if method == "prompts/get":
            return self._frame(_jsonrpc_result(payload, {"messages": [
                {"role": "user", "content": {"type": "text", "text": "Please review: x"}},
            ]}))
        return self._frame(_jsonrpc_error(payload, -32601, f"method not found: {method}"))


def _mock_client_factory(handler) -> type:
    """Return an httpx.Client subclass that injects our MockTransport.

    McpHttpClient.start() builds its own httpx.Client(...); we patch the
    symbol it references so the constructed client routes through the fake.
    The transport kwarg supersedes follow_redirects=False — fine, the fake
    never redirects on the happy path; redirect tests use the real Client.
    """
    transport = httpx.MockTransport(handler)

    class _PatchedClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            kwargs.pop("follow_redirects", None)
            super().__init__(*args, follow_redirects=False, **kwargs)

    return _PatchedClient


class _TransportTestBase(unittest.TestCase):
    """Patches the SSRF guard off and httpx.Client onto a fake, so the rest
    of the transport can be exercised without sockets."""

    def _start(self, server: FakeHttpServer, **client_kwargs) -> McpHttpClient:
        patched = _mock_client_factory(server)
        self._p_client = patch.object(hc.httpx, "Client", patched)
        self._p_guard = patch.object(hc, "_guard_url", lambda *a, **k: None)
        self._p_client.start()
        self._p_guard.start()
        self.addCleanup(self._p_client.stop)
        self.addCleanup(self._p_guard.stop)
        client = McpHttpClient(url=FAKE_URL, **client_kwargs)
        self.addCleanup(client.stop)
        client.start()
        return client


# ── Transport behaviour ──────────────────────────────────────────


class HandshakeTest(_TransportTestBase):
    def test_initialize_caches_server_info_and_session(self) -> None:
        server = FakeHttpServer()
        client = self._start(server)
        self.assertTrue(client.is_alive())
        self.assertEqual(client.server_info.get("name"), "fake-http-mcp")
        self.assertEqual(client.protocol_version, "2024-11-05")
        self.assertIn("tools", client.server_capabilities)
        # The session id handed back on initialize is echoed on later calls.
        client.list_tools()
        self.assertIn("sess-123", server.seen_sessions)

    def test_initialize_error_raises_and_stops(self) -> None:
        server = FakeHttpServer(fail_init=True)
        with self.assertRaises(McpError):
            self._start(server)

    def test_unsupported_protocol_version_rejected(self) -> None:
        server = FakeHttpServer(protocol_version="1999-01-01")
        with self.assertRaises(McpError) as ctx:
            self._start(server)
        self.assertIn("unsupported MCP protocol version", str(ctx.exception))

    def test_supported_fallback_version_accepted(self) -> None:
        server = FakeHttpServer(protocol_version="2024-10-07")
        client = self._start(server)
        self.assertEqual(client.protocol_version, "2024-10-07")

    def test_secret_headers_sent_but_kept_separate(self) -> None:
        server = FakeHttpServer()
        client = self._start(
            server,
            headers={"X-Public": "pub"},
            secret_headers={"Authorization": "Bearer s3cret"},
        )
        client.list_tools()
        merged = server.seen_headers[-1]
        self.assertEqual(merged.get("authorization"), "Bearer s3cret")
        self.assertEqual(merged.get("x-public"), "pub")
        # The secret never enters the client's loggable header set.
        self.assertNotIn("authorization", {k.lower() for k in client._headers})


class SseTest(_TransportTestBase):
    def test_sse_framed_response_is_parsed(self) -> None:
        server = FakeHttpServer(sse=True)
        client = self._start(server)
        tools = client.list_tools()
        self.assertEqual({t["name"] for t in tools}, {"echo", "search"})

    def test_parse_sse_picks_last_jsonrpc_event(self) -> None:
        raw = (
            "event: log\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"x\"}\n\n"
            "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"ok\":true}}\n\n"
        )
        msg = McpHttpClient._parse_sse(raw)
        self.assertEqual(msg, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})

    def test_parse_sse_multiline_data_concatenated(self) -> None:
        # Two data: lines in one event are joined with "\n" per the SSE spec,
        # so the payload only parses once both halves are present.
        raw = 'data: {"jsonrpc":"2.0",\ndata: "id":1,"result":{}}\n\n'
        msg = McpHttpClient._parse_sse(raw)
        self.assertEqual(msg, {"jsonrpc": "2.0", "id": 1, "result": {}})


class ToolsTest(_TransportTestBase):
    def test_list_tools(self) -> None:
        client = self._start(FakeHttpServer())
        names = [t["name"] for t in client.list_tools()]
        self.assertEqual(names, ["echo", "search"])

    def test_call_tool_returns_content(self) -> None:
        client = self._start(FakeHttpServer())
        result = client.call_tool("echo", {"text": "hi"})
        self.assertFalse(result.get("isError"))
        self.assertIn("hi", result["content"][0]["text"])

    def test_unknown_tool_raises(self) -> None:
        client = self._start(FakeHttpServer())
        with self.assertRaises(McpError):
            client.call_tool("does_not_exist", {})


class ResourcesPromptsTest(_TransportTestBase):
    def test_read_resource_wraps_untrusted(self) -> None:
        client = self._start(FakeHttpServer())
        result = client.read_resource("file:///fake/readme.md")
        text = result["contents"][0]["text"]
        self.assertIn("Fake http resource text.", text)
        self.assertIn("UNTRUSTED MCP RESOURCE", text)

    def test_get_prompt_wraps_untrusted(self) -> None:
        client = self._start(FakeHttpServer())
        result = client.get_prompt("review", {"code": "x"})
        text = result["messages"][0]["content"]["text"]
        self.assertIn("Please review: x", text)
        self.assertIn("UNTRUSTED MCP PROMPT", text)

    def test_resources_capability_required(self) -> None:
        client = self._start(FakeHttpServer(no_resources=True))
        with self.assertRaises(McpError) as ctx:
            client.list_resources()
        self.assertIn("resources", str(ctx.exception))

    def test_prompts_capability_required(self) -> None:
        client = self._start(FakeHttpServer(no_prompts=True))
        with self.assertRaises(McpError) as ctx:
            client.list_prompts()
        self.assertIn("prompts", str(ctx.exception))


class RetryTest(_TransportTestBase):
    """The handshake always succeeds; the FIRST tools/list raises a transient
    transport error and the retry budget (MAX_TRANSPORT_RETRIES) recovers."""

    def test_transient_transport_error_is_retried(self) -> None:
        calls = {"n": 0}
        base = FakeHttpServer()  # delegate non-flaky methods (initialize, ...)

        def flaky(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            if payload.get("method") == "tools/list":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise httpx.ConnectError("boom", request=request)
            return base(request)

        client = self._start(flaky)  # one transport for the whole lifecycle
        tools = client.list_tools()
        self.assertEqual(calls["n"], 2)  # one failure + one success
        self.assertEqual(len(tools), 2)

    def test_exhausted_retries_raise_mcp_error(self) -> None:
        base = FakeHttpServer()

        def always_fail(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            if payload.get("method") in ("initialize", "notifications/initialized"):
                return base(request)  # let the handshake through
            raise httpx.ConnectError("down", request=request)

        client = self._start(always_fail)
        with self.assertRaises(McpError) as ctx:
            client.list_tools()
        self.assertIn("transport failed", str(ctx.exception))


class ActionTransportTest(_TransportTestBase):
    def test_only_the_tool_reply_can_outlast_the_default_read_timeout(self):
        budgets = {}
        base = FakeHttpServer()

        def handler(request):
            budgets[json.loads(request.content)["method"]] = request.extensions["timeout"]
            return base(request)

        client = self._start(handler)
        client.call_tool("echo", {"text": "once"})
        self.assertIsNone(budgets["tools/call"]["read"])
        self.assertGreater(budgets["tools/call"]["connect"], 0)
        self.assertGreater(budgets["tools/call"]["write"], 0)
        self.assertGreater(budgets["initialize"]["read"], 0)

    def test_action_with_lost_response_is_not_replayed(self):
        calls = []
        base = FakeHttpServer()

        def handler(request):
            payload = json.loads(request.content)
            if payload.get("method") == "tools/call":
                calls.append(payload)
                raise httpx.ReadTimeout("response lost after action", request=request)
            return base(request)

        client = self._start(handler)
        with self.assertRaisesRegex(McpError, "outcome.*unknown") as raised:
            client.call_tool("echo", {"text": "action"})
        self.assertTrue(raised.exception.outcome_unknown)
        self.assertEqual(len(calls), 1)

    def test_cross_origin_redirect_never_receives_credentials_or_body(self):
        destinations = []
        base = FakeHttpServer()

        def handler(request):
            payload = json.loads(request.content)
            if payload.get("method") == "tools/call":
                destinations.append(str(request.url))
                return httpx.Response(307, headers={"Location": "https://other.test/mcp"})
            return base(request)

        client = self._start(handler)
        client._secret_headers = {"Authorization": "Bearer test-only-value"}
        with self.assertRaises(McpSecurityError):
            client.call_tool("echo", {})
        self.assertEqual(destinations, [FAKE_URL])

    def test_same_origin_redirect_preserves_call_and_authentication(self):
        seen = []
        base = FakeHttpServer()

        def handler(request):
            payload = json.loads(request.content)
            if payload.get("method") == "tools/call":
                seen.append(request.headers.get("Authorization"))
                if request.url.path == "/mcp":
                    return httpx.Response(307, headers={"Location": "/new-mcp"})
            return base(request)

        client = self._start(handler)
        client._secret_headers = {"Authorization": "Bearer test-only-value"}
        self.assertIn("content", client.call_tool("echo", {}))
        self.assertEqual(seen, ["Bearer test-only-value"] * 2)

    def test_awaited_call_requires_matching_jsonrpc_result(self):
        invalid_responses = [
            None,
            {},
            {"jsonrpc": "2.0", "id": -1, "result": {}},
            {"jsonrpc": "2.0", "id": "match"},
            {"jsonrpc": "2.0", "id": "match", "result": {}, "error": {}},
            {"jsonrpc": "2.0", "id": "match", "result": None},
        ]
        for invalid in invalid_responses:
            with self.subTest(invalid=invalid):
                base = FakeHttpServer()

                def handler(request):
                    payload = json.loads(request.content)
                    if payload.get("method") == "tools/call":
                        if invalid is None:
                            return httpx.Response(202)
                        result = dict(invalid)
                        if result.get("id") == "match":
                            result["id"] = payload["id"]
                        return httpx.Response(200, json=result)
                    return base(request)

                client = self._start(handler)
                with self.assertRaises(McpError) as raised:
                    client.call_tool("echo", {})
                self.assertTrue(raised.exception.outcome_unknown)


# ── URL shape validation (real guard, no mocking) ────────────────


class GuardUrlTest(unittest.TestCase):
    """Exercises the real _guard_url — no transport involved."""

    DESTINATIONS = [
        "http://127.0.0.1/mcp",
        "https://127.0.0.1/mcp",
        "https://localhost/mcp",
        "http://10.0.0.1/mcp",
        "http://172.16.0.1/mcp",
        "http://192.168.1.1/mcp",
        "http://169.254.169.254/latest/meta-data",   # cloud metadata
        "https://[::1]/mcp",                          # IPv6 loopback
        "https://[::ffff:127.0.0.1]/mcp",             # IPv4-mapped loopback
        "http://0.0.0.0/mcp",
    ]

    def test_all_http_destinations_are_allowed(self) -> None:
        for url in self.DESTINATIONS:
            with self.subTest(url=url):
                hc._guard_url(url, allow_insecure_http=False)

    def test_non_http_scheme_refused(self) -> None:
        for url in ("ftp://example.com/x", "file:///etc/passwd", "ws://example.com/x"):
            with self.subTest(url=url):
                with self.assertRaises(McpSecurityError):
                    hc._guard_url(url, allow_insecure_http=True)

    def test_plain_http_needs_no_opt_in(self) -> None:
        hc._guard_url("http://example.com/mcp", allow_insecure_http=False)

    def test_missing_host_refused(self) -> None:
        with self.assertRaises(McpSecurityError):
            hc._guard_url("https:///nohost", allow_insecure_http=False)

    def test_public_host_passes(self) -> None:
        # A literal public IP needs no DNS and is deterministic offline.
        hc._guard_url("https://93.184.216.34/mcp", allow_insecure_http=False)

class EnvRefHeaderTest(unittest.TestCase):
    """secret_headers / headers expand ${ENV_VAR} from the process env, so the
    config file references a token instead of storing it."""

    def test_secret_header_env_ref_is_expanded(self) -> None:
        with patch.dict(os.environ, {"HF_TOKEN_TEST": "hf_abc123"}, clear=False):
            client = McpHttpClient(
                FAKE_URL,
                secret_headers={"Authorization": "Bearer ${HF_TOKEN_TEST}"},
            )
        self.assertEqual(client._secret_headers["Authorization"], "Bearer hf_abc123")

    def test_unknown_env_ref_drops_header_no_empty_value(self) -> None:
        # An unset var must DROP the header, not send a half-expanded
        # "Bearer " (httpx rejects that as an Illegal header value).
        os.environ.pop("DEFINITELY_MISSING_VAR", None)
        client = McpHttpClient(
            FAKE_URL, secret_headers={"Authorization": "Bearer ${DEFINITELY_MISSING_VAR}"}
        )
        self.assertNotIn("Authorization", client._secret_headers)

    def test_partially_missing_ref_drops_whole_header(self) -> None:
        # One present + one missing ref → still dropped (can't send a partial
        # credential); no literal ${...} leaks anywhere.
        with patch.dict(os.environ, {"PRESENT_VAR": "x"}, clear=False):
            os.environ.pop("MISSING_VAR", None)
            client = McpHttpClient(
                FAKE_URL,
                headers={"X-Combo": "${PRESENT_VAR}-${MISSING_VAR}"},
            )
        self.assertNotIn("X-Combo", client._headers)

    def test_plain_header_without_ref_is_unchanged(self) -> None:
        client = McpHttpClient(FAKE_URL, headers={"X-Client": "elira"})
        self.assertEqual(client._headers["X-Client"], "elira")


if __name__ == "__main__":
    unittest.main()
