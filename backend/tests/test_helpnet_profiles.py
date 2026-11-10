"""Finite profile scopes, structured event filtering and legacy compatibility; no remote probes."""
import json
import os
import shutil
import sqlite3
import subprocess

import pytest

from app.api.routes import helpnet
from app.application.it_ops import helpnet_diagnostics, helpnet_mcp, helpnet_watch
from app.application.skill_services import ssh
from app.infrastructure.it_ops import support
from test_helpnet_support import DEVICE, TOKEN, ADDRESS, HANDLE, call, issue, receive


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    monkeypatch.setattr(helpnet_watch, "start_worker", lambda: None)


def enrolled():
    operator = issue()
    assert receive().is_success
    return operator


def event(profile="apps", **changes):
    return {"channel": "Application" if profile == "apps" else "System", "record": "7", "time": "2026-11-06T10:00:00Z",
            "provider": "Application Error" if profile == "apps" else "Microsoft-Windows-Kernel-Power",
            "code": 1000 if profile == "apps" else 41, "level": 2, "application": "chrome.exe" if profile == "apps" else None,
            "description": "Fixture event", **changes}


def payload(profile="apps", **changes):
    return {"profile": profile, "status": "ok", "limited": False, "skipped_application": 0, "events": [event(profile)], **changes}


def test_watch_api_immutable_profiles_normalized_applications_and_legacy_default():
    operator = enrolled()
    url = f"/api/helpnet/devices/{DEVICE}/watch"
    first = call(operator, "POST", url, json={"minutes": 5}).json()
    assert first["profile"] == "legacy" and first["applications"] == []
    assert call(operator, "POST", url, json={"minutes": 240}).json()["until"] == first["until"]
    assert call(operator, "POST", url, json={"minutes": 5, "profile": "apps"}).status_code == 409
    assert call(operator, "DELETE", url).is_success
    body = {"minutes": 5, "profile": "apps", "applications": [" CHROME.EXE ", "excel.exe", "chrome.exe"]}
    response = call(operator, "POST", url, json=body)
    assert response.is_success and response.json()["applications"] == ["chrome.exe", "excel.exe"]
    state = call(operator, "GET", url).json()
    assert state["profile"] == "apps" and state["service"] is None and state["repair"] is False
    assert {"until", "last_ok", "error", "applications"}.issubset(state)
    assert call(operator, "POST", url, json={**body, "applications": ["excel.exe", "chrome.exe"]}).json()["until"] == state["until"]
    assert call(operator, "POST", url, json={**body, "applications": []}).status_code == 409
    assert call(operator, "DELETE", url).is_success
    assert call(operator, "POST", url, json={"minutes": 1, "profile": "system"}).json()["profile"] == "system"
    assert call(operator, "DELETE", url).is_success
    service = call(operator, "POST", url, json={"minutes": 1, "service": "Spooler"}).json()
    assert service["profile"] == "service" and service["repair"] is False


@pytest.mark.parametrize("fields", [
    {"profile": "apps", "applications": ["../chrome.exe"]}, {"profile": "apps", "applications": ["*.exe"]},
    {"profile": "apps", "applications": ["chrome.exe';whoami"]}, {"profile": "apps", "applications": ["x.exe"] * 9},
    {"profile": "apps", "applications": ["İ.exe"]},
    {"profile": "system", "applications": []}, {"profile": "legacy", "service": "Spooler"},
    {"profile": "service"}, {"profile": "apps", "start_once": True}, {"profile": "unknown"},
])
def test_invalid_profile_requests_do_not_create_watches(fields):
    operator = enrolled()
    url = f"/api/helpnet/devices/{DEVICE}/watch"
    assert call(operator, "POST", url, json={"minutes": 1, **fields}).status_code == 422
    assert support.watch_state(DEVICE)["state"] == "idle"


