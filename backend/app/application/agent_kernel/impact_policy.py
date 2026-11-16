"""Impact classification for the single Workflow permission selector.

This module never blocks execution. It only decides whether a call needs a
Workflow UI request; ``bypass`` returns ``auto`` for everything except deletion,
which asks in every mode (John 2026-11-16).
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any


AUTO = "auto"
ASK = "ask"
_MODES = frozenset({"ask", "accept_edits", "bypass"})
_CHANNELS = frozenset({"local", "remote"})
_IMPACTS = frozenset({"low", "material", "high", "unknown"})
_REVERSIBILITY = frozenset({
    "none", "unknown", "staged_rollback", "transactional", "verified_backup",
})


@dataclass(frozen=True)
class SafetyEvidence:
    impact: str = "unknown"
    reversibility: str = "unknown"
    authoritative: bool = False
    postcheck: bool = False
    backup_verified: bool = False
    restore_verified: bool = False
    rollback_verified: bool = False
    # What the call deletes, as the command fragments that say so (empty: nothing).
    deletion: tuple[str, ...] = ()

    @classmethod
    def low_risk_reversible(cls) -> "SafetyEvidence":
        return cls(
            impact="low",
            reversibility="staged_rollback",
            authoritative=True,
            postcheck=True,
            rollback_verified=True,
        )


def decide_approval(
    permission_mode: str,
    channel: str,
    evidence: SafetyEvidence,
    *,
    is_change: bool = True,
) -> str:
    """Return ``auto`` or ``ask`` for the Workflow permission selector."""
    mode = str(permission_mode or "").strip().lower()
    source = str(channel or "").strip().lower()
    if mode not in _MODES or source not in _CHANNELS:
        return ASK
    if not is_change:
        return AUTO
    if evidence.deletion:
        # John 2026-11-16: «даже в Bypass удаления это самый критичный и очень опасное
        # действие. спрашивать». The one exception to "bypass authorizes everything".
        return ASK
    if mode == "bypass":
        return AUTO
    if source == "remote":
        return ASK
    if mode == "ask":
        return ASK
    if evidence.impact not in _IMPACTS or evidence.reversibility not in _REVERSIBILITY:
        return ASK
    if mode == "accept_edits":
        # Accept Edits means ordinary local mutations run without interruption.
        # Only explicitly high/unknown-impact calls still ask in Workflow UI.
        return ASK if evidence.impact in {"high", "unknown"} else AUTO
    return AUTO


_HIGH_IMPACT_PREFIXES = (
    # Destructive filesystem / VCS / containers / process / packages.
    "rm ", "del ", "erase ", "rmdir", "remove-item",
    "git reset", "git clean", "git checkout --", "git push --force",
    "git push -f", "git push --f", "git branch -d", "git tag -d",
    "git stash drop", "git stash clear",
    "docker rm", "docker rmi", "docker volume rm", "docker network rm",
    "docker stop", "docker restart", "docker system prune", "docker image prune",
    "docker container prune",
    "docker compose down", "docker-compose down",
    "kill ", "pkill", "killall", "taskkill",
    "pip uninstall", "npm uninstall", "npm unpublish", "apt remove", "apt purge",
    "apt-get remove", "apt-get purge", "dnf remove", "yum remove", "zypper remove",
    "pacman -r", "rpm -e",
    "chmod -r", "chown -r",
    # Host power, identities, storage, and orchestration.
    "shutdown", "reboot", "halt", "poweroff", "init 0", "init 6",
    "systemctl reboot", "systemctl poweroff", "restart-computer", "stop-computer",
    "mkfs", "wipefs", "fdisk", "parted", "diskpart", "format-volume",
    "clear-disk", "initialize-disk", "remove-partition", "dd ",
    "userdel", "groupdel", "deluser", "delgroup", "remove-localuser",
    "sc delete", "remove-service", "reg delete",
    "kubectl delete", "kubectl drain", "kubectl scale", "helm uninstall", "helm delete",
    # Host availability, network reachability, and access control.
    "systemctl restart", "systemctl stop", "systemctl disable", "service ",
    "iptables", "ip6tables", "nft ", "ufw ", "firewall-cmd",
    "netsh advfirewall", "route add", "route delete", "route change",
    "ip route add", "ip route del", "ip route delete", "ip route replace",
    "ip route flush", "nmcli connection down", "nmcli connection delete",
    "new-netfirewallrule", "set-netfirewallrule", "remove-netfirewallrule",
    "new-netroute", "set-netroute", "remove-netroute",
    "new-netipaddress", "set-netipaddress", "remove-netipaddress",
)
_HIGH_IMPACT_SUBSTRINGS = (
    "drop table", "drop database", "truncate table", "delete from",
    "manage.py migrate", "alembic upgrade", "alembic downgrade",
    "prisma migrate", "sequelize db:migrate", "typeorm migration",
    "flyway migrate", "liquibase update",
    "/etc/ssh/", "sshd_config", "/etc/sudoers", "/etc/netplan/",
    "/etc/network/interfaces", "authorized_keys",
)
_HIGH_IMPACT_WRAPPERS = (
    "bash -c", "sh -c", "zsh -c", "cmd /c", "powershell ", "powershell.exe ",
    "pwsh ", "pwsh.exe ", "eval ", "invoke-expression",
)


def shell_command_is_high_impact(command: str) -> bool:
    """Conservative command classifier used only for the approval tier."""
    cmd = str(command or "").strip().lower()
    if not cmd:
        return False
    if any(fragment in cmd for fragment in _HIGH_IMPACT_SUBSTRINGS):
        return True
    for segment in re.split(r"&&|\|\||;|\||\n|\r|`|\$\(", cmd):
        normalized = segment.strip()
        # sudo is itself the privilege boundary. Do not try to fully parse its options
        # or a nested shell command; an opaque privileged call must fail closed to ask.
        if normalized.startswith("sudo "):
            return True
        if any(normalized.startswith(prefix) for prefix in _HIGH_IMPACT_WRAPPERS):
            return True
        if any(normalized.startswith(prefix) for prefix in _HIGH_IMPACT_PREFIXES):
            return True
    return False


# Deletion: the list John approved on 2026-11-16 (the plan's list plus the additions).
# The sign is searched in the WHOLE command text, not at segment starts:
# `if (Test-Path x) { rm x }` and `find . -exec rm {} ;` must be seen. A word in
# quotes (`echo "rm"`) also asks: a false question is cheaper than a lost file.
# Not deletion: moving into a backup folder, overwriting a file with write_file.
_GIT_OPTIONS = r"""(?:\s+(?:-C\s+(?:"[^"]*"|'[^']*'|\S+)|-c\s+\S+|--[\w-]+(?:=\S+)?))*"""
_SEGMENT_END = r"[^\n;&|]*?"
# The SQL part of the list is also searched in the string arguments of MCP calls
# (a database server's execute_sql): the rest of the words would make a document or a
# task text that mentions `rm` ask.
_SQL_DELETION_SOURCES = (
    r"\bdrop\s+(?:table|database)\b",
    r"\btruncate\s+table\b",
    r"\bdelete\s+from\b",
)
_SQL_DELETION_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in _SQL_DELETION_SOURCES)
_DELETION_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    # Commands and PowerShell aliases of Remove-Item (ri, rm, rmdir, del, erase, rd);
    # `--rm`, `$rm`, `x.rm` and `rm-cache` are not commands.
    r"(?<![\w$.\-])(?:rm|rmdir|rd|ri|del|erase|unlink|shred|mkfs|wipefs)(?![\w\-])",
    r"(?<![\w$.\-])(?:remove-item|remove-itemproperty|clear-recyclebin|clear-content|"
    r"format-volume|remove-partition|clear-disk)(?![\w\-])",
    r"\[(?:system\.)?io\.(?:file|directory|fileinfo|directoryinfo)\]::delete",
    r"\.delete\(\s*(?:\$?true|\$?false)?\s*\)",               # (Get-Item x).Delete()
    r"\b(?:os\.(?:remove|unlink|rmdir|removedirs)|shutil\.rmtree)\b",
    r"\.(?:unlink|rmdir)\(",
    r"\bgit" + _GIT_OPTIONS + r"\s+(?:clean|stash\s+(?:drop|clear))\b",
    r"\bgit" + _GIT_OPTIONS + r"\s+reset\b" + _SEGMENT_END + r"--hard\b",
    r"\breg(?:\.exe)?\s+delete\b",
    *_SQL_DELETION_SOURCES,
    r"\bdocker\s+system\s+prune\b",
    r"\bvssadmin(?:\.exe)?\s+delete\s+shadows\b",
    r"\bwevtutil(?:\.exe)?\s+(?:cl|clear-log)\b",
    r"\bfind\b" + _SEGMENT_END + r"\s-delete\b",
    r"\brobocopy(?:\.exe)?\b" + _SEGMENT_END + r"\s/(?:mir|purge)\b",
    r"\brsync\b" + _SEGMENT_END + r"\s--delete(?:-\w+)?\b",
    r"(?<![\w.$\-])format(?:\.com)?\s+[a-z]:",
    # John 2026-11-16: a DELETE request to a web service is deletion too. The command
    # forms are Claude's reading (marked so in Atlas); `web.py http` is the web-research
    # skill's own HTTP command, the way Elira sends a request today.
    # `&` belongs to an address with parameters (`curl "http://x/?a=1&b=2" -X DELETE`).
    r"\bcurl(?:\.exe)?\b[^\n;|]*?(?:-X\s*|--request(?:\s+|=))['\"]?delete\b",
    r"\b(?:invoke-restmethod|invoke-webrequest|irm|iwr)\b[^\n;|]*?-method\s*:?\s*['\"]?delete\b",
    r"\b(?:http|wget)\b[^\n;|]*?--method(?:\s+|=)['\"]?delete\b",
    # The method as a parameter, in quotes only (prose is not a request): a PowerShell
    # splat `Method = 'Delete'`, requests.request(method='DELETE'), fetch(url, {method: "DELETE"}).
    # A quote may come escaped inside a shell argument: node -e "fetch(u, {method: \"DELETE\"})".
    r"\bmethod\\?['\"]?\s*[:=]\s*\\?['\"]delete\\?['\"]",
    # A DELETE call whose first argument is a web address: requests/httpx .delete('http…'),
    # HttpClient.DeleteAsync('http…'); map.delete(key) and session.delete(obj) are not requests.
    r"\.(?:delete|deleteasync)\(\s*[rbfu]?\\?['\"]https?://",
))
# `diskpart` reads its `clean` from a script or stdin: both words in one text.
_DISKPART = re.compile(r"\bdiskpart\b", re.IGNORECASE)
_DISKPART_CLEAN = re.compile(r"(?<![\w\-])clean(?:\s+all)?(?![\w\-])", re.IGNORECASE)
# powershell -EncodedCommand <base64 UTF-16LE> hides the text from a plain search.
_ENCODED_COMMAND = re.compile(r"(?<![\w-])-(?:e|ec|en|enc|enco|encodedcommand)\s+([A-Za-z0-9+/=]{8,})",
                              re.IGNORECASE)
