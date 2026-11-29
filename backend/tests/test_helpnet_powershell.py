"""ssh_run_ps in a Helpnet PC chat: the command reaches the PC intact and its result reads true.

The transport test goes through the real seam (McpClient -> worker process -> probe), started
without any UTF-8 switch, because the in-process probe() test passed while every Cyrillic
command failed on the way into the worker (16.11.2026, 186 commands, 0 delivered).
"""
import base64
import io
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.application.it_ops import helpnet_agent, helpnet_diagnostics, helpnet_mcp
from app.application.skill_services import ssh
from app.application.tool_providers import helpnet as provider
from app.application.tool_providers.mcp_client import McpClient
from app.application.tool_providers.runtime_registry import build_runtime_tool_registry
from app.infrastructure.it_ops import support
from test_helpnet_agent import DEVICE, RUN, devices  # noqa: F401  (pytest fixture)

BACKEND = Path(__file__).resolve().parents[1]
QUOTES = "'\u2018\u2019\u201a\u201b"
# Not only Russian: any non-ASCII character broke on the way, and an English Windows has other code pages.
MANY_SCRIPTS = "(сеть) Ёё И т Қазақстан әғқңөұүһі Größe \U0001F600"
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"

# Runs as the worker's __main__ exactly like `python -m ...helpnet_mcp DEVICE`; only ssh.exe and the
# device registry are replaced. The fake ssh answers with the PowerShell command it was given.
FAKE_SSH_WORKER = textwrap.dedent('''
    import base64, json, runpy, subprocess
    from app.infrastructure.it_ops import support

    TARGET = {"hostname": "PC-A", "host_key": "ssh-ed25519 fixture", "address": "10.203.77.131"}
    support.target = lambda device: dict(TARGET)

    class Ssh:
        def __init__(self, argv, **kwargs):
            command = base64.b64decode(argv[-1].rsplit(" ", 1)[1]).decode("utf-16-le")
            self.returncode = 0
            self.stdout = json.dumps({"hostname": "PC-A", "exit_code": 0, "output": command}).encode()
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def communicate(self, timeout=None):
            return self.stdout, b""
        def poll(self):
            return 0
        def kill(self):
            pass

    subprocess.Popen = Ssh
    runpy.run_module("app.application.it_ops.helpnet_mcp", run_name="__main__", alter_sys=True)
''')

# stderr of a real powershell.exe 5.1 run with a parse error, before anything switched the console to
# UTF-8: CLIXML in the OEM code page cp866 (HOME-PC01, 16.11.2026).
CP866_PARSE_ERROR = base64.b64decode(
    "IzwgQ0xJWE1MDQo8T2JqcyBWZXJzaW9uPSIxLjEuMC4xIiB4bWxucz0iaHR0cDovL3NjaGVtYXMubWljcm9zb2Z0LmNvbS9wb3dl"
    "cnNoZWxsLzIwMDQvMDQiPjxTIFM9IkVycm9yIj6O4uHj4uHiouOl4iCnoKrg66Kg7umoqSCnraCqICIpIiCiIKLr4KCmpa2oqC5f"
    "eDAwMERfX3gwMDBBXzwvUz48UyBTPSJFcnJvciI+ICAgICsgQ2F0ZWdvcnlJbmZvICAgICAgICAgIDogUGFyc2VyRXJyb3I6ICg6"
    "KSBbXSwgUGFyZW50Q29udGFpbnNFcnJvclJlY29yZEV4Y2VwdGlvbl94MDAwRF9feDAwMEFfPC9TPjxTIFM9IkVycm9yIj4gICAg"
    "KyBGdWxseVF1YWxpZmllZEVycm9ySWQgOiBNaXNzaW5nRW5kUGFyZW50aGVzaXNJbkV4cHJlc3Npb25feDAwMERfX3gwMDBBXzwv"
    "Uz48UyBTPSJFcnJvciI+IF94MDAwRF9feDAwMEFfPC9TPjwvT2Jqcz4=")
