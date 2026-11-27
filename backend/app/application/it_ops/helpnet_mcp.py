"""Device-bound MCP worker with pinned SSH and verified Windows identity."""
from __future__ import annotations

import json
import base64
import gzip
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tempfile

from app.application.skill_services import ssh
from app.core.skill_modules import require_current
from app.infrastructure.encoding import decode_console
from app.infrastructure.it_ops import support
from app.infrastructure.text import truncate_middle

SNAPSHOT = r"""
$p = @(Get-Process explorer,EXCEL -ErrorAction SilentlyContinue | Select-Object Id,ProcessName,SessionId)
$d = [IO.DriveInfo]::new($env:SystemDrive+'\')
# Helpnet's standard SSH user may not access CIM. Match live netsh metrics
# by numeric index to the driver's NCF_PHYSICAL flag, not to an adapter name.
$networkStatus = 'ok'
try {
    $rows = & "$env:SystemRoot\System32\netsh.exe" interface ipv4 show interfaces
    if ($LASTEXITCODE -ne 0) { throw 'netsh failed' }
    $metrics = @{}
    foreach ($line in $rows) {
        if ($line -match '^\s*(\d+)\s+(\d+)\s+\d+\s+') { $metrics[[int]$Matches[1]] = [int]$Matches[2] }
    }
    if (!$metrics.Count) { throw 'No IPv4 metrics returned' }
    $physicalIds = @{}
    $class = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}'
    foreach ($entry in Get-ChildItem -LiteralPath $class -ErrorAction SilentlyContinue) {
        $id = $entry.GetValue('NetCfgInstanceId')
        if ($id -and ([int]$entry.GetValue('Characteristics') -band 4)) { $physicalIds[$id] = $true }
    }
    $physical = @(foreach ($nic in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
        if ($nic.OperationalStatus -ne 'Up' -or !$physicalIds[$nic.Id] -or
            !$nic.Supports([Net.NetworkInformation.NetworkInterfaceComponent]::IPv4)) { continue }
        $idx = $nic.GetIPProperties().GetIPv4Properties().Index
        # Summary metrics do not distinguish a manual value from an automatic one.
        [ordered]@{InterfaceAlias=$nic.Name;InterfaceMetric=$metrics[$idx];AutomaticMetric=$null}
    })
} catch { $networkStatus = 'unavailable'; $physical = $null }
[ordered]@{hostname=$env:COMPUTERNAME;local_time=(Get-Date).ToString('o');free_bytes=$d.AvailableFreeSpace;processes=$p;physical_ipv4=$physical;network_status=$networkStatus}
"""
EVENTS = """
$items = @()
try {
  $rows = Get-WinEvent -FilterHashtable @{LogName='Application';Id=1000,1001,1002;StartTime=$since} -MaxEvents 256 -ErrorAction Stop
  if (@($rows).Count -eq 256) {$limited=$true}
  foreach ($row in $rows) {
    if ($row.ToXml() -match '(?i)\\b(explorer|excel)\\.exe\\b') {
      $items += @{record=[string]$row.RecordId;time=$row.TimeCreated.ToUniversalTime().ToString('o');provider=$row.ProviderName;code=$row.Id;description=([string]$row.Message).Substring(0,[Math]::Min(600,([string]$row.Message).Length))}
    }
  }
} catch { if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*') { throw } }
[ordered]@{hostname=$env:COMPUTERNAME;at=(Get-Date).ToUniversalTime().ToString('o');limited=$limited;events=@($items)}
"""
PROFILE_EVENTS = r"""
$items = @(); $rows = @(); $status = 'ok'; $failure = $null; $skipped = 0; $remaining = 100000; $channelDisabled = $false
try {
  $log = Get-WinEvent -ListLog $channel -ErrorAction Stop
  if (!$log.IsEnabled) { $channelDisabled = $true; throw 'Disabled event channel' }
  try { $rows = @(Get-WinEvent -FilterHashtable $filters -MaxEvents 256 -ErrorAction Stop) }
  catch { if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*') { throw } }
  if ($rows.Count -eq 256) { $limited = $true }
  foreach ($row in $rows) {
    $application = $null
    if ($channel -eq 'Application') {
      $fields = switch ($row.ProviderName) {
        'Application Error' { @('AppName','ApplicationName','ImageName','AppPath') }
        'Windows Error Reporting' { @('AppName','ApplicationName','ImageName','P1') }
        'Application Hang' { @('AppName','ApplicationName','ImageName','ExeFileName','Path') }
      }
      [xml]$xml = $row.ToXml()
      foreach ($field in $fields) {
        foreach ($node in $xml.SelectNodes("//*[local-name()='EventData']/*[local-name()='Data']")) {
          if ($node.GetAttribute('Name') -ine $field) { continue }
          $candidate = [IO.Path]::GetFileName([string]$node.InnerText)
          if ($candidate -cmatch '^[A-Za-z0-9][A-Za-z0-9_. -]{0,75}\.[eE][xX][eE]$') { $application = $candidate.ToLowerInvariant(); break }
        }
        if ($application) { break }
      }
      if ($wanted.Count -gt 0) {
        if (!$application) { $skipped++; $limited = $true; continue }
        if ($wanted -inotcontains $application) { continue }
      }
    }
    if ($remaining -le 0) { $limited = $true; break }
    $message = [string]$row.Message
    $size = [Math]::Min(600,[Math]::Min($remaining,$message.Length))
    if ($size -lt $message.Length) { $limited = $true }
    $description = $message.Substring(0,$size); $remaining -= $size
    $items += @{channel=$channel;record=[string]$row.RecordId;time=$row.TimeCreated.ToUniversalTime().ToString('o');provider=[string]$row.ProviderName;
      code=[int]$row.Id;level=[int]$row.Level;application=$application;description=$description}
  }
} catch {
  $status = 'unavailable'
  $failure = if ($_.Exception -is [UnauthorizedAccessException] -or $_.CategoryInfo.Category -eq 'PermissionDenied') {'access_denied'}
    elseif ($channelDisabled -or $_.FullyQualifiedErrorId -like 'NoMatchingLogsFound*') {'channel_unavailable'} else {'query_failed'}
}
[ordered]@{hostname=$env:COMPUTERNAME;at=(Get-Date).ToUniversalTime().ToString('o');profile=$eventProfile;status=$status;error=$failure;
  limited=$limited;skipped_application=$skipped;events=@($items)}
"""