_FRAGMENT_STOP = re.compile(r"[\n;|]|&&|(?<=\s)\}")   # `{ rm x }` ends at its brace, `rm {} \;` does not
_MAX_FRAGMENTS = 5
_MAX_FRAGMENT_CHARS = 160


def _fragment(text: str, start: int) -> str:
    """The deleting command from its sign to the end of its segment, for the card."""
    stop = _FRAGMENT_STOP.search(text, start)
    piece = " ".join(text[start:stop.start() if stop else len(text)].split())
    return piece[:_MAX_FRAGMENT_CHARS] + ("…" if len(piece) > _MAX_FRAGMENT_CHARS else "")


def _decoded_commands(text: str) -> list[str]:
    decoded = []
    for match in _ENCODED_COMMAND.finditer(text):
        try:
            decoded.append(base64.b64decode(match.group(1), validate=True).decode("utf-16-le"))
        except (binascii.Error, ValueError):
            continue
    return decoded


def deletion_fragments(command: str) -> tuple[str, ...]:
    """What a command or script deletes, as its own fragments; empty when it deletes nothing.

    John 2026-11-16: deletion asks the operator in every mode, bypass included.
    """
    text = str(command or "")
    if not text.strip():
        return ()
    found: list[str] = []
    for source, label in ((text, ""), *((item, "-EncodedCommand: ") for item in _decoded_commands(text))):
        starts = sorted({match.start() for pattern in _DELETION_PATTERNS for match in pattern.finditer(source)})
        if _DISKPART.search(source) and (clean := _DISKPART_CLEAN.search(source)):
            starts = sorted({*starts, clean.start()})
        for start in starts:
            fragment = label + _fragment(source, start)
            if fragment not in found:
                found.append(fragment)
    return tuple(found[:_MAX_FRAGMENTS])