PROGRESS = (b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
            b'<Obj S="progress" RefId="0"><TN RefId="0"><T>System.Management.Automation.PSCustomObject</T>'
            b'<T>System.Object</T></TN><MS><I64 N="SourceId">1</I64><PR N="Record"><AV>Preparing modules for first use.'
            b'</AV><AI>0</AI><Nil /><PI>-1</PI><PC>-1</PC><T>Completed</T><SR>-1</SR><SD> </SD></PR></MS></Obj></Objs>')


def _literal(script):
    return re.sub("[" + QUOTES + "]", lambda match: match.group() * 2, script)


def _keys(tmp_path, monkeypatch):
    (tmp_path / "keys" / DEVICE).mkdir(parents=True)
    (tmp_path / "keys" / DEVICE / "identity").write_text("fixture-not-used", encoding="ascii")
    monkeypatch.setenv("ELIRA_HELPNET_SSH_ROOT", str(tmp_path / "keys"))


def _ssh_answer(monkeypatch, returncode, stdout=b"", stderr=b""):
    proc = MagicMock()
    proc.__enter__.return_value = proc
    proc.returncode = returncode
    proc.poll.return_value = returncode
    proc.communicate.return_value = (stdout, stderr)
    monkeypatch.setattr(helpnet_mcp.subprocess, "Popen", lambda *a, **k: proc)


@pytest.mark.parametrize("deadline", [None, 2])
def test_powershell_wait_budget_is_explicit(devices, monkeypatch, tmp_path, deadline):
    _keys(tmp_path, monkeypatch)
    target = support.target(DEVICE)
    budgets = []

    def execute(device, destination, argv, *, timeout):
        assert device == DEVICE and destination == target
        budgets.append(timeout)
        return {"hostname": target["hostname"], "output": "done", "exit_code": 0}

    monkeypatch.setattr(helpnet_mcp, "_execute", execute)
    args = {"script": "hostname"}
    if deadline is not None:
        args["timeout"] = deadline
    assert helpnet_mcp.probe(DEVICE, "powershell", args)["output"] == "done"
    assert budgets == [deadline]


# T1
@pytest.mark.skipif(os.name != "nt", reason="the worker's stdin falls back to the Windows ANSI code page")
@pytest.mark.parametrize("stdio_encoding", [None, "cp1252"])  # cp1252: the ANSI page of an English Windows
def test_non_ascii_and_typographic_quote_reach_probe_through_a_worker_started_without_utf8(
        tmp_path, monkeypatch, stdio_encoding):
    for name in ("PYTHONUTF8", "PYTHONIOENCODING"):
        monkeypatch.delenv(name, raising=False)
    if stdio_encoding:
        monkeypatch.setenv("PYTHONIOENCODING", stdio_encoding)
    worker = tmp_path / "worker.py"
    worker.write_text(FAKE_SSH_WORKER, encoding="utf-8")
    _keys(tmp_path, monkeypatch)
    client = McpClient(sys.executable, [str(worker), DEVICE], cwd=str(BACKEND), env={
        "PYTHONPATH": os.pathsep.join((str(BACKEND), str(BACKEND.parent / "shared")))})
    scripts = (f"Write-Output '{MANY_SCRIPTS}'", 'Write-Output "It\u2019s (сеть)"')
    try:
        client.start()
        for script in scripts:
            result = client.call_tool("powershell", {"script": script})
            text = result["content"][0]["text"]
            assert not result.get("isError"), text
            assert _literal(script) in json.loads(text)["output"]
    finally:
        client.stop()


# T2
def test_invoke_starts_the_worker_in_utf8_mode(devices, monkeypatch):
    started = []

    class Client:
        def __init__(self, command, args, **kwargs):
            started.append([command, *args])
        def start(self):
            pass
        def call_tool(self, name, args):
            return {"content": [{"type": "text", "text": json.dumps({"hostname": "PC-A", "exit_code": 0})}]}
        def stop(self):
            pass

    monkeypatch.setattr(helpnet_diagnostics, "McpClient", Client)
    helpnet_diagnostics.invoke(DEVICE, "powershell", {"script": "hostname"})
    assert started == [[sys.executable, "-X", "utf8", "-m", "app.application.it_ops.helpnet_mcp", DEVICE]]


