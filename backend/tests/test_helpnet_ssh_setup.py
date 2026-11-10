"""Typed SSH readiness must pause through Workflow without weakening identity."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from app.application.it_ops import helpnet_diagnostics, helpnet_mcp
from app.infrastructure.it_ops import support

DEVICE = "client-" + "a" * 24
TARGET = {"address": "10.203.77.133", "hostname": "HN-W11-LAB", "host_key": "ssh-ed25519 test"}


@pytest.mark.parametrize("reason", ["operator_profile_missing", "operator_key_missing", "host_key_missing"])
def test_missing_setup_never_starts_ssh(tmp_path: Path, monkeypatch, reason):
    target = dict(TARGET)
    monkeypatch.setattr(support, "target", lambda _device: dict(target))
    monkeypatch.delenv("ELIRA_HELPNET_OPERATOR_ROOT", raising=False)
    monkeypatch.delenv("ELIRA_HELPNET_SSH_ROOT", raising=False)
    monkeypatch.setattr(helpnet_mcp, "_execute", lambda *a, **k: pytest.fail("unprepared SSH dispatched"))
    if reason != "operator_profile_missing":
        monkeypatch.setenv("ELIRA_HELPNET_SSH_ROOT", str(tmp_path))
    if reason == "host_key_missing":
        directory = tmp_path / DEVICE
        directory.mkdir()
        (directory / "identity").write_text("test-only fixture", encoding="ascii")
        target["host_key"] = None
    with pytest.raises(helpnet_mcp.SshSetupRequired) as raised:
        helpnet_mcp.probe(DEVICE, "powershell", {"script": "hostname"})
    assert raised.value.code == reason


def test_worker_preserves_typed_setup_metadata(monkeypatch):
    def reject(*_args):
        raise helpnet_mcp.SshSetupRequired("host_key_missing")
    monkeypatch.setattr(helpnet_mcp, "probe", reject)
    incoming = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                     "params": {"name": "powershell", "arguments": {"script": "hostname"}}}) + "\n")
    outgoing = io.StringIO()
    helpnet_mcp.serve(DEVICE, incoming, outgoing)
    result = json.loads(outgoing.getvalue())["result"]
    assert result["isError"] is True
    assert result["_meta"] == {"helpnet/ssh_setup": "host_key_missing"}


@pytest.mark.parametrize("metadata,typed", [
    ({"helpnet/ssh_setup": "host_key_missing"}, True),
    ({"helpnet/ssh_setup": "unrecognized_reason"}, False),
    ({"helpnet/ssh_setup": []}, False),
    ({}, False),
])
def test_transport_classifies_metadata_not_message(monkeypatch, metadata, typed):
    stopped = []
    class Client:
        def __init__(self, *args, **kwargs):
            pass
        def start(self):
            pass
        def call_tool(self, *args):
            return {"isError": True, "_meta": metadata,
                    "content": [{"type": "text", "text": "Для ПК требуется проверенный SSH host key."}]}
        def stop(self):
            stopped.append(True)
    monkeypatch.setattr(helpnet_diagnostics, "McpClient", Client)
    monkeypatch.setattr(support, "target", lambda _device: dict(TARGET))
    error_type = helpnet_mcp.SshSetupRequired if typed else support.Rejected
    with pytest.raises(error_type):
        helpnet_diagnostics.invoke(DEVICE, "powershell", {"script": "hostname"})
    assert stopped == [True]
    assert DEVICE not in helpnet_diagnostics._clients


def test_setup_request_uses_input_without_credentials():
    result = helpnet_diagnostics.ssh_setup_request(helpnet_mcp.SshSetupRequired("host_key_missing"))
    assert result["ok"] is False and result["status"] == "needs_input"
    request = result["request"]
    assert request["kind"] == "input" and request["sensitive"] is False
    assert set(request["schema"]["properties"]) == {"ready"}
    assert request["schema"]["properties"]["ready"]["enum"] == ["Подготовлено"]


def test_setup_request_pauses_the_canonical_agent_with_resumable_journal(tmp_path, monkeypatch):
    from app.application.agent_kernel.executor import ToolExecutionResult
    from app.application.code_agent import agent_loop
    from app.application.code_agent.run_journal import RunJournal

    run_id = "helpnet-ssh-setup-paused"
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "journals"))
    calls = []
    def execute(*args, **kwargs):
        calls.append(True)
        output = helpnet_diagnostics.ssh_setup_request(helpnet_mcp.SshSetupRequired("host_key_missing"))
        return ToolExecutionResult(status="error", output=output)
    def chat(**kwargs):
        assert not calls, "model retried a permanent setup refusal instead of pausing"
        return {"message": {"content": "", "tool_calls": [{"function": {
            "name": "read_file", "arguments": {"path": "state.txt"}}}]}}
    monkeypatch.setattr(agent_loop, "_kernel_exec", execute)
    events = list(agent_loop.stream_code_agent(
        user_message="Проверь подключение выбранного ПК.", project_root=tmp_path, run_id=run_id,
        chat_fn=chat, base_tools=["read_file"], auto_remember=False, permission_mode="bypass",
        pause_for_workflow_request=True,
    ))
    assert len(calls) == 1
    assert any(e["type"] == "workflow_request" and e["status"] == "needs_input" for e in events)
    assert events[-1]["type"] == "done" and events[-1]["stop_reason"] == "workflow_request"
    assert events[-1]["resumable"] is True
    assert RunJournal.load(run_id).state["resumable"] is True