def test_migration_v1_keeps_legacy_seen_times_and_service_permissions(tmp_path):
    enrolled()
    support.start_watch(DEVICE, 5)
    other = "client-" + "b" * 24
    support.issue(other, "other", "10.203.77.132", __import__("hashlib").sha256(TOKEN.encode()).hexdigest())
    support.register(other, TOKEN, "10.203.77.132", HANDLE, "OTHER")
    support.start_watch(other, 5, "Spooler", True)
    path = tmp_path / "helpnet_support.sqlite3"
    with sqlite3.connect(path) as conn:
        before = conn.execute("SELECT device,started,until,next,last_ok,lease,state,error FROM watches ORDER BY device").fetchall()
        conn.execute("INSERT INTO watch_seen VALUES (?,?)", (DEVICE, "old-legacy-key"))
        conn.executescript("""ALTER TABLE watches RENAME TO old_watches;
            CREATE TABLE watches (device TEXT PRIMARY KEY REFERENCES devices(id),started REAL NOT NULL,until REAL NOT NULL,
                next REAL NOT NULL,last_ok REAL,lease TEXT,state TEXT NOT NULL,error TEXT);
            INSERT INTO watches SELECT device,started,until,next,last_ok,lease,state,error FROM old_watches;
            DROP TABLE old_watches; PRAGMA user_version=1;""")
    assert support.watch_state(DEVICE)["profile"] == "legacy"
    assert support.watch_state(other)["profile"] == "service" and support.watch_state(other)["repair"] is True
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT device,started,until,next,last_ok,lease,state,error FROM watches ORDER BY device").fetchall() == before
        assert conn.execute("SELECT event_key FROM watch_seen WHERE device=?", (DEVICE,)).fetchone()[0] == "old-legacy-key"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4


def test_worker_new_profile_dedup_limit_note_error_and_stop(monkeypatch):
    enrolled()
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    support.start_watch(DEVICE, 5, profile="apps", applications=["chrome.exe"])
    responses = [payload(limited=True), payload(limited=True), payload(status="unavailable", error="access_denied", events=[])]
    args_seen = []

    def collect(device, name, args):
        assert device == DEVICE and name == "events"
        args_seen.append(args)
        return responses.pop(0)

    monkeypatch.setattr(helpnet_diagnostics, "collect", collect)
    assert helpnet_watch.tick()
    assert args_seen[0]["profile"] == "apps" and args_seen[0]["applications"] == ["chrome.exe"]
    clock[0] += 61
    assert helpnet_watch.tick()
    texts = [item["body"] for item in support.history(DEVICE)]
    assert sum("Fixture event" in text for text in texts) == 1
    assert sum("Неполная выборка Windows" in text for text in texts) == 1
    last_ok = support.watch_state(DEVICE)["last_ok"]
    clock[0] += 61
    assert helpnet_watch.tick()
    state = support.watch_state(DEVICE)
    assert "Нет доступа" in state["error"] and state["last_ok"] == last_ok
    support.stop_watch(DEVICE)
    assert not helpnet_watch.tick()


def test_partial_recovery_reports_coverage_gap_before_next_complete_sample(monkeypatch):
    enrolled()
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    support.start_watch(DEVICE, 5, profile="system")
    responses = [payload("system", status="unavailable", error="access_denied", events=[]),
                 payload("system", limited=True), payload("system"), payload("system", limited=True)]
    monkeypatch.setattr(helpnet_diagnostics, "collect", lambda *args: responses.pop(0))
    assert helpnet_watch.tick() and support.watch_state(DEVICE)["last_ok"] is None
    clock[0] += 61
    assert helpnet_watch.tick()
    state = support.watch_state(DEVICE)
    assert state["last_ok"] == clock[0] and state["error"] is None
    texts = [item["body"] for item in support.history(DEVICE)]
    assert "Связь восстановлена." in texts
    assert sum("Неполная выборка Windows" in text for text in texts) == 1
    for _ in range(2):
        clock[0] += 61
        assert helpnet_watch.tick()
    assert sum("Неполная выборка Windows" in item["body"] for item in support.history(DEVICE)) == 1


def test_legacy_worker_uses_original_seen_key_without_channel(monkeypatch):
    enrolled()
    support.start_watch(DEVICE, 5)
    item = event()
    item.pop("channel")
    key = json.dumps([item["time"], item["record"], item["provider"]], ensure_ascii=False)
    with support._connection(write=True) as conn:
        conn.execute("INSERT INTO watch_seen VALUES (?,?)", (DEVICE, key))
    monkeypatch.setattr(helpnet_diagnostics, "collect", lambda device, name, args: {"events": [item]})
    assert helpnet_watch.tick()
    assert not any("Fixture event" in row["body"] for row in support.history(DEVICE))