def events_script(since, profile="legacy", applications=None):
    options = support.watch_options(profile=profile, applications=applications)
    if options["profile"] == "service":
        raise ValueError("Для службы используйте проверку состояния службы.")
    if type(since) is not int or not 0 < since < 4102444800:
        raise ValueError("Некорректное время выборки.")
    prefix = "$limited=$false;$since=[DateTimeOffset]::FromUnixTimeSeconds(" + str(since) + ").LocalDateTime;"
    if options["profile"] == "legacy":
        return prefix + EVENTS
    if options["profile"] == "apps":
        channel = "Application"
        filters = ",".join("@{LogName='Application';ProviderName='" + provider + "';Id=" + str(code) + ";StartTime=$since}"
                           for provider, code in (("Application Error", 1000), ("Windows Error Reporting", 1001), ("Application Hang", 1002)))
    else:
        channel = "System"
        filters = "@{LogName='System';Level=1,2;StartTime=$since},@{LogName='System';ProviderName='User32';Id=1074;StartTime=$since}"
    return (prefix + f"$eventProfile='{options['profile']}';$channel='{channel}';$filters=@({filters});"
            + "$wanted=[string[]](ConvertFrom-Json '" + json.dumps(options["applications"])
            + "');if($null -eq $wanted){$wanted=@()};" + PROFILE_EVENTS)