def sql_deletion_fragments(text: str) -> tuple[str, ...]:
    """Only the SQL signs of deletion (DROP TABLE/DATABASE, TRUNCATE TABLE, DELETE FROM)."""
    source = str(text or "")
    found: list[str] = []
    for start in sorted({match.start() for pattern in _SQL_DELETION_PATTERNS for match in pattern.finditer(source)}):
        fragment = _fragment(source, start)
        if fragment not in found:
            found.append(fragment)
    return tuple(found[:_MAX_FRAGMENTS])


def _string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _string_values(item)]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _string_values(item)]
    return []


def written_script_deletions(command: str, written_scripts: Mapping[str, tuple[str, ...]] | None) -> tuple[str, ...]:
    """A run of a script this run wrote with deletion in it asks like the deletion itself.

    The file name is matched as a whole word (`npm run build` is not the script `run`,
    `unclean.sh` is not `clean.sh`). A ready-made script written by someone else cannot
    be read from the command line: that is the honest limit; the standing rules are the
    second line.
    """
    if not written_scripts:
        return ()
    text = str(command or "")
    return tuple(
        f"скрипт {name}, записанный в этом прогоне: {fragments[0]}"
        for name, fragments in written_scripts.items()
        if name and fragments
        and re.search(r"(?<![\w.\-])" + re.escape(name) + r"(?![\w.\-])", text, re.IGNORECASE)
    )[:_MAX_FRAGMENTS]