def test_oneoff_default_remains_legacy_explicit_scope_and_unavailable_not_empty(monkeypatch):
    operator = enrolled()
    seen = []

    def collect(device, name, args):
        seen.append((device, name, args))
        return payload(args.get("profile", "apps")) if "profile" in args else {"events": []}

    monkeypatch.setattr(helpnet_diagnostics, "collect", collect)
    url = f"/api/helpnet/devices/{DEVICE}/diagnostics/events"
    assert call(operator, "POST", url).is_success and set(seen[-1][2]) == {"since"}
    assert call(operator, "POST", url, json={"profile": "system"}).is_success and seen[-1][2]["profile"] == "system"
    assert call(operator, "POST", url, json={"profile": "apps", "applications": ["CHROME.EXE"]}).is_success
    assert seen[-1][2]["applications"] == ["chrome.exe"]
    assert call(operator, "POST", url, json={"profile": "system", "applications": []}).status_code == 422
    monkeypatch.setattr(helpnet_diagnostics, "collect", lambda *args: payload("system", status="unavailable", error="channel_unavailable", events=[]))
    assert call(operator, "POST", url, json={"profile": "system"}).status_code == 502


def test_fixed_script_compression_and_windows_command_budget():
    apps = [str(index) + "a" * 75 + ".exe" for index in range(8)]
    script = helpnet_mcp.events_script(1700000000, "apps", apps)
    wrapper = helpnet_mcp._compact_read_script(script)
    assert len(ssh._powershell_remote_command("$ErrorActionPreference='Stop';" + wrapper + " | ConvertTo-Json -Depth 5 -Compress")) < 8000
    with pytest.raises(ValueError):
        helpnet_mcp._compact_read_script("x" * 16001)
    with pytest.raises(ValueError):
        helpnet_mcp.validate_event_payload(payload(events=[event(application="other.exe")]), "apps", ["chrome.exe"])


def test_malformed_profile_and_collector_payload_fail_validation(monkeypatch):
    with pytest.raises(support.Rejected):
        support.watch_options(profile=[])
    monkeypatch.setattr(support, "target", lambda device: {})
    for args in ([], {"since": 1700000000, "profile": []}):
        with pytest.raises(ValueError):
            helpnet_mcp.probe(DEVICE, "events", args)
    for fields in ({"status": []}, {"status": "unavailable", "error": []},
                   {"status": "unavailable", "error": "arbitrary"}):
        with pytest.raises(ValueError):
            helpnet_mcp.validate_event_payload(payload(**fields), "apps")


@pytest.mark.skipif(os.name != "nt" or not shutil.which("powershell"), reason="Windows PowerShell 5.1 fixture")
@pytest.mark.parametrize("applications,records,skipped", [([], ["1", "2", "3", "4", "5"], 0), (["chrome.exe"], ["1", "3", "5"], 1),
                                                       (["chrome.exe", *[f"app{index}.exe" for index in range(7)]], ["1", "3", "5"], 1)])
