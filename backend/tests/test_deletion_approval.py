"""О1, John 2026-11-16: deletion asks the operator in every mode, bypass included.

«даже в Bypass удаления это самый критичный и очень опасное действие. спрашивать».
Everything else in bypass still runs without a question.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from app.application.agent_kernel import executor
from app.application.agent_kernel.executor import (
    ToolExecutionRequest, execute_tool, permission_mode_auto_approves, written_deletion_scripts,
)
from app.application.agent_kernel.impact_policy import (
    ASK, AUTO, SafetyEvidence, decide_approval, deletion_fragments, evidence_for_tool_call,
)
from app.application.code_agent import agent_loop
from app.application.it_ops import helpnet_agent, helpnet_diagnostics
from test_helpnet_agent import DEVICE, devices  # noqa: F401 - the PC chat fixture


def _encoded(text: str) -> str:
    return base64.b64encode(text.encode("utf-16-le")).decode("ascii")


DELETING = [
    # The plan's list.
    ("Remove-Item C:\\Temp\\x.txt", "Remove-Item C:\\Temp\\x.txt"),
    ("if (Test-Path x) { rm x }", "rm x"),
    ("rm -rf /tmp/build", "rm -rf /tmp/build"),
    ("del /f /q C:\\Temp\\x.txt", "del /f /q C:\\Temp\\x.txt"),
    ("erase C:\\Temp\\x.txt", "erase C:\\Temp\\x.txt"),
    ("rmdir /s /q C:\\Temp\\old", "rmdir /s /q C:\\Temp\\old"),
    ("rd /s /q C:\\Temp\\old", "rd /s /q C:\\Temp\\old"),
    ("Get-ChildItem *.tmp | ri", "ri"),
    ("Clear-RecycleBin -Force", "Clear-RecycleBin -Force"),
    ("Clear-Content C:\\logs\\app.log", "Clear-Content C:\\logs\\app.log"),
    ("[IO.File]::Delete('C:\\x.txt')", "[IO.File]::Delete('C:\\x.txt')"),
    ("[System.IO.Directory]::Delete('C:\\d', $true)", "[System.IO.Directory]::Delete('C:\\d', $true)"),
    ("python -c \"import os; os.remove('x')\"", "os.remove('x')\""),
    ("python -c \"import os; os.unlink('x')\"", "os.unlink('x')\""),
    ("python -c \"import shutil; shutil.rmtree('d')\"", "shutil.rmtree('d')\""),
    ("python -c \"from pathlib import Path; Path('x').unlink()\"", ".unlink()\""),
    ("git clean -fdx", "git clean -fdx"),
    ("git -C \"D:\\my repo\" clean -fd", "git -C \"D:\\my repo\" clean -fd"),
    ("reg delete HKCU\\Software\\Old /f", "reg delete HKCU\\Software\\Old /f"),
    ("Remove-ItemProperty -Path HKCU:\\X -Name Y", "Remove-ItemProperty -Path HKCU:\\X -Name Y"),
    ("sqlite3 a.db \"DROP TABLE users\"", "DROP TABLE users\""),
    ("psql -c \"drop database shop\"", "drop database shop\""),
    ("mysql -e \"TRUNCATE TABLE log\"", "TRUNCATE TABLE log\""),
    ("sqlcmd -Q \"DELETE FROM orders WHERE id=1\"", "DELETE FROM orders WHERE id=1\""),
    ("Format-Volume -DriveLetter E", "Format-Volume -DriveLetter E"),
    ("Remove-Partition -DiskNumber 1 -PartitionNumber 2", "Remove-Partition -DiskNumber 1 -PartitionNumber 2"),
    ("Clear-Disk -Number 1 -RemoveData", "Clear-Disk -Number 1 -RemoveData"),
    ("docker volume rm pgdata", "rm pgdata"),
    ("docker system prune -af", "docker system prune -af"),
    ("vssadmin delete shadows /all /quiet", "vssadmin delete shadows /all /quiet"),
    ("wevtutil cl System", "wevtutil cl System"),
    # John's additions.
    ("find /var/log -name '*.gz' -delete", "find /var/log -name '*.gz' -delete"),
    ("shred -u secret.txt", "shred -u secret.txt"),
    ("python -c \"import os; os.rmdir('d')\"", "os.rmdir('d')\""),
    ("python -c \"import os; os.removedirs('a/b')\"", "os.removedirs('a/b')\""),
    ("python -c \"from pathlib import Path; Path('d').rmdir()\"", ".rmdir()\""),
    ("(Get-Item C:\\x.txt).Delete()", ".Delete()"),
    ("robocopy C:\\src D:\\dst /MIR", "robocopy C:\\src D:\\dst /MIR"),
    ("robocopy C:\\src D:\\dst /E /PURGE", "robocopy C:\\src D:\\dst /E /PURGE"),
    ("rsync -a --delete src/ host:/dst/", "rsync -a --delete src/ host:/dst/"),
    ("git reset --hard HEAD~1", "git reset --hard HEAD~1"),
    ("git stash drop", "git stash drop"),
    ("git stash clear", "git stash clear"),
    ("echo clean | diskpart", "clean"),
    ("format E: /q /y", "format E: /q /y"),
    ("mkfs.ext4 /dev/sdb1", "mkfs.ext4 /dev/sdb1"),
    ("wipefs -a /dev/sdb", "wipefs -a /dev/sdb"),
    # Anywhere in the text, not only at a segment start.
    ("find . -name '*.tmp' -exec rm {} \\;", "rm {}"),
    ("ls *.log | xargs rm", "rm"),
    ("powershell -NoProfile -Command \"Get-Date; Remove-Item C:\\Temp\\x.txt\"", "Remove-Item C:\\Temp\\x.txt\""),
]

NOT_DELETING = [
    "Get-ChildItem C:\\Temp",
    "Move-Item C:\\Temp\\x.txt D:\\Backup\\x.txt",
    "Restart-Service Spooler",
    "Stop-Service Spooler",
    "systemctl restart nginx",
    "docker run --rm alpine echo ok",
    "npm run build",
    "git status",
    "git push --force",
    "Copy-Item C:\\a.txt C:\\b.txt",
    "findstr /s needle *.txt",
    "python -c \"print('{}'.format(1))\"",
    "ipconfig /all",
    "Get-Content C:\\rm-cache\\notes.txt",
    "git log --oneline -5",
]


@pytest.mark.parametrize("command,fragment", DELETING)
def test_every_approved_sign_of_deletion_is_seen(command, fragment):
    found = deletion_fragments(command)
    assert found, command
    assert any(item.startswith(fragment) for item in found), (command, found)


@pytest.mark.parametrize("command", NOT_DELETING)
def test_ordinary_and_backup_commands_are_not_deletion(command):
    assert deletion_fragments(command) == ()


def test_an_encoded_powershell_command_is_read_too():
    hidden, listing = _encoded("Remove-Item C:\\Temp\\x.txt -Force"), _encoded("Get-ChildItem C:\\Temp")
    command = "powershell -NoProfile -EncodedCommand " + hidden
    assert deletion_fragments(command) == ("-EncodedCommand: Remove-Item C:\\Temp\\x.txt -Force",)
    assert deletion_fragments("powershell -enc " + listing) == ()


def test_deletion_asks_in_every_mode_and_nothing_else_changes_in_bypass():
    deleting = evidence_for_tool_call("run_bash", {"command": "Remove-Item C:\\Temp\\x.txt"})
    assert deleting.deletion and deleting.impact == "high"
    for mode in ("ask", "accept_edits", "bypass"):
        for channel in ("local", "remote"):
            assert decide_approval(mode, channel, deleting) == ASK
    for command in ("Restart-Service Spooler", "systemctl restart nginx", "git push --force", "Get-ChildItem"):
        assert decide_approval("bypass", "local", evidence_for_tool_call("run_bash", {"command": command})) == AUTO
    assert decide_approval("bypass", "local", SafetyEvidence(impact="high")) == AUTO
    # A read is never a deletion question, whatever its text.
    assert decide_approval("bypass", "local", deleting, is_change=False) == AUTO


def _request(tool: str, args: dict, *, run_id: str = "run-a", mode: str = "bypass") -> ToolExecutionRequest:
    return ToolExecutionRequest(run_id=run_id, agent_id="code-agent", project_scope_id="", tool_name=tool,
                                args=dict(args), source="code_agent", permission_mode=mode)


@pytest.mark.parametrize("tool,args", [
    ("run_bash", {"command": "Remove-Item C:\\Temp\\x.txt"}),
    ("run_bash", {"command": "powershell -NoProfile -Command \"if (Test-Path x) { rm x }\""}),
    ("run_server", {"action": "start", "command": "rm -rf build"}),
    ("ssh_run", {"host": "srv", "command": "rm -rf /var/tmp/old"}),
    ("ssh_run_ps", {"script": "if (Test-Path C:\\x) { Remove-Item C:\\x -Recurse }"}),
])
def test_bypass_waits_for_an_answer_on_deletion(tool, args):
    with patch("app.application.tool_registry.runtime.get_tool", return_value={"side_effect": True}):
        assert permission_mode_auto_approves(_request(tool, args)) is False
        approved = _request(tool, args)
        approved.workflow_approved = True
        assert permission_mode_auto_approves(approved) is True


@pytest.mark.parametrize("tool,args", [
    ("run_bash", {"command": "Get-ChildItem C:\\Temp"}),
    ("run_bash", {"command": "Move-Item C:\\Temp\\x.txt D:\\Backup\\x.txt"}),
    ("run_bash", {"command": "Restart-Service Spooler"}),
    ("ssh_run_ps", {"script": "Restart-Service Spooler"}),
    ("ssh_run_ps", {"script": "Move-Item C:\\Temp\\x.txt C:\\Backup\\"}),
    ("write_file", {"path": "cleanup.ps1", "content": "Remove-Item C:\\x"}),   # writing is not deleting
    ("run_server", {"action": "stop", "pid": 12}),
])
def test_bypass_runs_everything_else_at_once(tool, args):
    with patch("app.application.tool_registry.runtime.get_tool", return_value={"side_effect": True}):
        assert permission_mode_auto_approves(_request(tool, args)) is True


def test_the_card_says_what_will_be_deleted_and_nothing_runs():
    dispatched = []
    result = execute_tool(_request("ssh_run_ps", {"script": "Get-Date\nRemove-Item C:\\Temp\\x.txt -Force"}),
                          lambda name, args: dispatched.append(name) or {"ok": True, "text": "done"})
    assert result.status == "waiting_approval" and dispatched == []
    message = result.output["request"]["message"]
    assert message.startswith("Удаление — нужно ваше «Да» в любом режиме. ssh_run_ps удалит: ")
    assert "Remove-Item C:\\Temp\\x.txt -Force" in message
    assert result.output["request"]["schema"]["x-elira-tool"]["name"] == "ssh_run_ps"


def test_a_script_this_run_wrote_with_deletion_asks_when_it_is_run():
    def write(name, args):
        return {"ok": True, "text": "Created", "touched_path": args["path"], "new_content": args["content"]}

    run = "run-script-" + "1" * 8
    assert execute_tool(_request("write_file", {"path": "tools\\cleanup.ps1",
                                                "content": "Get-Date\nRemove-Item C:\\Temp\\*.log"}, run_id=run),
                        write).status == "ok"
    assert set(written_deletion_scripts(run)) == {"cleanup.ps1"}
    start = {"command": "powershell -NoProfile -File .\\tools\\cleanup.ps1"}
    result = execute_tool(_request("run_bash", start, run_id=run), lambda *a: pytest.fail("ran"))
    assert result.status == "waiting_approval"
    assert "скрипт cleanup.ps1, записанный в этом прогоне: Remove-Item C:\\Temp\\*.log" in result.output["request"]["message"]
    # Another run did not write it: the honest limit is the command text itself.
    assert permission_mode_auto_approves(_request("run_bash", start, run_id="run-other")) is True
    # Rewritten without deletion, the script runs at once again.
    execute_tool(_request("write_file", {"path": "tools\\cleanup.ps1", "content": "Get-Date"}, run_id=run), write)
    assert permission_mode_auto_approves(_request("run_bash", start, run_id=run)) is True
    # A note that mentions deletion is read, not run.
    execute_tool(_request("write_file", {"path": "README.md", "content": "Очистка: rm -rf build"}, run_id=run), write)
    assert permission_mode_auto_approves(_request("run_bash", {"command": "type README.md"}, run_id=run)) is True
    # A Linux script written over SSH without a suffix counts when it starts with #!.
    execute_tool(_request("ssh_write", {"host": "srv", "path": "/tmp/cleanup",
                                        "content": "#!/bin/sh\nrm -rf /var/tmp/x"}, run_id=run),
                 lambda name, args: {"ok": True, "text": "written"})
    assert permission_mode_auto_approves(_request("ssh_run", {"host": "srv", "command": "bash /tmp/cleanup"},
                                                  run_id=run)) is False


def test_a_written_file_is_a_script_by_its_whole_name_and_a_shebang():
    def write(name, args):
        return {"ok": True, "text": "Created", "new_content": args["content"]}

    run = "run-names-" + "2" * 8
    for path, content in (("Dockerfile", "FROM debian\nRUN apt-get update && rm -rf /var/lib/apt/lists/*\n"),
                          ("run", "rm -rf build\n"),                         # a note without #!
                          ("clean.sh", "#!/bin/sh\nrm -rf /tmp/build\n")):
        execute_tool(_request("write_file", {"path": path, "content": content}, run_id=run), write)
    assert set(written_deletion_scripts(run)) == {"clean.sh"}
    for command in ("docker build -f Dockerfile .", "npm run build", "bash unclean.sh", "cat clean.sh.orig",
                    "cp clean.sh-old x", "python my_clean.sh"):
        assert permission_mode_auto_approves(_request("run_bash", {"command": command}, run_id=run)) is True, command
    for command in ("bash clean.sh", "bash ./clean.sh", "sh /tmp/clean.sh --force", "bash \"clean.sh\""):
        assert permission_mode_auto_approves(_request("run_bash", {"command": command}, run_id=run)) is False, command


def test_a_script_without_a_suffix_that_starts_with_a_bom_and_a_shebang_counts():
    run = "run-bom-" + "3" * 8
    content = "\ufeff#!/bin/sh\nrm -rf /var/tmp/x\n"   # written by a Windows editor
    assert content.startswith(chr(0xFEFF) + "#!")
    execute_tool(_request("ssh_write", {"host": "srv", "path": "/tmp/purge", "content": content}, run_id=run),
                 lambda name, args: {"ok": True, "text": "written"})
    assert set(written_deletion_scripts(run)) == {"purge"}
    assert permission_mode_auto_approves(_request("ssh_run", {"host": "srv", "command": "sh /tmp/purge"},
                                                  run_id=run)) is False


@pytest.mark.parametrize("tool,args", [
    ("dbhub__execute_sql", {"sql": "DROP TABLE users;"}),
    ("dbhub__execute_sql", {"sql": "delete from orders where id = 7"}),
    ("postgres__query", {"statements": ["SELECT 1", "TRUNCATE TABLE audit_log"]}),
    ("mcp", {"action": "start", "server_id": "dbhub", "query": "drop database shop"}),
])
def test_sql_deletion_in_an_mcp_call_asks_in_bypass(tool, args):
    assert permission_mode_auto_approves(_request(tool, args)) is False


@pytest.mark.parametrize("tool,args", [
    ("dbhub__execute_sql", {"sql": "SELECT * FROM users WHERE name LIKE '%drop%'"}),
    ("notion__create_page", {"content": "Инструкция: rm -rf build, потом del /q temp"}),   # only SQL signs count
    ("unity__find_gameobjects", {"query": "delete from scene"}),                      # a read is no deletion
    ("mcp", {"action": "list"}),
])
def test_other_mcp_calls_run_at_once_in_bypass(tool, args):
    assert permission_mode_auto_approves(_request(tool, args)) is True


def test_the_mcp_card_says_what_will_be_deleted():
    result = execute_tool(_request("dbhub__execute_sql", {"sql": "BEGIN; DROP TABLE users; COMMIT;"}),
                          lambda *a: pytest.fail("ran"))
    assert result.status == "waiting_approval"
    assert "dbhub__execute_sql удалит: DROP TABLE users" in result.output["request"]["message"]


def test_the_script_memory_keeps_only_recent_runs():
    def write(name, args):
        return {"ok": True, "text": "Created", "new_content": args["content"]}

    for index in range(executor._WRITTEN_SCRIPT_RUNS + 3):
        execute_tool(_request("write_file", {"path": "x.sh", "content": "rm -rf /tmp/a"},
                              run_id=f"bounded-{index}"), write)
    assert written_deletion_scripts("bounded-0") == {}
    assert written_deletion_scripts(f"bounded-{executor._WRITTEN_SCRIPT_RUNS + 2}") == {"x.sh": ("rm -rf /tmp/a",)}


# John 2026-11-16: «Да, спрашивать» — a DELETE request to a web service is deletion too.
@pytest.mark.parametrize("method,asks", [("DELETE", True), ("delete", True), ("Delete", True),
                                         ("GET", False), ("POST", False), ("PUT", False), ("PATCH", False)])
def test_http_api_delete_asks_in_bypass_other_methods_run(method, asks):
    request = _request("http_api", {"method": method, "url": "https://api.example/items/7"})
    assert permission_mode_auto_approves(request) is (not asks)


def test_the_http_api_card_shows_the_method_and_the_address():
    result = execute_tool(_request("http_api", {"method": "delete", "url": "https://api.example/items/7"}),
                          lambda *a: pytest.fail("sent"))
    assert result.status == "waiting_approval"
    assert "http_api удалит: DELETE https://api.example/items/7" in result.output["request"]["message"]


@pytest.mark.parametrize("command", [
    "curl -X DELETE https://api.example/items/7",
    "curl --request DELETE https://api.example/items/7",
    "curl -XDELETE https://api.example/items/7",
    "curl --request=DELETE https://api.example/items/7",
    "curl -s https://api.example/items/7 -X \"DELETE\" -H \"Authorization: Bearer x\"",
    "Invoke-RestMethod -Uri https://api.example/items/7 -Method Delete",
    "Invoke-WebRequest https://api.example/items/7 -Method:DELETE",
    "powershell -NoProfile -Command \"irm https://api.example/items/7 -Method delete\"",
    # The web-research skill's own HTTP command (Claude's reading of the same decision).
    "python skills\\web-research\\web.py http --url https://api.example/items/7 --method DELETE",
    "wget --method=DELETE https://api.example/items/7",
    # The address first, with parameters joined by `&`.
    r'curl "https://api.example/items?id=1&force=true" -X DELETE',
    r'python web.py http --url "https://api.example/items?a=1&b=2" --method DELETE',
    # The method as a quoted parameter.
    r"$p = @{ Uri = 'https://api.example/items/1'; Method = 'Delete' }; Invoke-RestMethod @p",
    r"""python -c "import requests; requests.request(method='DELETE', url='https://api.example/items/1')" """,
    r'node -e "fetch(url, {method: \"DELETE\"})"',
    # A DELETE call with a web address first.
    r"""python -c "import requests; requests.delete('https://api.example/items/1')" """,
    r'python -c "import httpx; httpx.delete(f\"https://api.example/items/{i}\")"',
    r"[Net.Http.HttpClient]::new().DeleteAsync('https://api.example/items/1').Result",
])
def test_a_delete_request_from_the_command_line_asks(command):
    assert permission_mode_auto_approves(_request("run_bash", {"command": command})) is False
    assert permission_mode_auto_approves(_request("ssh_run", {"host": "srv", "command": command})) is False


@pytest.mark.parametrize("command", [
    "curl -X POST https://api.example/items -d \"{}\"",
    "curl https://example.com/how-to-delete-account",
    "Invoke-RestMethod -Method Get https://api.example/items",
    "Invoke-WebRequest https://api.example/items -Method Post",
    "python skills\\web-research\\web.py http --url https://api.example/items --method GET",
    "curl https://example.com/docs/DELETE-method",
    r"""Invoke-RestMethod -Method Post -Uri https://api.example/x -Body '{"mode":"soft-delete-off"}'""",
    'git commit -m "add DELETE handler"',
    r"""python -c "m.delete('key'); session.delete(obj)" """,
    "echo the method is delete",
])
def test_other_requests_run_at_once(command):
    assert permission_mode_auto_approves(_request("run_bash", {"command": command})) is True


