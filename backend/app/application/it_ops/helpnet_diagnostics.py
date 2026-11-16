"""Use the shared MCP client and executor with the device selected by the operator."""
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

from app.application.agent_kernel.executor import ToolExecutionRequest, execute_tool
from app.application.it_ops.helpnet_mcp import SshSetupRequired, validate_event_payload
from app.application.tool_providers.mcp_client import McpClient, McpError
from app.core.redaction import redact_text
from app.infrastructure.it_ops import support

_lock = threading.Lock()
_clients: dict[str, set[McpClient]] = {}


def ssh_setup_request(error: SshSetupRequired) -> dict:
    """Reuse the normal Workflow input path; never collect keys in this chat."""
    from app.application.code_agent.tools._tool_contract import RuntimeRequest, requested

    return requested("helpnet.ssh", RuntimeRequest("needs_input", {
        "kind": "input",
        "message": str(error) + " Завершите штатную настройку SSH этого ПК у оператора. "
                   "Ключи не передавайте в чат. После проверки продолжите этот прогон.",
        "schema": {
            "type": "object",
            "properties": {"ready": {"type": "string", "title": "Подключение SSH",
                                      "enum": ["Подготовлено"]}},
            "required": ["ready"], "additionalProperties": False,
        },
        "sensitive": False,
    }))


def cancel(device):
    with _lock:
        active = list(_clients.get(device, ()))
    for client in active:
        client.stop()


def invoke(device, name, args):
    """MCP transport only. Agent callers already run inside ToolExecutor."""
    backend = Path(__file__).resolve().parents[3]
    shared = backend.parent / "shared"
    # UTF-8 mode like the other Helpnet helpers: -X utf8 of this process does not pass to a child.
    client = McpClient(sys.executable, ["-X", "utf8", "-m", "app.application.it_ops.helpnet_mcp", device],
                       env={"PYTHONPATH":os.pathsep.join((str(backend), str(shared)))}, cwd=str(backend))
    support.target(device)
    try:
        client.start()
        with _lock:
            support.target(device)
            _clients.setdefault(device, set()).add(client)
        result = client.call_tool(name, args)
        text = redact_text(result["content"][0]["text"])
        if result.get("isError", False):
            metadata = result.get("_meta")
            code = metadata.get("helpnet/ssh_setup") if isinstance(metadata, dict) else None
            if isinstance(code, str) and code in SshSetupRequired.MESSAGES:
                support.target(device)
                raise SshSetupRequired(code)
            raise support.Rejected(502, text)
        support.target(device)
        return json.loads(text)
    except (McpError, ValueError, OSError) as exc:
        raise support.Rejected(502, "Не удалось получить результат от MCP Helpnet.") from exc
    finally:
        client.stop()
        with _lock:
            group = _clients.get(device)
            if group is not None:
                group.discard(client)
                if not group:
                    del _clients[device]


def collect(device, name, args):
    # Only the explicit buttons/finite watches pre-authorize these fixed reads.
    # Agent-created PowerShell uses invoke under its existing executor instead.
    if name not in {"snapshot", "events", "service_status", "service_start"}:
        raise support.Rejected(403, "Для команды требуется запуск агента и его режим разрешений.")
    def dispatch(_name, arguments):
        return {"ok": True, "text": json.dumps(invoke(device, name, arguments), ensure_ascii=False)}
    request = ToolExecutionRequest(run_id=uuid.uuid4().hex, agent_id="helpnet", project_scope_id=device,
                                  tool_name="helpnet__"+name, args=args, source="helpnet",
                                  workflow_approved=True, runtime_context={"device_id":device})
    result = execute_tool(request, dispatch)
    if result.status != "ok":
        raise support.Rejected(502, str((result.output or {}).get("text") or "Проверка не выполнена."))
    return json.loads(result.output["text"])


def cancel_all():
    with _lock:
        clients = [c for group in _clients.values() for c in group]
    for client in clients:
        client.stop()


def event_payload(payload, profile="legacy", applications=None):
    try:
        validate_event_payload(payload, profile, applications)
    except ValueError as exc:
        raise support.Rejected(502, str(exc)) from exc
    if profile != "legacy" and payload["status"] != "ok":
        reason = {"access_denied": "Нет доступа к выбранному журналу Windows.",
                  "channel_unavailable": "Выбранный журнал Windows недоступен.",
                  "query_failed": "Чтение выбранного журнала Windows не подтверждено."}
        raise support.Rejected(502, reason.get(payload.get("error"), reason["query_failed"]))
    return payload


def diagnose(device, kind, *, profile="legacy", applications=None):
    options = support.watch_options(profile=profile, applications=applications)
    args = {} if kind == "snapshot" else {"since":int(time.time()) - 10800}
    if kind == "events" and options["profile"] != "legacy":
        args.update(profile=options["profile"], **({"applications":options["applications"]} if profile == "apps" else {}))
    payload = collect(device, kind, args)
    if kind == "events":
        event_payload(payload, profile, applications)
    support.observation(device, json.dumps(payload, ensure_ascii=False, indent=2))
    return payload