@pytest.mark.parametrize("compressed", [False, True])
def test_powershell5_structured_app_filter_and_local_decode(tmp_path, compressed, applications, records, skipped):
    prefix = r"""$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
function New-Row($record,$provider,$code,$xml,$message) {
  $r=[pscustomobject]@{RecordId=$record;ProviderName=$provider;Id=$code;Level=2;TimeCreated=[datetime]'2026-11-06T10:00:00Z';Message=$message;XmlValue=$xml}
  $r | Add-Member ScriptMethod ToXml {$this.XmlValue} -PassThru
}
function Get-WinEvent {
  [CmdletBinding()]param($ListLog,$FilterHashtable,$MaxEvents)
  if ($ListLog) {return [pscustomobject]@{LogName=$ListLog;IsEnabled=$true}}
  New-Row 1 'Application Error' 1000 '<Event xmlns="urn:fixture"><EventData><Data Name="AppName">C:\Apps\chrome.exe</Data></EventData></Event>' 'Selected application'
  New-Row 2 'Application Error' 1000 '<Event><EventData><Data Name="AppName">other.exe</Data></EventData></Event>' 'chrome.exe appears only in Message'
  New-Row 3 'Windows Error Reporting' 1001 '<Event><EventData><Data Name="P1">chrome.exe</Data></EventData></Event>' 'WER actual P1'
  New-Row 4 'Application Hang' 1002 '<Event><EventData><Data Name="Unrelated">chrome.exe</Data></EventData></Event>' 'Unknown application'
  New-Row 5 'Application Hang' 1002 '<Event><EventData><Data Name="ExeFileName">C:\Apps\CHROME.EXE</Data></EventData></Event>' 'Hang actual executable'
}
"""
    script = helpnet_mcp.events_script(1700000000, "apps", applications)
    selected = helpnet_mcp._compact_read_script(script) if compressed else script
    path = tmp_path / "fixture.ps1"
    path.write_text(prefix + "\n& {" + selected + "} | ConvertTo-Json -Depth 5 -Compress", encoding="ascii")
    result = subprocess.run([shutil.which("powershell"), "-NoProfile", "-NonInteractive", "-File", str(path)], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    value = json.loads(result.stdout.decode("utf-8-sig"))
    assert value["status"] == "ok" and value["skipped_application"] == skipped and value["limited"] is bool(skipped)
    assert [row["record"] for row in value["events"]] == records
    assert all(row["channel"] == "Application" for row in value["events"])
    if applications:
        assert all(row["application"] == "chrome.exe" for row in value["events"])
    helpnet_mcp.validate_event_payload(value, "apps", applications)


@pytest.mark.skipif(os.name != "nt" or not shutil.which("powershell"), reason="Windows PowerShell 5.1 fixture")
@pytest.mark.parametrize("scenario", ["ok", "empty", "denied", "missing", "disabled"])
def test_powershell5_system_filters_and_truthful_channel_failures(tmp_path, scenario):
    prefix = r"""
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
function Get-WinEvent {
  [CmdletBinding()]param($ListLog,$FilterHashtable,$MaxEvents)
  if ($ListLog) {
    if ($testScenario -eq 'missing') {
      $PSCmdlet.ThrowTerminatingError([Management.Automation.ErrorRecord]::new([Exception]::new('fixture'),'NoMatchingLogsFound',[Management.Automation.ErrorCategory]::ObjectNotFound,$null))
    }
    return [pscustomobject]@{LogName=$ListLog;IsEnabled=($testScenario -ne 'disabled')}
  }
  if ($testScenario -eq 'disabled') {throw 'Disabled channel must not be queried'}
  if ($MaxEvents -ne 256 -or $FilterHashtable.Count -ne 2 -or $FilterHashtable[0].LogName -ne 'System' -or
      ($FilterHashtable[0].Level -join ',') -ne '1,2' -or $FilterHashtable[1].ProviderName -ne 'User32' -or $FilterHashtable[1].Id -ne 1074) {throw 'Unexpected query'}
  if ($testScenario -eq 'denied') {throw [UnauthorizedAccessException]::new('fixture')}
  if ($testScenario -eq 'empty') {
    $PSCmdlet.ThrowTerminatingError([Management.Automation.ErrorRecord]::new([Exception]::new('fixture'),'NoMatchingEventsFound',[Management.Automation.ErrorCategory]::ObjectNotFound,$null))
  }
  [pscustomobject]@{RecordId=8;ProviderName='User32';Id=1074;Level=4;TimeCreated=[datetime]'2026-11-06T10:00:00Z';Message=('x'*1000)}
}
"""
    script = helpnet_mcp._compact_read_script(helpnet_mcp.events_script(1700000000, "system"))
    path = tmp_path / "system-fixture.ps1"
    path.write_text("$testScenario='" + scenario + "';\n" + prefix + "\n& {" + script + "} | ConvertTo-Json -Depth 5 -Compress", encoding="ascii")
    result = subprocess.run([shutil.which("powershell"), "-NoProfile", "-NonInteractive", "-File", str(path)], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    value = json.loads(result.stdout.decode("utf-8-sig"))
    helpnet_mcp.validate_event_payload(value, "system")
    if scenario in {"denied", "missing", "disabled"}:
        assert value["status"] == "unavailable" and value["events"] == []
        assert value["error"] == ("access_denied" if scenario == "denied" else "channel_unavailable")
        with pytest.raises(support.Rejected):
            helpnet_diagnostics.event_payload(value, "system")
    elif scenario == "empty":
        assert value["status"] == "ok" and value["events"] == [] and value["limited"] is False
    else:
        assert value["status"] == "ok" and value["limited"] is True
        assert len(value["events"][0]["description"]) == 600 and value["events"][0]["channel"] == "System"