def _reply(content: str = "", calls: list | None = None) -> dict:
    return {"message": {"content": content, "tool_calls": calls or []}}


def _call(name: str, **arguments) -> dict:
    return {"id": "call-1", "function": {"name": name, "arguments": arguments}}


@pytest.mark.parametrize("command", [
    "Remove-Item C:\\Temp\\elira-test-absent.txt",
    "curl -X DELETE https://api.example/items/elira-test-absent",
])
def test_a_refusal_does_not_end_the_run(tmp_path, monkeypatch, command):
    monkeypatch.setenv("ELIRA_AGENT_RUNS_DIR", str(tmp_path / "runs"))
    seen = []

    def chat(**kwargs):
        if not kwargs.get("tools"):
            return _reply("Summary")
        seen.append(deepcopy(kwargs["messages"]))
        if len(seen) == 1:
            return _reply(calls=[_call("run_bash", command=command)])
        return _reply("Удалять не стала: вы отказали. Файл на месте.")

    events = []
    for event in agent_loop.stream_code_agent(
        user_message="Удали C:\\Temp\\elira-test-absent.txt", project_root=tmp_path, chat_fn=chat,
        base_tools=["run_bash"], num_ctx=32768, auto_remember=False, permission_mode="bypass",
    ):
        events.append(event)
        if event["type"] == "workflow_request":
            assert command in event["request"]["message"]
            assert agent_loop.submit_workflow_response(event["response_id"], "decline", {})

    assert [event["type"] for event in events].count("workflow_request") == 1
    assert events[-1]["stop_reason"] == "answer", events[-1]
    tool_texts = [str(message.get("content")) for message in seen[-1] if message.get("role") == "tool"]
    assert len(tool_texts) == 1 and "отклонил" in tool_texts[0]