_LOW_RISK_REVERSIBLE_TOOLS = frozenset({
    "write_file", "edit_file", "git_commit",
    "resource_materialize", "resource_publish",
})
_REMOTE_WRITE_TOOLS = frozenset({"ssh_write", "ssh_replace"})
_REMOTE_COMMAND_TOOLS = frozenset({"ssh_run", "ssh_run_ps"})

_BLENDER_READ_ONLY_TOOLS = frozenset({
    "get_blender_status",
    "get_scene_info",
    "get_object_info",
    "get_viewport_screenshot",
    "get_polyhaven_categories",
    "search_polyhaven_assets",
    "get_polyhaven_status",
    "get_hyper3d_status",
    "get_sketchfab_status",
    "search_sketchfab_models",
    "get_sketchfab_model_preview",
    "poll_rodin_job_status",
    "get_hunyuan3d_status",
    "poll_hunyuan_job_status",
})
_UNITY_READ_ONLY_TOOLS = frozenset({
    "debug_request_context",
    "find_gameobjects",
    "find_in_file",
    "validate_script",
    "manage_script_capabilities",
    "get_sha",
    "read_console",
    "get_test_job",
    "unity_docs",
    "unity_reflect",
})
_UNITY_CAMERA_READ_ACTIONS = frozenset({
    "ping", "get_brain_status", "list_cameras", "screenshot", "screenshot_multiview",
})


