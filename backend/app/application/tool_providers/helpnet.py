"""Device-scoped adapter within the canonical registry and ToolExecutor."""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from app.application.code_agent import task_skills
from app.application.code_agent.capabilities import CAPABILITY_GROUPS
from app.application.agent_kernel.runtime_context import bind_runtime_context, current_runtime_context
from app.application.it_ops import helpnet_diagnostics
from app.application.tool_providers.builtin import BuiltinToolProvider
from app.infrastructure.it_ops import support


from app.application.it_ops.helpnet_mcp import MAX_POWERSHELL_SCRIPT_CHARS, MAX_POWERSHELL_SECONDS
from app.infrastructure.powershell import powershell_outcome

_GLOBAL_CONTEXT_TOOLS = frozenset({"memory", "library", "recall"})
# The only tools that reach the PC of a PC chat: nothing is learned about it or changed on it any other way.
DEVICE_TOOLS = frozenset({"ssh_run_ps"})
_SSH_SCHEMA = {"type": "function", "function": {
    "name": "ssh_run_ps",
    "description": "Run a PowerShell script on THIS registered Helpnet PC via pinned SSH. The server binds the destination and credentials; no host parameter. The service account is a local administrator (on a PC connected before 11.11.2026 only after its SSH component was repaired), so the script can install software and change the system. "
                   f"The script holds at most {MAX_POWERSHELL_SCRIPT_CHARS} characters, each single quote counting twice. "
                   "Returns verified hostname, output, exit_code and ps_errors. The script runs to its end: a failed command does not stop it, its PowerShell error goes to ps_errors. "
                   "exit_code is the code of the last native program the script ran (0 if none, 1 if the script threw); a non-zero exit_code or any PowerShell error marks the call failed even when later lines ran.",
    "parameters": {"type": "object", "properties": {
        "script": {"type": "string", "minLength": 1, "maxLength": MAX_POWERSHELL_SCRIPT_CHARS},
        "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_POWERSHELL_SECONDS,
                    "description": "Optional execution deadline in seconds. Omit to wait for completion."}},
        "required": ["script"], "additionalProperties": False},
}}


class HelpnetToolProvider:
    name = "helpnet"

    def __init__(self, root: Path, device: str, tool_names=None):
        self.root, self.device = root.resolve(), device
        selected = None if tool_names is None else set(tool_names) - _GLOBAL_CONTEXT_TOOLS
        self.builtin = BuiltinToolProvider(self.root, selected)

    def is_enabled(self):
        return True

    def get_schemas(self):
        schemas = deepcopy(self.builtin.get_schemas())
        schemas = [s for s in schemas if s["function"]["name"] not in _GLOBAL_CONTEXT_TOOLS]
        for schema in schemas:
            function = schema["function"]
            if function["name"] == "capability_load":
                function["description"] = (
                    "Load a shared tool group for this PC chat. Global memory/RAG is excluded.\n"
                    + "\n".join(
                        f"- {group}: {', '.join(sorted(names - _GLOBAL_CONTEXT_TOOLS))}"
                        for group, names in CAPABILITY_GROUPS.items()
                        if names - _GLOBAL_CONTEXT_TOOLS
                    )
                )
                function["parameters"]["properties"]["group"]["enum"] = [
                    group for group, names in CAPABILITY_GROUPS.items() if names - _GLOBAL_CONTEXT_TOOLS
                ]
        return [*schemas, _SSH_SCHEMA]

    def owns(self, name):
        return name == "ssh_run_ps" or self.builtin.owns(name)

    def dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        support.target(self.device)
        if name == "ssh_run_ps":
            if set(args) - {"script", "timeout"}:
                return self._refuse("SSH-цель и учётные данные определяются сервером.")
            try:
                value = helpnet_diagnostics.invoke(self.device, "powershell", args)
            except helpnet_diagnostics.SshSetupRequired as exc:
                return helpnet_diagnostics.ssh_setup_request(exc)
            # Sealed code: the verdict is the application's, not a name of the mutable skill
            # (16.11.2026: an older live skill made every PC command fail after it had run).
            ok, hidden_failure = powershell_outcome(value["exit_code"], bool(value.get("ps_errors")))
            result = {"ok": ok, "text": json.dumps(value, ensure_ascii=False) + ("\n" + hidden_failure if hidden_failure else ""),
                      "exit_code": value["exit_code"], "touched_host": value["hostname"]}
            if hidden_failure:
                result["error"] = "powershell_error"
            return result
        if name in _GLOBAL_CONTEXT_TOOLS or name == "capability_load" and args.get("group") == "memory":
            return self._refuse("Общая память, библиотека и RAG не входят в контекст ПК. Заметки этого чата сохраняйте в его рабочей папке.")
        with bind_runtime_context({
            **current_runtime_context(), "helpnet_device": self.device,
            "helpnet_data_dir": str(self.root / "context-data"),
            "helpnet_workspace": str(self.root),
            "helpnet_shared_skills": str(task_skills.SKILLS_ROOT),
            "excluded_builtin_tools": json.dumps(sorted(_GLOBAL_CONTEXT_TOOLS)),
        }):
            return self.builtin.dispatch(name, args)

    @staticmethod
    def _refuse(text):
        return {"ok": False, "error": "helpnet_scope", "text": text}