def test_pc_chat_deletion_shows_the_card_and_other_work_runs(devices, monkeypatch):  # noqa: F811
    run_id = "5" * 32
    root = Path(helpnet_agent.prepare(run_id, DEVICE, "Почисти временную папку")["project_root"])
    invoked = []

    def invoke(device, name, args):
        invoked.append(args["script"])
        return {"hostname": "PC-A", "exit_code": 0, "output": "ok"}

    monkeypatch.setattr(helpnet_diagnostics, "invoke", invoke)
    replies = iter([
        _reply(calls=[_call("ssh_run_ps", script="Restart-Service Spooler")]),
        _reply(calls=[_call("ssh_run_ps", script="Remove-Item C:\\Windows\\Temp\\* -Recurse -Force")]),
        _reply("Службу перезапустила, удаление оператор отклонил."),
    ])

    def chat(**kwargs):
        return _reply("Summary") if not kwargs.get("tools") else next(replies)

    cards = []
    events = []
    for event in helpnet_agent.track_stream(agent_loop.stream_code_agent(
        user_message="Почисти временную папку", project_root=root, run_id=run_id, chat_fn=chat,
        permission_mode="bypass", auto_remember=False,
    ), run_id, DEVICE):
        events.append(event)
        if event["type"] == "workflow_request":
            cards.append(event["request"]["message"])
            assert agent_loop.submit_workflow_response(event["response_id"], "decline", {})

    assert invoked == ["Restart-Service Spooler"]
    assert len(cards) == 1 and "ssh_run_ps удалит: Remove-Item C:\\Windows\\Temp\\* -Recurse -Force" in cards[0]
    assert events[-1]["stop_reason"] == "answer", events[-1]