def validate_event_payload(payload, profile, applications=None):
    if profile == "legacy":
        return payload
    options = support.watch_options(profile=profile, applications=applications)
    if (not isinstance(payload, dict) or payload.get("profile") != profile
            or not isinstance(payload.get("status"), str) or payload["status"] not in {"ok", "unavailable"}
            or type(payload.get("limited")) is not bool
            or type(payload.get("skipped_application")) is not int or not 0 <= payload["skipped_application"] <= 256
            or not isinstance(payload.get("events"), list) or len(payload["events"]) > 256):
        raise ValueError("Некорректный результат журнала Windows.")
    if payload["status"] == "unavailable" and (not isinstance(payload.get("error"), str)
            or payload["error"] not in {"access_denied", "channel_unavailable", "query_failed"}):
        raise ValueError("Некорректная причина недоступности журнала Windows.")
    allowed = {("Application Error", 1000), ("Windows Error Reporting", 1001), ("Application Hang", 1002)}
    total = 0
    for event in payload["events"]:
        if (not isinstance(event, dict) or event.get("channel") != ("Application" if profile == "apps" else "System")
                or not isinstance(event.get("record"), str) or not event["record"].isascii() or not event["record"].isdecimal()
                or len(event["record"]) > 24 or not isinstance(event.get("time"), str) or not 1 <= len(event["time"]) <= 64
                or not isinstance(event.get("provider"), str) or not 1 <= len(event["provider"]) <= 120
                or type(event.get("code")) is not int or not isinstance(event.get("description"), str) or len(event["description"]) > 600):
            raise ValueError("Некорректная запись журнала Windows.")
        if profile == "apps":
            application = event.get("application")
            if ((event["provider"], event["code"]) not in allowed
                    or application is not None and (not isinstance(application, str) or not re.fullmatch(support.APPLICATION_NAME_PATTERN, application))
                    or options["applications"] and (not isinstance(application, str) or application.lower() not in options["applications"])):
                raise ValueError("Запись не относится к выбранному профилю программ.")
        elif type(event.get("level")) is not int or (event["level"] not in (1, 2) and (event["provider"], event["code"]) != ("User32", 1074)):
            raise ValueError("Запись не относится к выбранному профилю Windows.")
        total += len(event["description"])
    if total > 100000 or payload["skipped_application"] and not payload["limited"]:
        raise ValueError("Результат журнала превысил границы выборки.")
    return payload


def _compact_read_script(script):
    """Keep the fixed collector within Windows SSH's command-line limit; one shared SSH encoder remains."""
    if len(script) > 16000:
        raise ValueError("Фиксированная проверка превысила допустимый размер.")
    encoded = base64.b64encode(gzip.compress(script.encode("utf-8"), mtime=0)).decode("ascii")
    return ("$ms=[IO.MemoryStream]::new([Convert]::FromBase64String('" + encoded + "'),$false);"
            "$gz=[IO.Compression.GZipStream]::new($ms,[IO.Compression.CompressionMode]::Decompress);"
            "$reader=[IO.StreamReader]::new($gz,[Text.Encoding]::UTF8);"
            "try {$buf=New-Object char[] 16001;$count=$reader.ReadBlock($buf,0,16001);"
            "if ($count -gt 16000 -or $reader.Peek() -ne -1) {throw 'Read script limit exceeded'};"
            "& ([scriptblock]::Create([string]::new($buf,0,$count)))} finally {$reader.Dispose();$gz.Dispose();$ms.Dispose()}")
# One command may be a silent installer (owner's decision 11.11.2026: the service account is a local administrator
# and Elira installs software together with the operator); 60 seconds were enough for diagnostics only.
MAX_POWERSHELL_SECONDS = 1800
# Windows SSH refuses a longer remote command line.
_WINDOWS_SSH_COMMAND_CHARS = 8000
# PowerShell reads U+2018..U+201B as a single quote too; doubling only "'" let a typographic apostrophe close
# the literal (16.11.2026). The same rule as PowerShell's own EscapeSingleQuotedStringContent.
_SINGLE_QUOTES = re.compile("['\u2018\u2019\u201a\u201b]")
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
_IDENTITY_MISMATCH = "Host identity mismatch"


def _operator_script(script):
    """The operator's script runs to its end with PowerShell's default Continue (John 16.11.2026): under Stop,
    PowerShell 5.1 ended the script on the first stderr line of a native program even with 2>$null. Stop stays
    for the frame. *>&1 keeps Write-Host and warnings out of the JSON on stdout, the list keeps output written
    before a throw, and the global exit code is read because assigning $LASTEXITCODE here would shadow it.
    $private: hides the frame's variables from the script, which runs in a child scope."""
    literal = _SINGLE_QUOTES.sub(lambda match: match.group() * 2, script)
    return ("$global:LASTEXITCODE=0;$private:o=[Collections.Generic.List[object]]::new();$private:c=0;"
            "try {$ErrorActionPreference='Continue';& ([scriptblock]::Create('" + literal + "')) *>&1 | "
            "ForEach-Object {$o.Add($_)};$c=$global:LASTEXITCODE} catch {$o.Add($_);$c=1} "
            "finally {$ErrorActionPreference='Stop'};"
            "[ordered]@{hostname=$env:COMPUTERNAME;exit_code=[int]$c;output=[string]($o | Out-String -Width 240);"
            "ps_errors=@($o | Where-Object {$_ -is [Management.Automation.ErrorRecord] -and "
            "$_.FullyQualifiedErrorId -notlike 'NativeCommandError*'} | Select-Object -First 20 | "
            "ForEach-Object {[string]$_})}")