def _creative_mcp_parts(tool_name: str) -> tuple[str, str] | None:
    name = str(tool_name or "").strip()
    if "__" not in name:
        return None
    server, original = name.split("__", 1)
    if server not in {"blender", "unity"}:
        return None
    return server, original


def creative_batch_contains_arbitrary_code(value: Any) -> bool:
    """Detect an arbitrary-code tool hidden anywhere in model-supplied batch JSON."""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).casefold() in {"tool", "name", "tool_name"} and str(item).casefold() in {
                "execute_code", "execute_blender_code",
            }:
                return True
            if creative_batch_contains_arbitrary_code(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(creative_batch_contains_arbitrary_code(item) for item in value)
    return False


def tool_call_is_change(tool_name: str, args: dict[str, Any] | None) -> bool:
    """Call-level read/change classification for mixed tool surfaces.

    Unknown actions and MCP tools remain changes and therefore fail closed to
    approval.
    """
    payload = args if isinstance(args, dict) else {}
    name = str(tool_name or "").strip()
    if name == "capability_load":
        return False
    if name == "run_bash" and payload.get("terminal") and not str(payload.get("command") or "").strip():
        return False  # reading the screen of a console tab
    if name == "run_server":
        return str(payload.get("action") or "start").strip().lower() not in {"list", "logs"}
    if name == "memory":
        return str(payload.get("action") or "").strip().lower() not in {"search", "list"}
    if name == "recall":
        return str(payload.get("action") or "search").strip().lower() == "index"
    if name == "mcp":
        return str(payload.get("action") or "").strip().lower() not in {"list", "tools"}
    if name == "telegram":
        return str(payload.get("action") or "").strip().lower() != "messages"
    if name == "itops_registry":
        return str(payload.get("action") or "").strip().lower() not in {"list", "mikrotik_list"}
    if name == "math":
        # A calculation changes nothing; only plot writes a PNG. A request that
        # does not parse cannot run, so it is not a change either.
        request = payload.get("request", payload)
        if isinstance(request, str):
            try:
                request = json.loads(request)
            except ValueError:
                return False
        return isinstance(request, dict) and str(request.get("operation") or "").strip().lower() == "plot"
    parts = _creative_mcp_parts(name)
    if parts is None:
        return True
    server, original = parts
    if server == "blender":
        return original not in _BLENDER_READ_ONLY_TOOLS
    if original in _UNITY_READ_ONLY_TOOLS:
        return False
    if original == "execute_code" and str(payload.get("action") or "").strip().casefold() == "get_history":
        return False
    if original == "manage_camera":
        return str(payload.get("action") or "").strip().casefold() not in _UNITY_CAMERA_READ_ACTIONS
    return True


_COMMAND_TOOLS = frozenset({"run_bash", "run_server", *_REMOTE_COMMAND_TOOLS})


def command_text(tool_name: str, args: dict[str, Any] | None) -> str:
    """The shell text a command tool runs on this PC, a server or a client PC ('' for other tools)."""
    payload = args if isinstance(args, dict) else {}
    name = str(tool_name or "").strip()
    if name not in _COMMAND_TOOLS:
        return ""
    if name == "run_server" and str(payload.get("action") or "start").strip().lower() != "start":
        return ""
    return str(payload.get("command") or payload.get("script") or "")


def deletion_for_tool_call(
    tool_name: str,
    args: dict[str, Any] | None,
    written_scripts: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """What this call deletes: the command's own fragments, then scripts this run wrote.

    An MCP call (`<server>__<tool>` or the `mcp` tool) has no command line: its string
    arguments are searched for the SQL signs only.
    """
    name = str(tool_name or "").strip()
    payload = args if isinstance(args, dict) else {}
    if name == "http_api":
        # John 2026-11-16: «Да, спрашивать» — a DELETE request to a web service.
        method = str(payload.get("method") or "GET").strip().upper()
        url = str(payload.get("url") or payload.get("endpoint") or "").strip()
        return (f"DELETE {url}".strip(),) if method == "DELETE" else ()
    if name == "mcp" or "__" in name:
        found: list[str] = []
        for text in _string_values(args if isinstance(args, dict) else {}):
            found.extend(fragment for fragment in sql_deletion_fragments(text) if fragment not in found)
        return tuple(found[:_MAX_FRAGMENTS])
    command = command_text(tool_name, args)
    if not command.strip():
        return ()
    return (deletion_fragments(command) + written_script_deletions(command, written_scripts))[:_MAX_FRAGMENTS]


def evidence_for_tool_call(
    tool_name: str,
    args: dict[str, Any] | None,
    written_scripts: Mapping[str, tuple[str, ...]] | None = None,
) -> SafetyEvidence:
    """Classify one tool call from trusted tool identity and command text only.

    Keys such as ``backup_verified`` in model-supplied arguments are deliberately ignored.
    Proof that permits high-risk auto-execution must come from a typed runtime adapter.
    """
    evidence = _impact_for_tool_call(tool_name, args)
    deletion = deletion_for_tool_call(tool_name, args, written_scripts)
    if not deletion:
        return evidence
    return replace(evidence, impact="high", deletion=deletion)


def _impact_for_tool_call(tool_name: str, args: dict[str, Any] | None) -> SafetyEvidence:
    name = str(tool_name or "").strip()
    payload = args if isinstance(args, dict) else {}
    creative = _creative_mcp_parts(name)
    if creative is not None:
        server, original = creative
        if not tool_call_is_change(name, payload):
            return SafetyEvidence.low_risk_reversible()
        if (
            (server == "blender" and original == "execute_blender_code")
            or (
                server == "unity"
                and original == "execute_code"
                and str(payload.get("action") or "").strip().casefold() in {"execute", "replay"}
            )
            or (
                server == "unity"
                and original == "batch_execute"
                and creative_batch_contains_arbitrary_code(payload)
            )
        ):
            # Arbitrary editor code is intentionally not declared reversible here.
            # The provider takes a scene backup and captures a post-check, but Python/
            # C# can touch more than the scene, so accept_edits asks; bypass proceeds.
            return SafetyEvidence(impact="high")
        # Dedicated editor primitives are bounded to the open scene/project. Local
        # bypass may proceed; ask/accept_edits still pause under the shared policy.
        return SafetyEvidence(impact="material")
    if name == "mcp":
        # Starting, stopping or restarting a server from the user's own config is an
        # ordinary local process action; add/remove change that config and still ask.
        action = str(payload.get("action") or "").strip().lower()
        return SafetyEvidence(impact="material") if action in {"start", "stop", "restart"} else SafetyEvidence()
    if name in _LOW_RISK_REVERSIBLE_TOOLS:
        return SafetyEvidence.low_risk_reversible()
    if name in _REMOTE_WRITE_TOOLS:
        return SafetyEvidence(impact="high")
    if name == "run_server":
        action = str(payload.get("action") or "start").strip().lower()
        if action in {"list", "logs", "stop"}:
            # Stop only addresses processes owned by the existing job runtime.
            return SafetyEvidence(impact="material")
        if action != "start":
            return SafetyEvidence()
    if name in {"run_bash", "run_server"}:
        command = str(payload.get("command") or "")
        return SafetyEvidence(
            impact="high" if shell_command_is_high_impact(command) else (
                "material" if command.strip() else "unknown"
            )
        )
    if name in _REMOTE_COMMAND_TOOLS:
        command = str(payload.get("command") or payload.get("script") or "")
        return SafetyEvidence(
            impact="high" if shell_command_is_high_impact(command) else (
                "material" if command.strip() else "unknown"
            )
        )
    # Unknown side-effect tools ask in accept_edits; bypass is decided earlier.
    return SafetyEvidence()