def test_damaged_script_and_own_refusals_reach_the_model_in_their_words(devices):
    def reply(arguments):
        out = io.StringIO()
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "powershell", "arguments": arguments}}
        helpnet_mcp.serve(DEVICE, io.StringIO(json.dumps(request) + "\n"), out)
        result = json.loads(out.getvalue())["result"]
        assert result["isError"]
        return result["content"][0]["text"]

    assert reply({"script": "hostname", "timeout": True}) == "Некорректный PowerShell-запрос."
    damaged = reply({"script": "Write-Output '\udcd0\udc98мя'"})
    assert "повреждён при передаче" in damaged and "повтор" in damaged


def test_script_limit_is_what_fits_the_windows_ssh_command(devices, tmp_path, monkeypatch):
    limit = helpnet_mcp.MAX_POWERSHELL_SCRIPT_CHARS
    schemas = (next(tool for tool in helpnet_mcp.TOOLS if tool["name"] == "powershell")["inputSchema"],
               provider._SSH_SCHEMA["function"]["parameters"])
    assert [schema["properties"]["script"]["maxLength"] for schema in schemas] == [limit, limit]
    assert f"at most {limit} characters" in provider._SSH_SCHEMA["function"]["description"]
    _keys(tmp_path, monkeypatch)
    target = {**support.target(DEVICE), "hostname": "X" * 15}  # the longest Windows computer name
    monkeypatch.setattr(support, "target", lambda device: target)
    sent = []
    monkeypatch.setattr(helpnet_mcp, "_execute", lambda _device, _target, argv, **kwargs: sent.append(argv[-1]) or {})
    helpnet_mcp.probe(DEVICE, "powershell", {"script": "x" * limit})
    assert len(sent) == 1 and len(sent[0]) <= 8000
    longer = helpnet_mcp._identity_frame(target["hostname"], helpnet_mcp._operator_script("x" * (limit + 1)))
    assert len(ssh._powershell_remote_command(longer)) > 8000
    with pytest.raises(ValueError, match=f"предел {limit} знаков"):
        helpnet_mcp.probe(DEVICE, "powershell", {"script": "x" * (limit + 1)})
    with pytest.raises(RuntimeError, match=f"предел {limit} знаков"):
        helpnet_mcp.probe(DEVICE, "powershell", {"script": "'" * limit})
    assert len(sent) == 1


# T3
@pytest.fixture
def local_pc(devices, tmp_path, monkeypatch):
    """probe() and _execute() as they are, through the provider; ssh.exe is replaced by local PowerShell 5.1."""
    _keys(tmp_path, monkeypatch)
    # The local child stands in for the fixture PC, even under a test runner
    # that starts without the workstation's COMPUTERNAME.
    monkeypatch.setenv("COMPUTERNAME", support.target(DEVICE)["hostname"])
    popen = subprocess.Popen

    def local_ssh(argv, **kwargs):
        program, *arguments = argv[-1].split(" ")
        assert program == "powershell"
        return popen([str(POWERSHELL), *arguments], creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)

    monkeypatch.setattr(helpnet_mcp.subprocess, "Popen", local_ssh)
    monkeypatch.setattr(helpnet_diagnostics, "invoke", helpnet_mcp.probe)
    registry = build_runtime_tool_registry(Path(helpnet_agent.prepare(RUN, DEVICE, "проверка")["project_root"]))

    def run(script):
        result = registry.dispatch_raw("ssh_run_ps", {"script": script})
        value, _, note = result["text"].partition("\n")
        return result, (json.loads(value) if result["text"].startswith("{") else None), note
    return run


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_native_exit_code_is_the_global_one(local_pc):
    result, value, _ = local_pc("cmd /c exit 3")
    assert value["exit_code"] == 3 and result["exit_code"] == 3 and result["ok"] is False


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_silenced_native_stderr_does_not_end_the_script(local_pc):
    result, value, _ = local_pc('reg query "HKLM\\SOFTWARE\\NoSuchKey-elira-test" 2>$null; \'after\'')
    assert value["output"].split() == ["after"] and value["ps_errors"] == []
    # The last native program failed: the call is a failure although the script ran to its end.
    assert value["exit_code"] == 1 and result["ok"] is False


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_cmdlet_error_lets_the_script_go_on_and_marks_the_call_failed(local_pc):
    result, value, note = local_pc("Get-Item 'C:\\нет-такого-файла-elira.txt'; 'after'")
    assert value["output"].rstrip().endswith("after") and value["exit_code"] == 0
    assert len(value["ps_errors"]) == 1 and "нет-такого-файла-elira.txt" in value["ps_errors"][0]
    assert result["ok"] is False and result["error"] == "powershell_error"
    assert note == ssh._powershell_outcome(0, True)[1]


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_throw_fails_with_its_text_and_keeps_earlier_output(local_pc):
    result, value, _ = local_pc("'до сбоя'; throw 'сбой проверки'")
    assert result["ok"] is False and value["exit_code"] == 1
    assert value["ps_errors"] == ["сбой проверки"] and value["output"].startswith("до сбоя")


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_clean_non_ascii_script_succeeds_with_write_host_and_typographic_quote(local_pc):
    result, value, note = local_pc(f"Write-Output '{MANY_SCRIPTS}'\nWrite-Host \"It\u2019s ok\"")
    assert result["ok"] is True and note == "" and value["ps_errors"] == []
    assert value["output"].splitlines() == [MANY_SCRIPTS, "It\u2019s ok"]


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_frame_variables_are_hidden_from_the_script(local_pc):
    result, value, _ = local_pc("if ($null -eq $o -and $null -eq $c) {'hidden'} else {'visible'}; $o = 5; $c = 7")
    assert value["output"].split() == ["hidden"] and value["exit_code"] == 0 and result["ok"] is True


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_exit_in_the_script_is_named_not_blamed_on_ssh(local_pc):
    result, value, _ = local_pc("'before'; exit 5")
    assert value is None and result["ok"] is False
    assert "exit 5" in result["text"] and "VPN" not in result["text"]