def _identity_frame(hostname, script):
    return ("$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
            f"if ($env:COMPUTERNAME -ine '{hostname}') {{throw '{_IDENTITY_MISMATCH}'}};"
            "& {" + script + "} | ConvertTo-Json -Depth 5 -Compress")


def _longest_operator_script():
    """Characters of a script that still fit the Windows SSH command line. Every character of the basic
    plane costs the same after UTF-16 and base64; a Windows computer name has at most 15 characters."""
    low, high = 0, _WINDOWS_SSH_COMMAND_CHARS
    while low < high:
        middle = (low + high + 1) // 2
        command = ssh._powershell_remote_command(_identity_frame("X" * 15, _operator_script("x" * middle)))
        low, high = (middle, high) if len(command) <= _WINDOWS_SSH_COMMAND_CHARS else (low, middle - 1)
    return low


MAX_POWERSHELL_SCRIPT_CHARS = _longest_operator_script()
_TOO_LONG = (f"Скрипт не помещается в команду Windows SSH: предел {MAX_POWERSHELL_SCRIPT_CHARS} знаков, "
             "одинарная кавычка считается за две. Разделите проверку на несколько шагов.")
TOOLS = [
    {"name": "powershell", "description": "PowerShell on this registered Windows PC",
     "inputSchema": {"type": "object", "properties": {
         "script": {"type": "string", "minLength": 1, "maxLength": MAX_POWERSHELL_SCRIPT_CHARS},
         "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_POWERSHELL_SECONDS}},
         "required": ["script"], "additionalProperties": False}},
    {"name": "snapshot", "description": "Windows processes, session IDs and disk space",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "events", "description": "Bounded Windows events; default legacy Explorer/Excel, explicit apps or system profile",
     "inputSchema": {"type":"object","properties":{"since":{"type":"integer"},
         "profile":{"type":"string","enum":["legacy","apps","system"]},
         "applications":{"type":"array","maxItems":8,"items":{"type":"string","pattern":support.APPLICATION_NAME_PATTERN}}},
         "required":["since"],"additionalProperties":False}},
    {"name":"service_status","description":"Read the state of a named Windows service",
     "inputSchema":{"type":"object","properties":{"service":{"type":"string"}},"required":["service"],"additionalProperties":False}},
    {"name":"service_start","description":"Consume one operator-approved attempt to start a stopped service",
     "inputSchema":{"type":"object","properties":{"service":{"type":"string"},"permit":{"type":"string"}},
                    "required":["service","permit"],"additionalProperties":False}},
]


class SshSetupRequired(RuntimeError):
    """Operator setup is required; retrying a command cannot supply identity."""

    MESSAGES = {
        "operator_profile_missing": "SSH-профиль Helpnet не настроен на операторском ПК.",
        "operator_key_missing": "Для ПК требуется персональный ключ доступа оператора.",
        "host_key_missing": "Для ПК требуется проверенный SSH host key.",
    }

    def __init__(self, code: str):
        if code not in self.MESSAGES:
            raise ValueError("Unknown Helpnet SSH setup reason")
        self.code = code
        super().__init__(self.MESSAGES[code])


def probe(device, name, args):
    target = support.target(device)
    if not isinstance(args, dict):
        raise ValueError("Некорректные аргументы диагностики.")
    timeout = 18
    if name == "powershell":
        if (set(args) - {"script", "timeout"} or not isinstance(args.get("script"), str) or not args["script"].strip()
                or type(args.get("timeout", 30)) is not int or not 1 <= args.get("timeout", 30) <= MAX_POWERSHELL_SECONDS):
            raise ValueError("Некорректный PowerShell-запрос.")
        if _LONE_SURROGATE.search(args["script"]):
            # A guessed repair could run another command as administrator on a client PC.
            raise ValueError("Скрипт повреждён при передаче на сервер Helpnet: в тексте есть недопустимые символы. "
                             "На ПК он не отправлен. Это не связь с ПК, повтор той же команды не поможет.")
        if len(args["script"]) > MAX_POWERSHELL_SCRIPT_CHARS:
            raise ValueError(_TOO_LONG)
        # Only a deadline explicitly supplied by the caller ends PowerShell.
        # The agent's observation interval belongs to the common execution loop.
        timeout = args.get("timeout")
        # Keep the script as a literal inside the single shared SSH encoder.
        # Double base64 encoding exhausts Windows' command-line budget quickly.
        script = _operator_script(args["script"])
    elif name == "snapshot" and args == {}:
        script = SNAPSHOT
    elif name == "events" and "since" in args and not set(args) - {"since", "profile", "applications"}:
        profile = args.get("profile", "legacy")
        if not isinstance(profile, str) or profile not in {"legacy", "apps", "system"}:
            raise ValueError("Некорректный профиль журнала.")
        script = events_script(args["since"], profile, args.get("applications"))
        if profile != "legacy":
            script = _compact_read_script(script)
    elif name in ("service_status","service_start") and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", str(args.get("service",""))):
        service = args["service"]
        fields = {"service","permit"} if name == "service_start" else {"service"}
        if set(args) != fields:
            raise ValueError("Некорректные аргументы службы.")
        script = f"$s=Get-Service -Name '{service}' -ErrorAction Stop;"
        if name == "service_start":
            support.consume_service_permit(device,service,args["permit"])
            script += "if ($s.Status -eq 'Stopped') { $s.Start(); $s.WaitForStatus('Running',[TimeSpan]::FromSeconds(6)) };$s.Refresh();"
        script += "[ordered]@{hostname=$env:COMPUTERNAME;service=$s.Name;state=[string]$s.Status}"
    else:
        raise ValueError("Неизвестная операция диагностики.")
    root = os.getenv("ELIRA_HELPNET_SSH_ROOT")
    if not root and os.getenv("ELIRA_HELPNET_OPERATOR_ROOT"):
        root = str(Path(os.environ["ELIRA_HELPNET_OPERATOR_ROOT"]) / "secrets/wireguard/elira-ssh")
    if not root:
        raise SshSetupRequired("operator_profile_missing")
    directory = Path(root) / device
    key = directory / "identity"
    if not key.is_file():
        raise SshSetupRequired("operator_key_missing")
    if not target["host_key"]:
        raise SshSetupRequired("host_key_missing")
    exe = str(Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe") if os.name == "nt" else "ssh"
    port = int(os.getenv("ELIRA_HELPNET_SSH_PORT", "22"))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid operator SSH port")
    hostname = target["hostname"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}",hostname):
        raise ValueError("Invalid registered hostname")
    ps = _identity_frame(hostname, script)
    # An older live linux-admin skill must stop the call here, before the PC runs anything,
    # not after it (16.11.2026): the result is read with the skill's own functions.
    require_current(ssh)
    with tempfile.TemporaryDirectory(prefix="host-", dir=directory) as temp:
        hosts = Path(temp) / "known_hosts"
        hosts.write_text(device + " " + target["host_key"] + "\n", encoding="ascii")
        remote_command = ssh._powershell_remote_command(ps)
        if len(remote_command) > _WINDOWS_SSH_COMMAND_CHARS:
            raise RuntimeError(_TOO_LONG)
        argv = [exe, "-n", "-T", "-F", os.devnull, "-p", str(port), "-o", "BatchMode=yes",
                "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=none",
                "-o", "ConnectTimeout=5", "-o", "HostKeyAlias=" + device,
                "-o", 'UserKnownHostsFile="' + hosts.as_posix() + '"',
                "-i", str(key), "-l", "helpnet-elira", target["address"], remote_command]
        payload = _execute(device, target, argv, timeout=timeout)
        return validate_event_payload(payload, args.get("profile", "legacy"), args.get("applications")) if name == "events" else payload


def _execute(device, target, argv, *, timeout=18):
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        deadline = time.monotonic() + timeout if timeout is not None else None
        try:
            while True:
                try:
                    stdout, stderr = proc.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    if support.target(device) != target:
                        raise RuntimeError("Идентичность ПК изменилась во время SSH-проверки.")
                    if deadline is not None and time.monotonic() >= deadline:
                        raise RuntimeError("Истекло время ответа SSH.")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    if proc.returncode == 255:  # ssh's own failure: the command did not reach PowerShell on the PC
        error = stderr.decode("utf-8", "replace").lower()
        if "host key verification failed" in error or "host identification has changed" in error:
            raise RuntimeError("Проверка SSH-ключа хоста отклонена. Требуется сверка идентичности ПК.")
        if "permission denied" in error or "bad permissions" in error:
            raise RuntimeError("SSH отклонил ключ доступа. Проверьте учётную запись и права на файлы ключей.")
        if "connection refused" in error or "timed out" in error:
            raise RuntimeError("Служба SSH недоступна через VPN.")
        raise RuntimeError("SSH не подтвердил соединение с ПК. Проверьте VPN, ключи и права.")
    if len(stdout) > 524288:
        raise RuntimeError("Ответ Windows превысил допустимый размер.")
    if proc.returncode or not stdout.strip():
        raise _powershell_failure(proc.returncode, stdout, stderr)
    try:
        payload = json.loads(stdout.decode("utf-8-sig"))
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise _powershell_failure(proc.returncode, stdout, stderr)
    if str(payload.get("hostname", "")).casefold() != target["hostname"].casefold():
        raise RuntimeError("Имя ПК по SSH не совпало с регистрацией.")
    if support.target(device) != target:
        raise RuntimeError("Идентичность ПК изменилась во время SSH-проверки.")
    return payload


def _powershell_failure(code, stdout, stderr):
    """PowerShell on the PC answered (any exit code but ssh's 255): say what it said, not "check the VPN".
    stderr comes before the frame switches the console to UTF-8 too, then it is the OEM code page.
    A successful call also writes progress records there, so stderr alone is no failure."""
    errors, _warnings, other = ssh._powershell_streams(decode_console(stderr))
    if _IDENTITY_MISMATCH in errors:
        return RuntimeError("Имя ПК по SSH не совпало с регистрацией.")
    if errors or other:
        return RuntimeError(f"PowerShell на ПК завершился с ошибкой (код {code}):\n" + truncate_middle(errors or other, 4000))
    if not stdout.strip():
        return RuntimeError(f"Скрипт завершил PowerShell командой exit {code}, вывод скрипта не сохранился. "
                            "Уберите exit: код последней программы и так придёт в exit_code.")
    return RuntimeError("ПК ответил, но ответ не разобран:\n" + truncate_middle(decode_console(stdout).strip(), 2000))


def serve(device, inp, out):
    if not re.fullmatch(r"client-[0-9a-f]{24}", device):
        raise ValueError("Invalid device identity")
    for line in inp:
        message = json.loads(line)
        if "id" not in message:
            continue
        reply = {"jsonrpc":"2.0","id":message["id"]}
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion":"2024-11-05","capabilities":{"tools":{}},"serverInfo":{"name":"Helpnet","version":"1"}}
        elif method == "tools/list":
            result = {"tools":TOOLS}
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                value = probe(device, params["name"], params.get("arguments", {}))
                result = {"content":[{"type":"text","text":json.dumps(value, ensure_ascii=False)}]}
            except SshSetupRequired as exc:
                result = {"isError": True, "content": [{"type": "text", "text": str(exc)}],
                          "_meta": {"helpnet/ssh_setup": exc.code}}
            except (ValueError, OSError, RuntimeError, support.Rejected) as exc:
                # Own refusals (argument checks, event limits) reach the model in their words; only
                # codec and OS faults have nothing it could act on.
                text = "Не удалось прочитать диагностику ПК." if isinstance(exc, (UnicodeError, OSError)) else str(exc)
                result = {"isError":True,"content":[{"type":"text","text":text}]}
        elif method == "ping":
            result = {}
        else:
            reply["error"] = {"code":-32601,"message":"Method not found"}
            result = None
        if result is not None:
            reply["result"] = result
        out.write(json.dumps(reply, ensure_ascii=True) + "\n")
        out.flush()


def main():
    # The worker declares its own JSON-RPC encoding: started without UTF-8 mode it read stdin as cp1251 and
    # spoiled every Cyrillic command (16.11.2026, 186 of 186). A byte that is still not UTF-8 stays a lone
    # surrogate, and probe() refuses it instead of sending a damaged command.
    sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape")
    sys.stdout.reconfigure(encoding="utf-8")
    serve(sys.argv[1], sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
