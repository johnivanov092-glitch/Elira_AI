"""Agent entry, identity and memory boundaries using the real registry/executor."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI

from app.api.routes import code_agent_routes as routes, helpnet
from app.application.agent_kernel.executor import ToolExecutionRequest, execute_tool
from app.application.code_agent import loop_helpers, prompts, task_skills
from app.application.code_agent.run_journal import RunJournal
from app.application.it_ops import helpnet_agent, helpnet_diagnostics, helpnet_mcp
from app.application.tool_providers.runtime_registry import build_runtime_tool_registry
from app.infrastructure.it_ops import support
from test_helpnet_support import call

DEVICE = "client-" + "a" * 24
OTHER = "client-" + "b" * 24
RUN = "7" * 32


@pytest.fixture
def devices(tmp_path, monkeypatch):
    monkeypatch.setenv("ELIRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    for device, address, hostname in ((DEVICE, "10.203.77.131", "PC-A"), (OTHER, "10.203.77.132", "PC-B")):
        support.issue(device, hostname, address, hashlib.sha256(b"token").hexdigest())
        support.register(device, "token", address, "1" * 32, hostname, "ssh-ed25519 test")
    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(helpnet.router)
    return app


def test_shared_stream_owns_history_and_persists_evidence(devices, monkeypatch):
    support.observation(OTHER, "PRIVATE-B")
    calls = []
    def agent(**kwargs):
        calls.append(kwargs)
        yield {"type": "run_started", "run_id": kwargs["run_id"]}
        yield {"type": "tool_call", "tool": "ssh_run_ps", "arguments": {"script": "hostname"},
               "ok": True, "result": "PC-A"}
        yield {"type": "final_response", "text": "Verified PC-A"}
        yield {"type": "done", "ok": True, "steps": 1, "stop_reason": "answer"}
    monkeypatch.setattr(routes, "stream_delivery_session", agent)
    monkeypatch.setattr(routes, "_inject_library_context", lambda *a, **k: pytest.fail("global library read"))
    monkeypatch.setattr(routes, "_persona_observation", lambda **k: pytest.fail("support persona learning"))
    response = call(devices, "POST", "/api/code-agent/stream", json={
        "message": "Check TCP", "run_id": RUN, "helpnet_device": DEVICE, "project_root": "C:/private-project",
        "permission_mode": "accept_edits", "auto_remember": True, "session_id": "OTHER-CHAT",
        "conversation_history": [{"role": "user", "content": "PRIVATE-B"}],
        "source_run_ids": ["other"], "history_run_id": "other"})
    assert response.status_code == 200, response.text
    assert '"type": "done"' in response.text
    request = calls[0]
    assert request["auto_remember"] is False
    assert request["permission_mode"] == "accept_edits"
    assert request["session_id"] == "helpnet:" + DEVICE
    assert request["source_run_ids"] == [] and request["history_run_id"] is None
    assert all("Наблюдение Helpnet" not in row["content"] for row in request["conversation_history"] if row["role"] == "user")
    assert helpnet_agent.device_for_root(request["project_root"]) == DEVICE
    assert "PRIVATE-B" not in str(request)
    history = support.history(DEVICE)
    assert [row["kind"] for row in history] == ["registered", "user", "evidence", "assistant"]
    assert "hostname" in history[2]["body"] and "PC-A" in history[2]["body"]
    assert support.latest_agent_run(DEVICE)["finished"] is not None
    assert call(devices, "POST", "/api/code-agent/stream", json={
        "message": "Check TCP", "run_id": RUN, "helpnet_device": DEVICE, "project_root": ""}).status_code == 409


def test_resume_cancel_and_input_require_the_bound_device(devices, monkeypatch):
    prepared = helpnet_agent.prepare(RUN, DEVICE, "diagnose")
    support.finish_agent_run(RUN, DEVICE)
    state = {"resumable": True, "request": {**prepared, "model": "auto", "user_message": "diagnose"}}
    monkeypatch.setattr(RunJournal, "load", lambda *a, **k: SimpleNamespace(state=state))
    monkeypatch.setattr(routes, "stream_resume_session", lambda _run: iter([
        {"type": "run_started", "run_id": RUN},
        {"type": "done", "ok": True, "steps": 1, "stop_reason": "answer"}]))
    for suffix in ("", "?helpnet_device=" + OTHER):
        assert call(devices, "POST", f"/api/code-agent/runs/{RUN}/resume{suffix}").status_code == 403
    assert call(devices, "POST", "/api/code-agent/cancel", json={"run_id": RUN, "helpnet_device": OTHER}).status_code == 403
    assert call(devices, "POST", f"/api/code-agent/runs/{RUN}/input", json={
        "session_id": "helpnet:" + OTHER, "message": "switch host", "request_id": "9" * 32,
        "helpnet_device": DEVICE}).status_code == 403
    assert call(devices, "POST", f"/api/code-agent/runs/{RUN}/resume?helpnet_device={DEVICE}").is_success
    assert call(devices, "POST", "/api/code-agent/cancel", json={"run_id": RUN, "helpnet_device": DEVICE}).is_success
    support.revoke(DEVICE)
    assert call(devices, "POST", f"/api/code-agent/runs/{RUN}/resume?helpnet_device={DEVICE}").status_code == 410


def test_registry_keeps_shared_skills_and_binds_ssh(devices, tmp_path, monkeypatch):
    root = Path(helpnet_agent.prepare(RUN, DEVICE, "network")["project_root"])
    assert call(devices, "POST", "/api/code-agent/stream", json={
        "message": "unbound request", "run_id": "f" * 32, "project_root": str(root)}).status_code == 403
    skills = tmp_path / "shared-skills"
    skill = skills / "new-network" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: new-network\ndescription: TCP diagnostics\n---\nCheck TCP v1", encoding="utf-8")
    monkeypatch.setattr(task_skills, "SKILLS_ROOT", skills)
    monkeypatch.setattr(task_skills, "ensure_skills_root", lambda: skills)
    registry = build_runtime_tool_registry(root)
    assert "ssh_run_ps" in registry.known_tools()
    assert "memory" not in registry.known_tools()
    scoped_schema = next(s["function"] for s in registry.collect_schemas() if s["function"]["name"] == "capability_load")
    assert set(scoped_schema["parameters"]["properties"]["group"]["enum"]) == {"project", "mcp", "resources"}
    assert {"run_bash", "run_server", "glob", "grep", "project_map", "math", "delegate_task", "mcp", "web_fetch", "resource_publish"} <= registry.known_tools()
    activated = registry.dispatch_raw("capability_load", {"group": "project"})
    assert activated["ok"] and activated["already_available"]
    assert "recall" not in activated["activated_tools"]
    assert set(activated["activated_tools"]) <= registry.known_tools()
    ordinary = build_runtime_tool_registry(tmp_path / "ordinary")
    ordinary_schema = next(s["function"] for s in ordinary.collect_schemas() if s["function"]["name"] == "capability_load")
    assert "mcp" in ordinary_schema["parameters"]["properties"]["group"]["enum"]
    for name, args in (("memory", {"action": "search"}), ("library", {}),
                       ("recall", {"action": "index"}), ("capability_load", {"group": "memory"})):
        assert registry.dispatch_raw(name, args)["ok"] is False
    # The owner explicitly chose context separation, not a filesystem sandbox.
    operator_file = tmp_path / "operator-test.txt"
    operator_file.write_text("explicit operator file", encoding="utf-8")
    assert "explicit operator file" in registry.dispatch_raw("read_file", {"path": str(operator_file)})["text"]
    assert "new-network" in task_skills.catalog_context()
    assert "v1" in registry.dispatch_raw("read_file", {"path": str(skill)})["text"]
    skill.write_text(skill.read_text(encoding="utf-8").replace("v1", "v2"), encoding="utf-8")
    assert "v2" in registry.dispatch_raw("read_file", {"path": str(skill)})["text"]
    calls = []
    def invoke(device, name, args):
        calls.append((device, name, args))
        return {"hostname": "PC-A", "exit_code": 0, "output": "TCP to PC-B: closed"}
    monkeypatch.setattr(helpnet_diagnostics, "invoke", invoke)
    args = {"script": "Test-NetConnection PC-B -Port 4000"}
    denied = registry.dispatch_raw("ssh_run_ps", {**args, "host": "PC-B"})
    assert denied["ok"] is False and calls == []
    request = ToolExecutionRequest(run_id=RUN, agent_id="code-agent", project_scope_id=str(root),
                                   tool_name="ssh_run_ps", args=args, source="code-agent", permission_mode="ask")
    assert execute_tool(request, registry.dispatch_raw).status == "waiting_approval"
    assert calls == []
    request.permission_mode = "bypass"
    assert execute_tool(request, registry.dispatch_raw).status == "ok"
    assert calls == [(DEVICE, "powershell", args)]
    support.revoke(DEVICE)
    assert registry.dispatch_raw("ssh_run_ps", args)["ok"] is False


def test_child_bindings_preserve_one_root_claim_and_history(devices):
    helpnet_agent.prepare(RUN, DEVICE, "delegate")
    other_run, child = "8" * 32, "c" * 32
    support.bind_agent_run(other_run, OTHER, "other context")
    history = support.history(DEVICE)
    support.bind_child_agent_run(child, RUN)
    support.bind_child_agent_run(child, RUN)
    assert support.agent_run_root(child) == RUN
    assert support.agent_run_device(child) == DEVICE
    assert support.agent_run_ids(RUN) == [RUN, child]
    assert support.latest_agent_run(DEVICE)["run_id"] == RUN
    assert support.active_agent_runs(DEVICE) == [RUN]
    assert support.history(DEVICE) == history
    for action, args in ((support.bind_agent_run, (child, OTHER, "forged root")),
                         (support.bind_child_agent_run, (child, other_run))):
        with pytest.raises(support.Rejected) as rejected:
            action(*args)
        assert rejected.value.status == 409
    support.finish_agent_run(RUN, DEVICE)
    with pytest.raises(support.Rejected) as rejected:
        support.bind_child_agent_run("d" * 32, RUN)
    assert rejected.value.status == 409
    assert helpnet_agent.require_device(child, DEVICE) == DEVICE
    with pytest.raises(support.Rejected):
        helpnet_agent.require_device(child, OTHER)


def test_scoped_provider_pauses_missing_ssh_setup(devices, monkeypatch):
    root = Path(helpnet_agent.prepare(RUN, DEVICE, "hostname")['project_root'])
    def missing(*args):
        raise helpnet_diagnostics.SshSetupRequired("host_key_missing")
    monkeypatch.setattr(helpnet_diagnostics, "invoke", missing)
    result = build_runtime_tool_registry(root).dispatch_raw("ssh_run_ps", {"script": "hostname"})
    assert result["ok"] is False and result["status"] == "needs_input"
    assert result["request"]["kind"] == "input"
    assert result["request"]["sensitive"] is False


def test_ssh_setup_pause_releases_device_claim_and_keeps_journal_resumable(devices, monkeypatch):
    from app.application.code_agent import agent_loop
    run_id = "6" * 32
    root = Path(helpnet_agent.prepare(run_id, DEVICE, "Проверь имя ПК")["project_root"])
    calls = []
    def chat(**kwargs):
        calls.append(True)
        assert len(calls) == 1, "permanent setup refusal must return control to the operator"
        return {"message": {"content": "", "tool_calls": [{"function": {
            "name": "ssh_run_ps", "arguments": {"script": "hostname"}}}]}}
    def missing(*args):
        raise helpnet_diagnostics.SshSetupRequired("host_key_missing")
    monkeypatch.setattr(helpnet_diagnostics, "invoke", missing)
    events = list(helpnet_agent.track_stream(agent_loop.stream_code_agent(
        user_message="Проверь имя ПК", project_root=root, run_id=run_id, chat_fn=chat,
        permission_mode="bypass", auto_remember=False, pause_for_workflow_request=True,
    ), run_id, DEVICE))
    assert events[-1]["stop_reason"] == "workflow_request" and events[-1]["resumable"]
    assert support.active_agent_runs(DEVICE) == []
    assert helpnet_agent.status(DEVICE)["resumable"]
    assert any(row["kind"] == "evidence" and "ssh_run_ps" in row["body"] for row in support.history(DEVICE))


def test_private_context_never_reads_global_facts_or_learns(devices, monkeypatch):
    root = Path(helpnet_agent.prepare(RUN, DEVICE, "remember network")["project_root"])
    from app.application import memory
    monkeypatch.setattr(memory, "resolve_relevant_facts", lambda *a, **k: pytest.fail("global memory read"))
    context = prompts._build_turn_context(root, memory_query="remember network")
    assert "PC-A" in context and "PC-B" not in context
    state = {"request": {"project_root": str(root), "auto_remember": True,
                          "memory_query": "разрешаю запоминать и обучаться"}}
    policy = loop_helpers.persistence_policy_from_state(state)
    assert not policy["rag"] and not policy["learning"] and not policy["direct_memory"]


def test_generic_powershell_requires_agent_permissions(devices):
    with pytest.raises(support.Rejected):
        helpnet_diagnostics.collect(DEVICE, "powershell", {"script": "hostname"})
    for args in ({"script": "hostname", "host": "PC-B"}, {"script": ""},
                 {"script": "hostname", "timeout": True}, {"script": "hostname", "timeout": 1801}):
        with pytest.raises(ValueError):
            helpnet_mcp.probe(DEVICE, "powershell", args)


def test_one_pc_command_may_run_as_long_as_a_silent_installer(devices):
    from app.application.tool_providers import helpnet as provider
    limits = [next(tool for tool in helpnet_mcp.TOOLS if tool["name"] == "powershell")["inputSchema"]["properties"]["timeout"],
              provider._SSH_SCHEMA["function"]["parameters"]["properties"]["timeout"]]
    assert [limit["maximum"] for limit in limits] == [1800, 1800]
    assert "local administrator" in provider._SSH_SCHEMA["function"]["description"]
    assert "локальный администратор" in helpnet_agent.instructions(DEVICE)


def test_inflight_ssh_result_rejects_changed_registered_identity(devices, monkeypatch):
    target = support.target(DEVICE)
    proc = MagicMock()
    proc.__enter__.return_value = proc
    proc.returncode = 0
    proc.poll.return_value = 0
    proc.communicate.return_value = (json.dumps({"hostname": "PC-A", "output": "old identity"}).encode(), b"")
    monkeypatch.setattr(helpnet_mcp.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(support, "target", lambda device: {**target, "host_key": "changed-key"})
    with pytest.raises(RuntimeError, match="Идентичность ПК"):
        helpnet_mcp._execute(DEVICE, target, ["ssh-fixture"])


@pytest.mark.skipif(os.name != "nt", reason="Native PowerShell encoding contract")
def test_in_process_wrapper_keeps_newlines_apostrophe_and_escaped_dollar(devices, tmp_path, monkeypatch):
    # probe() is called in this process: the worker's stdin is not crossed here (see test_helpnet_powershell.py).
    directory = tmp_path / "keys" / DEVICE
    directory.mkdir(parents=True)
    (directory / "identity").write_text("fixture-not-used", encoding="ascii")
    monkeypatch.setenv("ELIRA_HELPNET_SSH_ROOT", str(directory.parent))
    target = {**support.target(DEVICE), "hostname": os.environ["COMPUTERNAME"]}
    monkeypatch.setattr(support, "target", lambda device: target)
    def execute(_device, _target, argv, **kwargs):
        command = argv[-1]
        encoded = command.rsplit(" ", 1)[1]
        completed = subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
                                    "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                   capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
        return json.loads(completed.stdout.decode("utf-8-sig"))
    monkeypatch.setattr(helpnet_mcp, "_execute", execute)
    result = helpnet_mcp.probe(DEVICE, "powershell", {"script": "Write-Output 'Русский текст'\nWrite-Output \"quote: ' and dollar: `$\""})
    assert result["exit_code"] == 0
    assert result["output"].splitlines() == ["Русский текст", "quote: ' and dollar: $"]


def test_disconnect_and_restart_release_execution_claim(devices):
    helpnet_agent.prepare(RUN, DEVICE, "diagnose")
    def broken():
        raise RuntimeError("connection lost")
        yield
    with pytest.raises(RuntimeError):
        list(helpnet_agent.track_stream(broken(), RUN, DEVICE))
    assert support.latest_agent_run(DEVICE)["finished"] is not None
    helpnet_agent.prepare("8" * 32, DEVICE, "retry")
    support.recover_agent_runs()
    assert support.latest_agent_run(DEVICE)["finished"] is not None


def test_operator_script_run_is_confirmed_and_kept_out_of_the_chat_history(devices, monkeypatch):
    calls = []
    def agent(**kwargs):
        calls.append(kwargs)
        yield {"type": "final_response", "text": "answer: " + kwargs["memory_query"]}
        yield {"type": "done", "ok": True, "steps": 1, "stop_reason": "answer"}
    monkeypatch.setattr(routes, "stream_delivery_session", agent)
    def send(message, run_id, **extra):
        return call(devices, "POST", "/api/code-agent/stream", json={
            "message": message, "run_id": run_id, "helpnet_device": DEVICE, "project_root": "", **extra})
    ordinary = send("Owner question", RUN)
    assert ordinary.status_code == 200 and "x-helpnet-service" not in ordinary.headers
    service = send("'run=0123456789ab'; hostname", "8" * 32, helpnet_service=True)
    assert service.status_code == 200, service.text
    assert service.headers["x-helpnet-service"] == "1"
    assert calls[1]["conversation_history"] == [] and calls[1]["history_run_id"] is None
    assert send("Next owner question", "9" * 32).status_code == 200
    assert [row["content"] for row in calls[2]["conversation_history"]] == ["Owner question", "answer: Owner question"]
    assert calls[2]["history_run_id"] == RUN
    # Outside a PC chat the flag means nothing and is refused; the ordinary chat never sends it.
    assert call(devices, "POST", "/api/code-agent/stream", json={
        "message": "Check", "project_root": "C:/project", "helpnet_service": True}).status_code == 422


def test_clean_slate_route_marks_the_chat_and_waits_for_the_run(devices):
    first = call(devices, "POST", f"/api/helpnet/devices/{DEVICE}/fresh")
    assert first.status_code == 200 and first.json()["ok"] is True
    assert call(devices, "POST", f"/api/helpnet/devices/{DEVICE}/fresh").json()["event_id"] == first.json()["event_id"]
    assert support.history(DEVICE)[-1]["kind"] == support.HISTORY_RESET
    helpnet_agent.prepare(RUN, DEVICE, "Running")
    assert call(devices, "POST", f"/api/helpnet/devices/{DEVICE}/fresh").status_code == 409
    support.finish_agent_run(RUN, DEVICE)
    assert call(devices, "POST", f"/api/helpnet/devices/{OTHER}/fresh").json()["event_id"] != first.json()["event_id"]