# T4
@pytest.mark.skipif(os.name != "nt" or __import__("ctypes").windll.kernel32.GetOEMCP() != 866,
                    reason="the captured stderr is in the Russian OEM code page")
def test_powershell_error_in_oem_code_page_is_read_and_not_called_a_vpn_fault(devices, monkeypatch):
    _ssh_answer(monkeypatch, 1, stderr=CP866_PARSE_ERROR)
    with pytest.raises(RuntimeError) as failure:
        helpnet_mcp._execute(DEVICE, support.target(DEVICE), ["ssh-fixture"])
    text = str(failure.value)
    assert "Отсутствует закрывающий знак \")\" в выражении." in text and "MissingEndParenthesis" in text
    assert "VPN" not in text


def test_ssh_own_failure_keeps_the_vpn_text(devices, monkeypatch):
    _ssh_answer(monkeypatch, 255, stderr=b"ssh: connect to host 10.203.77.131 port 22: Connection timed out\r\n")
    with pytest.raises(RuntimeError, match="^Служба SSH недоступна через VPN.$"):
        helpnet_mcp._execute(DEVICE, support.target(DEVICE), ["ssh-fixture"])


def test_progress_records_on_stderr_do_not_fail_a_good_answer(devices, monkeypatch):
    payload = {"hostname": "PC-A", "exit_code": 0, "output": "ok\r\n", "ps_errors": []}
    _ssh_answer(monkeypatch, 0, stdout=json.dumps(payload).encode(), stderr=PROGRESS)
    assert helpnet_mcp._execute(DEVICE, support.target(DEVICE), ["ssh-fixture"]) == payload


def test_identity_mismatch_and_unparsed_answer_have_their_own_texts(devices, monkeypatch):
    mismatch = (b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
                b'<S S="Error">Host identity mismatch_x000D__x000A_</S></Objs>')
    _ssh_answer(monkeypatch, 1, stderr=mismatch)
    with pytest.raises(RuntimeError, match="^Имя ПК по SSH не совпало с регистрацией.$"):
        helpnet_mcp._execute(DEVICE, support.target(DEVICE), ["ssh-fixture"])
    _ssh_answer(monkeypatch, 0, stdout='привет\n{"hostname":"PC-A"}'.encode(), stderr=PROGRESS)
    with pytest.raises(RuntimeError, match="^ПК ответил, но ответ не разобран:\nпривет"):
        helpnet_mcp._execute(DEVICE, support.target(DEVICE), ["ssh-fixture"])
