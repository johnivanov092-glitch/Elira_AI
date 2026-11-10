"""Local factory/catalog bridge for the fixed Helpnet maintenance protocol; no SSH or agent dispatch."""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import zipfile

from app.infrastructure.it_ops import maintenance as store, support
from app.infrastructure.it_ops.maintenance_schema import OPERATIONS
from app.infrastructure.it_ops import network_metric

_ID = re.compile(r"client-[a-f0-9]{24}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_BUILDER = "scripts/build-endpoint-update.py"
_DELEGATE = "scripts/client_maintenance_update.py"
_FINALIZER = "scripts/finalize-maintenance-registration.py"
REQUIRED_SOURCES = frozenset({
    _BUILDER, _DELEGATE, _FINALIZER, "scripts/client_metadata_update.py", "scripts/build-vpn-client.py",
    "scripts/client_branding.py", "client-package/Install-Helpnet.cmd", "client-package/Helpnet.ico", "client-package/brand-mark.png",
    "scripts/Set-HelpnetMaintenanceStore.ps1", "client-package/maintenance/Apply-HelpnetMaintenance.ps1",
    "scripts/add-helpnet-client.py", "scripts/publish-client-package.ps1", "scripts/publish-client-directory.ps1", "scripts/Helpnet-Paths.ps1",
    "scripts/configure-rustdesk-vpn.ps1", "client-package/Register-HelpnetElira.ps1", "client-package/Install-Helpnet.ps1",
    "client-package/Remove-Helpnet.ps1", "client-package/Set-HelpnetEliraSsh.ps1", "client-package/Set-HelpnetEndpointRefresh.ps1",
    "client-package/Refresh-HelpnetEndpoint.ps1", "client-package/Update-HelpnetBranding.ps1", "client-package/Show-Helpnet.ps1",
    "client-package/Get-HelpnetVendorSignature.ps1", "client-package/Get-HelpnetNetworkCheck.ps1", "client-package/Get-HelpnetPlatform.ps1",
    "client-package/maintenance/Update-HelpnetMetadata.ps1",
    *("client-package/maintenance/module/" + name for name in (
        "HelpnetMaintenance.Core.ps1", "HelpnetMaintenance.Components.ps1", "HelpnetMaintenance.Native.ps1",
        "Invoke-HelpnetMaintenance.ps1", "Bootstrap-HelpnetMaintenance.ps1", "Remove-HelpnetMaintenance.ps1", "Invoke-HelpnetSshServicing.ps1")),
})
# App-first deployment still admits the exact previous source profile. New
# builders require the helper; this does not update any installed module.
LEGACY_REQUIRED_SOURCES = REQUIRED_SOURCES - {"client-package/Get-HelpnetPlatform.ps1"}
_PLATFORM_MODULE_VERSION = "1-platform-v1"
_MAX_PACKAGE = 256 * 1024 * 1024


def _root():
    raw = os.getenv("ELIRA_HELPNET_OPERATOR_ROOT")
    if not raw:
        raise support.Rejected(503, "Локальная фабрика Helpnet не настроена.")
    try:
        return Path(raw).resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise support.Rejected(503, "Каталог локальной фабрики Helpnet недоступен.") from exc


def _plain(root, relative, *, exists=True):
    candidate = Path(relative)
    if candidate.is_absolute() or not candidate.parts or any(part in {"..", "."} for part in candidate.parts) or "\\" in str(relative):
        raise support.Rejected(503, "Путь пакета не соответствует фабрике Helpnet.")
    path = root / candidate
    for item in (root, *(root / Path(*candidate.parts[:count]) for count in range(1, len(candidate.parts) + 1))):
        if item.exists() and (item.is_symlink() or getattr(item.lstat(), "st_file_attributes", 0) & 0x400):
            raise support.Rejected(503, "Подмена пути фабрики Helpnet отклонена.")
    try:
        if not path.resolve(strict=exists).is_relative_to(root):
            raise support.Rejected(503, "Путь вне фабрики Helpnet отклонён.")
    except OSError as exc:
        raise support.Rejected(503, "Файл фабрики Helpnet недоступен.") from exc
    return path


def _json(root, relative, limit=2 * 1024 * 1024):
    try:
        path = _plain(root, relative)
        if not path.is_file() or path.stat().st_size > limit:
            raise ValueError("size")
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        raise support.Rejected(503, "Локальные данные фабрики не подтверждены.") from exc


def _sha(path):
    result = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                result.update(block)
    except OSError as exc:
        raise support.Rejected(503, "Файл фабрики Helpnet не прошёл сверку.") from exc
    return result.hexdigest()


def inventory():
    """Read canonical local public inventory/issuance ledgers; never call gateway status/recover."""
    root = _root()
    clients = _json(root, "clients.json")
    peers = _json(root, "artifacts/wireguard/peers.json")
    options = _json(root, "elira-support.json")
    if not isinstance(clients, list) or len(clients) > 2000 or not isinstance(peers, list) or len(peers) > 4000 or not isinstance(options, dict):
        raise support.Rejected(503, "Формат локального реестра Helpnet не подтверждён.")
    aliases = options.get("legacy_pilot_peers", {})
    if not isinstance(aliases, dict):
        raise support.Rejected(503, "Карта прежних подключений Helpnet повреждена.")
    result = {}
    for client in clients:
        if not isinstance(client, dict) or not all(isinstance(client.get(key), str) for key in ("peer", "name", "address")):
            raise support.Rejected(503, "Запись локального реестра Helpnet повреждена.")
        peer_name, label, address = client["peer"], client["name"], client["address"]
        try:
            numeric = ipaddress.IPv4Address(address)
        except ipaddress.AddressValueError as exc:
            raise support.Rejected(503, "Адрес локального реестра Helpnet повреждён.") from exc
        if not ipaddress.IPv4Address("10.203.77.130") <= numeric <= ipaddress.IPv4Address("10.203.77.223") or not 1 <= len(label) <= 120 or any(ord(char) < 32 for char in label):
            raise support.Rejected(503, "Поля локального реестра Helpnet повреждены.")
        matches = [peer for peer in peers if isinstance(peer, dict) and peer.get("name") == peer_name]
        if len(matches) != 1 or matches[0].get("role") != "client" or matches[0].get("address") != address:
            raise support.Rejected(503, "Локальные реестры подключений Helpnet расходятся.")
        peer = matches[0]
        try:
            public_key = base64.b64decode(peer.get("public_key", ""), validate=True)
            if len(public_key) != 32:
                raise ValueError("public key")
        except (ValueError, TypeError) as exc:
            raise support.Rejected(503, "Открытый ключ локального реестра не подтверждён.") from exc
        device = peer_name if _ID.fullmatch(peer_name) else None
        legacy = False
        if device is None:
            for identifier, binding in aliases.items():
                if (_ID.fullmatch(identifier) and isinstance(binding, dict)
                        and (binding.get("peer"), binding.get("address"), binding.get("public_key")) == (peer_name, address, peer.get("public_key"))):
                    try:
                        raw_key = base64.b64decode(binding["public_key"], validate=True)
                    except (ValueError, TypeError):
                        continue
                    if len(raw_key) == 32 and identifier == "client-" + hashlib.sha256(raw_key).hexdigest()[:24]:
                        device, legacy = identifier, True
        if device is None:
            continue  # Unmapped legacy peers are not guessed from display names.
        if device in result:
            raise support.Rejected(503, "Одна личность Helpnet указана несколько раз.")
        operation_file = "secrets/wireguard/enrollment/" + hashlib.sha256(label.casefold().encode("utf-8")).hexdigest() + ".json"
        operation = _json(root, operation_file) if (root / operation_file).exists() else None
        reason = None
        if not legacy and (not isinstance(operation, dict) or operation.get("id") != device.removeprefix("client-")
                           or operation.get("name") != label or operation.get("address") != address or operation.get("public_key") != peer.get("public_key")
                           or operation.get("completed") is not True):
            reason = "issuance_ledger_mismatch"
        revision = client.get("package_revision")
        if type(revision) is not int or not 1 <= revision <= 999:
            reason = reason or "source_revision_unknown"
        revocation_file = "secrets/wireguard/enrollment/revocations/" + device + ".json"
        if (root / revocation_file).exists():
            reason = "tombstoned"
        label_tombstone = operation_file.removesuffix(".json") + ".revocation.json"
        if (root / label_tombstone).exists():
            tombstone = _json(root, label_tombstone)
            if not isinstance(tombstone, dict):
                raise support.Rejected(503, "Квитанция отзыва Helpnet повреждена.")
            if tombstone.get("device") == device:
                reason = "tombstoned"
        public = {"id": device, "label": label, "source_peer": peer_name, "source_revision": revision,
                  "address": address, "public_key": peer.get("public_key"), "legacy": legacy, "blocked_reason": reason}
        public["binding_sha"] = store.digest(store.canonical(public))
        result[device] = public
    return result


def _binding(device, *, client=False):
    value = inventory().get(device)
    bookkeeping_only = value and value["blocked_reason"] in {"source_revision_unknown", "issuance_ledger_mismatch"}
    if not value or value["blocked_reason"] and not (client and bookkeeping_only):
        raise support.Rejected(403 if client else 410 if value and value["blocked_reason"] == "tombstoned" else 409,
                               "Личность или исходная выдача Helpnet не подтверждена.")
    return value


def status(device):
    source = source_status()
    return {**store.state(device), "protocol": 1, "source_ready": source["maintenance_source_ready"],
            "source_manifest_sha256": source["maintenance_source_manifest_sha256"]}


def devices():
    source = inventory()
    source_state = source_status()
    source_ready = source_state["maintenance_source_ready"]
    registered = {item["id"]: item for item in support.devices()}
    result = []
    for device in sorted(source.keys() | registered.keys()):
        binding = source.get(device)
        saved = support.enrollment_state(device)
        row = registered.get(device) or {"id": device, "label": binding["label"] if binding else "", "hostname": None, "display_name": "",
               "folder_id": None, "company": "", "registered": None, "revoked": saved.get("revoked"), "vpn_removal": saved.get("vpn_removal"),
               "unread": 0, "hostname_revision": 0, "hostname_ack_revision": 0, "previous_hostname": None,
               "hostname_changed_at": None, "last_receipt_at": None, "rename_pending": False}
        maintenance = store.state(device) if saved["state"] != "missing" else {
            "state": "needs_initial_patch", "credential_ready": False, "last_seen": None, "inventory_revision": 0, "capabilities": [], "components": [], "job": None}
        # Full hardware/software details belong to the selected-PC endpoint.
        maintenance.pop("computer", None)
        maintenance.pop("computer_received_at", None)
        maintenance.update(protocol=1, source_ready=source_ready, source_manifest_sha256=source_state["maintenance_source_manifest_sha256"])
        blocked = not binding or binding["blocked_reason"] or saved.get("vpn_removal") is not None
        active = saved["state"] == "registered"
        can_reregister = not active and not blocked
        mode = (None if not can_reregister else "reenroll" if saved["state"] == "revoked" and maintenance["credential_ready"] else
                "complete" if saved["state"] == "issued" and maintenance["credential_ready"] else "package")
        result.append({**row, "registration_state": saved["state"], "registration_active": active, "can_reregister": bool(can_reregister), "reregister_mode": mode,
                       "package_sync_required": bool(binding and binding["blocked_reason"] or _package_sync_required(device, binding)) if binding and saved["state"] != "missing" else False,
                       "eligibility_reason": binding["blocked_reason"] if binding and binding["blocked_reason"] else "factory_identity_missing" if not binding else
                       "retired" if saved.get("vpn_removal") is not None else "active" if active else "fresh_registration_required",
                       "maintenance": maintenance})
    return result


def _package_sync_required(device, binding):
    try:
        credential = _json(_root(), "secrets/wireguard/credentials/" + binding["source_peer"] + ".json")
        value = credential.get("elira_grant") if isinstance(credential, dict) else None
        if not isinstance(value, str) or not _SECRET.fullmatch(value):
            return True
        with support._connection() as conn:
            row = conn.execute("SELECT grant_hash FROM devices WHERE id=?", (device,)).fetchone()
            return not row or not secrets.compare_digest(row["grant_hash"], store.digest(value))
    except support.Rejected:
        return True


def _sources(root):
    manifest = _json(root, "secrets/maintenance/source-manifest.json")
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if (not isinstance(manifest, dict) or manifest.get("version") != 1 or manifest.get("protocol") != 1 or not isinstance(files, dict)
            or set(files) not in (REQUIRED_SOURCES, LEGACY_REQUIRED_SOURCES)):
        raise support.Rejected(503, "Фабрика ещё не поддерживает протокол обслуживания1.")
    for name, expected in files.items():
        if (not isinstance(name, str) or not name.startswith(("scripts/", "client-package/")) or not isinstance(expected, str)
                or not _SHA.fullmatch(expected) or _sha(_plain(root, name)) != expected):
            raise support.Rejected(503, "Исходники фабрики обслуживания не прошли сверку.")
    if b"HELPNET_MAINTENANCE_PROTOCOL = 1" not in _plain(root, _BUILDER).read_bytes():
        raise support.Rejected(503, "Старая фабрика не может выполнять команды обслуживания.")
    for folder in ("client-package", "client-package/maintenance/module"):
        expected_payloads = {name for name in files if str(Path(name).parent).replace("\\", "/") == folder and name.endswith(".ps1")}
        actual_payloads = {path.relative_to(root).as_posix() for path in _plain(root, folder).glob("*.ps1")}
        if actual_payloads != expected_payloads:
            raise support.Rejected(503, "Набор файлов полного установщика не соответствует закреплённому исходнику.")
    return _sha(_plain(root, "secrets/maintenance/source-manifest.json"))


def source_status():
    try:
        return {"maintenance_protocol": 1, "maintenance_source_ready": True,
                "maintenance_source_manifest_sha256": _sources(_root())}
    except support.Rejected:
        return {"maintenance_protocol": 1, "maintenance_source_ready": False, "maintenance_source_manifest_sha256": None}


def _run_builder(root, arguments):
    if os.name != "nt" or os.getenv("COMPUTERNAME", "").upper() != "HOME-PC01":
        raise support.Rejected(503, "Сборка пакетов доступна на рабочем месте оператора Helpnet.")
    try:
        result = subprocess.run([sys.executable, "-X", "utf8", str(_plain(root, _BUILDER)), *arguments],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30 if arguments == ["--maintenance-prepare"] else 180,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode or len(result.stdout) > 16384:
            raise ValueError("builder")
        return json.loads(result.stdout.decode("utf-8-sig"))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise support.Rejected(503, "Фабрика не подтвердила подготовку персонального пакета.") from exc


def _validate_package(root, entry, device, kind, operations, source_sha):
    fields = {"device", "kind", "path", "sha256", "operations", "source_manifest_sha256"}
    if (not isinstance(entry, dict) or set(entry) not in (fields, fields | {"request_id", "request_sha256"})
            or entry["device"] != device or entry["kind"] != kind or entry["operations"] != operations
            or entry["source_manifest_sha256"] != source_sha or not isinstance(entry["sha256"], str) or not _SHA.fullmatch(entry["sha256"])
            or not isinstance(entry["path"], str) or not entry["path"].startswith("secrets/maintenance/artifacts/") or not entry["path"].endswith(".zip")):
        raise support.Rejected(503, "Каталог персонального пакета не соответствует плану.")
    if "request_id" in entry and (not isinstance(entry["request_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", entry["request_id"])
                                  or not isinstance(entry["request_sha256"], str) or not _SHA.fullmatch(entry["request_sha256"])):
        raise support.Rejected(503, "Квитанция запроса пакета повреждена.")
    path = _plain(root, entry["path"])
    if not path.is_file() or not 1 <= path.stat().st_size <= _MAX_PACKAGE or _sha(path) != entry["sha256"]:
        raise support.Rejected(409, "Персональный пакет изменён или недоступен.")
    return path


def _build(device, kind, operations, request_id, binding, installation, **private):
    root = _root()
    source_sha = _sources(root)  # Never invoke an old script which ignores unknown arguments.
    ready = _run_builder(root, ["--maintenance-prepare"])
    if ready != {"protocol": 1, "ready": True}:
        raise support.Rejected(503, "Защищённый каталог запросов не подготовлен.")
    folder = _plain(root, "secrets/maintenance/requests")
    if not folder.is_dir():
        raise support.Rejected(503, "Защищённый каталог запросов не найден.")
    normalized = request_id.replace("-", "")
    created_at = int(time.time())
    request = {"version": 1, "request_id": request_id, "device": device, "kind": kind, "operations": operations,
               "created": created_at, "expires": created_at + 3600,
               "expected_installation": installation, "source_peer": binding["source_peer"], "source_revision": binding["source_revision"],
               "artifact_revision": normalized, **private}
    ledger_relative = "secrets/maintenance/ledger/" + normalized + ".json"
    if (root / ledger_relative).exists():
        old = _json(root, ledger_relative, 32768)
        stable = set(request) - {"new_registration_grant", "recovery_ticket", "created", "expires"}
        if (not isinstance(old, dict) or set(old) != set(request) or any(old.get(key) != request[key] for key in stable)
                or any(not isinstance(old.get(key), str) or not _SECRET.fullmatch(old[key]) for key in set(old) & {"new_registration_grant", "recovery_ticket"})):
            raise support.Rejected(409, "Прежняя подготовка этого запроса имеет другие предусловия.")
        request = old  # Reuse immutable prepared secrets after a server interruption; never mint a second grant for the same request.
    _request_expiry(request)
    encoded_request = (store.canonical(request) + "\n").encode("utf-8")
    path = _plain(root, "secrets/maintenance/requests/" + normalized + ".json", exists=False)
    created = False
    try:
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(encoded_request)
        except FileExistsError:
            existing = _plain(root, "secrets/maintenance/requests/" + normalized + ".json")
            if not (root / ledger_relative).exists() or existing.stat().st_size > 32768 or existing.read_bytes() != encoded_request:
                raise support.Rejected(409, "Этот запрос уже готовится с другими данными.")
        request_sha = _sha(path)
        catalog_path = root / "secrets/maintenance/catalog.json"
        if catalog_path.exists():
            catalog = _json(root, "secrets/maintenance/catalog.json")
            matches = [entry for entry in catalog.get("packages", []) if isinstance(entry, dict) and entry.get("request_id") == normalized] if isinstance(catalog, dict) else []
            if len(matches) > 1:
                raise support.Rejected(503, "Каталог содержит неоднозначную квитанцию запроса.")
            if matches:
                entry = matches[0]
                if entry.get("request_sha256") != request_sha:
                    raise support.Rejected(409, "Квитанция подготовленного пакета изменилась.")
                _validate_package(root, entry, device, kind, operations, source_sha)
                return entry
        result = _run_builder(root, ["--maintenance", "--device", device, "--kind", kind,
                                    "--operations", ",".join(operations), "--request", str(path)])
        _validate_package(root, result, device, kind, operations, source_sha)
        catalog = _json(root, "secrets/maintenance/catalog.json")
        entry = {**result, "request_id": normalized, "request_sha256": request_sha}
        if not isinstance(catalog, dict) or catalog.get("version") != 1 or not isinstance(catalog.get("packages"), list) or entry not in catalog["packages"]:
            raise support.Rejected(503, "Фабрика не закрепила пакет в неизменяемом каталоге.")
        ledger = _plain(root, ledger_relative)
        if _sha(ledger) != request_sha:
            raise support.Rejected(503, "Долговечная квитанция персонального пакета не подтверждена.")
        return entry
    finally:
        # Only the exact exclusive request created by this call may be removed.
        if created:
            path.unlink(missing_ok=True)


def _prepared_grant(entry):
    root = _root()
    relative = "secrets/maintenance/ledger/" + entry["request_id"] + ".json"
    if _sha(_plain(root, relative)) != entry["request_sha256"]:
        raise support.Rejected(409, "Подготовленный допуск пакета изменился.")
    value = _json(root, relative, 32768)
    grant = value.get("new_registration_grant") if isinstance(value, dict) else None
    return store.digest(grant) if isinstance(grant, str) and _SECRET.fullmatch(grant) else None


def _package_proof(entry, *, source_sha=None):
    root = _root()
    path = _validate_package(root, entry, entry["device"], entry["kind"], entry["operations"], source_sha or _sources(root))
    try:
        with zipfile.ZipFile(path) as archive:
            members = [item for item in archive.infolist() if item.filename == "manifest.json"]
            if len(members) != 1 or members[0].file_size > 32768:
                raise ValueError("manifest")
            raw = archive.read(members[0])
        manifest = json.loads(raw.decode("utf-8-sig"))
        ledger = _json(root, "secrets/maintenance/ledger/" + entry["request_id"] + ".json", 32768)
        if (not isinstance(manifest, dict) or manifest.get("device") != entry["device"]
                or manifest.get("operations") != entry["operations"] or manifest.get("request_id") != entry["request_id"]
                or manifest.get("request_sha256") != entry["request_sha256"]
                or manifest.get("source_manifest_sha256") != entry["source_manifest_sha256"] or manifest.get("protocol") != 1
                or manifest.get("kind") != entry["kind"] or manifest.get("installation") != ledger["expected_installation"]
                or manifest.get("network_metric") != ledger.get("network_metric")
                or any(manifest.get(key) != ledger[key] for key in ("created", "expires"))):
            raise ValueError("binding")
        ticket = ledger.get("recovery_ticket")
        return {"manifest_sha256": hashlib.sha256(raw).hexdigest(), "recovery_ticket_hash": store.digest(ticket) if ticket else None}
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, RuntimeError) as exc:
        raise support.Rejected(503, "Манифест персонального пакета не прошёл сверку.") from exc


def _request_expiry(request):
    if (type(request.get("created")) is not int or type(request.get("expires")) is not int
            or not 0 < request["created"] <= time.time() + 60 or not 0 < request["expires"] - request["created"] <= 3600):
        raise support.Rejected(503, "Срок персонального пакета не подтверждён.")
    if request["expires"] <= time.time():
        raise support.Rejected(410, "Срок персонального пакета истёк. Подготовьте новый запрос.")
    return request["expires"]


def _delivery_expiry(entry):
    root = _root()
    relative = "secrets/maintenance/ledger/" + entry["request_id"] + ".json"
    if _sha(_plain(root, relative)) != entry["request_sha256"]:
        raise support.Rejected(409, "Квитанция персонального пакета изменилась.")
    return _request_expiry(_json(root, relative, 32768))


def _operations(values):
    if (not isinstance(values, list) or not values or len(values) > 9 or any(not isinstance(value, str) or value not in OPERATIONS for value in values)
            or len(set(values)) != len(values)):
        raise support.Rejected(422, "Выберите фиксированные компоненты Helpnet.")
    return [value for value in OPERATIONS if value in values]


def _public_plan(job):
    value = json.loads(job["plan_json"])
    return {"id": job["id"], "device": job["device"], "state": job["state"], "plan_sha": job["plan_sha"],
            "operations": value["operations"], "expires": job["expires"], "inventory_revision": value["inventory_revision"],
            "package_sha256": value["package"]["sha256"], "actions": [{"operation": operation,
                "action": "refresh" if operation == "registration.refresh" else "update" if operation == "module.update" else "set" if operation == "network.metric.set" else "restore" if operation == "network.metric.restore" else "repair"} for operation in value["operations"]],
            **({"network_metric": value["network_metric"], "network_metric_snapshot": value["network_metric_snapshot"]} if "network_metric" in value else {})}


def plan(device, request_id, values, metric=None):
    operations = _operations(values)
    metric = network_metric.intention(operations, metric)
    binding = _binding(device)
    old = store.existing(device, request_id, operations, metric)
    if old:
        return _public_plan(old)
    store.ensure_available(device)
    current = store.context(device)
    if not current["credential_ready"]:
        raise support.Rejected(409, "Сначала установите модуль обслуживания персональным пакетом.")
    revoked = current["revoked"] is not None
    if revoked and operations != ["registration.refresh"]:
        raise support.Rejected(410, "Для отозванной регистрации доступно только явное восстановление регистрации.")
    if not revoked:
        if not current["last_seen"] or current["last_seen"] <= time.time() - 300:
            raise support.Rejected(409, "Модуль не передал свежие сведения о компонентах.")
        installed = current["inventory"]
        if not set(operations).issubset(installed["capabilities"]):
            raise support.Rejected(409, "Установленный модуль не поддерживает выбранные операции.")
        for operation in operations:
            item = next((item for item in installed["components"] if item["component"] == operation.split(".")[0]), None)
            if not item or item["status"] == "unknown" or item["ownership"] in {"foreign", "unknown"} or not item.get("fingerprint"):
                raise support.Rejected(409, "Не подтверждено владение компонентом. Требуется пакет восстановления.")
            if operation == "ssh.repair" and item["status"] == "missing" and (item["ownership"] != "owned" or item.get("account_absent") is not True):
                raise support.Rejected(409, "Отсутствие собственной учётной записи SSH не подтверждено.")
    if operations != ["module.update"]:
        root = _root()
        _sources(root)
        source_files = _json(root, "secrets/maintenance/source-manifest.json")["files"]
        if "client-package/Get-HelpnetPlatform.ps1" in source_files:
            module = next((item for item in (current["inventory"] or {}).get("components", []) if item["component"] == "module"), None)
            if (not module or module["version"] != _PLATFORM_MODULE_VERSION or module["status"] != "ok"
                    or module["ownership"] != "owned" or not _SHA.fullmatch(str(module.get("fingerprint") or ""))):
                if revoked:
                    raise support.Rejected(409, "needs_offline_recovery: Скачайте персональный пакет восстановления и примените его с подтверждением администратора на ПК.")
                raise support.Rejected(409, "needs_module_update: Сначала отдельно обновите модуль обслуживания и дождитесь свежих сведений от ПК.")
    fresh = secrets.token_urlsafe(32) if revoked else None
    if metric:
        current["network_metric"] = metric
        current["network_metric_snapshot"] = network_metric.bind_snapshot(current["inventory"], metric, operations[0], _sources(_root()))
    package = _build(device, "recovery" if revoked else "repair", operations, request_id, binding, current["installation"],
                     preconditions={"inventory_revision": current["inventory_revision"], "components": (current["inventory"] or {}).get("components", [])},
                     **({"network_metric": metric} if metric else {}),
                     **({"new_registration_grant": fresh, "old_grant_sha256": current["grant_sha256"], "expected_revoked_at": current["revoked"]} if revoked else {}))
    current["package_expires"] = _delivery_expiry(package)
    current.update(_package_proof(package))
    return _public_plan(store.plan(device, request_id, operations, package, binding["binding_sha"], current,
                                  reenrollment_grant_hash=_prepared_grant(package) if revoked else None))


def apply(device, request_id, plan_sha):
    binding = _binding(device)
    with support._connection() as conn:
        row = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if not row:
            raise support.Rejected(409, "План обслуживания не найден.")
        value = json.loads(row["plan_json"])
    _validate_package(_root(), value["package"], device, value["package"]["kind"], value["operations"], _sources(_root()))
    return store.apply(device, request_id, plan_sha, binding["binding_sha"])


def cancel(device, *, expected_job_id=None):
    return store.cancel(device, expected_job_id=expected_job_id)


def close(device, job_id):
    return store.close_unconfirmed(device, job_id)


def _recover_registration(device, binding):
    root = _root()
    credential = _json(root, "secrets/wireguard/credentials/" + binding["source_peer"] + ".json")
    if (not isinstance(credential, dict) or (credential.get("name"), credential.get("address"), credential.get("public_key")) !=
            (binding["label"], binding["address"], binding["public_key"]) or not isinstance(credential.get("elira_grant"), str)
            or not _SECRET.fullmatch(credential["elira_grant"])):
        raise support.Rejected(409, "Сохранённый допуск не подтверждён. Нужна ручная проверка восстановления.")
    support.issue(device, binding["label"], binding["address"], store.digest(credential["elira_grant"]))
    # Only this explicit recovery POST can renew a still-unregistered issued deadline.
    with support._connection(write=True) as conn:
        row = support._authenticate(conn, device, credential["elira_grant"], binding["address"])
        if row["revoked"] is not None or row["registered"] is not None or row["installation"] is not None:
            raise support.Rejected(409, "Состояние первичной регистрации изменилось.")
        if row["expires"] <= time.time():
            conn.execute("UPDATE devices SET expires=? WHERE id=?", (time.time() + 30 * 86400, device))


def download(device, request_id, kind, values=None):
    _sources(_root())
    binding = _binding(device)
    operations = _operations(values or ["registration.refresh", "module.update"])
    if any(operation in network_metric.METRIC_OPERATIONS for operation in operations):
        raise support.Rejected(422, "Сетевая метрика доступна только через действующий модуль SYSTEM.")
    if kind == "initial_patch" and operations != ["registration.refresh", "module.update"]:
        raise support.Rejected(422, "Первичный патч устанавливает только регистрацию и модуль обслуживания.")
    saved = support.enrollment_state(device)
    if saved.get("vpn_removal") is not None:
        raise support.Rejected(410, "Полностью отозванное подключение требует новой выдачи.")
    if saved["state"] == "missing" or saved["state"] == "issued" and saved.get("expires", 0) <= time.time():
        _recover_registration(device, binding)
    old = store.downloaded(device, request_id, kind, operations)
    if old:
        _delivery_expiry(old)
        return _validate_package(_root(), old, device, kind, operations, _sources(_root()))
    store.ensure_available(device)
    current = store.context(device)
    private = {}
    if current["revoked"] is not None:
        if kind != "recovery" or operations != ["registration.refresh"]:
            raise support.Rejected(410, "Сначала восстановите только отозванную регистрацию.")
        fresh = secrets.token_urlsafe(32)
        private = {"new_registration_grant": fresh, "old_grant_sha256": current["grant_sha256"], "expected_revoked_at": current["revoked"]}
    else:
        fresh = None
    if kind == "initial_patch" and current["installation"] and current["ssh_host_key"]:
        private["expected_ssh_host_key"] = current["ssh_host_key"]
    if kind == "recovery":
        private["preconditions"] = {"inventory_revision": current["inventory_revision"], "components": (current["inventory"] or {}).get("components", [])}
        if "registration.refresh" in operations and current["installation"] and current["ssh_host_key"]:
            if fresh is None:
                if _package_sync_required(device, binding):
                    raise support.Rejected(409, "Сначала синхронизируйте текущий пакет у оператора: сохранённый допуск отличается от действующей регистрации.")
                private["expected_active_grant_sha256"] = current["grant_sha256"]
            private.update(expected_ssh_host_key=current["ssh_host_key"], restore_registration_config=True)
    previous_metadata = store.partial_initial_recovery(device) if kind == "initial_patch" else None
    if current["installation"] is not None and (current["credential_ready"] or current["revoked"] is not None) and previous_metadata is None:
        ticket, _ = store.recovery_ticket(device)
        private["recovery_ticket"] = ticket
    if previous_metadata is not None:
        private["metadata_recovery"] = previous_metadata
    entry = _build(device, kind, operations, request_id, binding, current["installation"], **private)
    current["package_expires"] = _delivery_expiry(entry)
    current.update(_package_proof(entry), binding=binding["binding_sha"])
    store.save_download(device, request_id, kind, operations, entry, current, _prepared_grant(entry) if fresh else None)
    return _validate_package(_root(), entry, device, kind, operations, _sources(_root()))


def bootstrap(body, address):
    _binding(body["device"], client=True)
    return _client_call(store.bootstrap, body["device"], body["installation"], body["grant"], body["credential"], address,
                        body.get("recovery_ticket"), body.get("request_id"))


def initial_failure(body, address):
    """Accept only negative incident data; do not build, execute, bootstrap or renew anything."""
    binding = _binding(body["device"], client=True)
    proof = {key: item for key, item in body.items() if key != "grant"}
    job = _client_call(store.initial_failure_context, body["device"], body["installation"], body["grant"], address, proof)
    if job["state"] == "failed":
        return store.public_job(job)  # An exact saved negative receipt remains idempotent after source publication.
    value = json.loads(job["plan_json"])
    source_sha = _sources(_root())
    entry = value["package"]
    _validate_package(_root(), entry, body["device"], "initial_patch", ["registration.refresh", "module.update"], source_sha)
    # These checks intentionally do not use delivery/request expiry: a late report
    # cannot download a package, execute an operation or extend its original TTL.
    if (_prepared_grant(entry) is not None or _package_proof(entry)["manifest_sha256"] != body["manifest_sha256"]
            or entry["request_sha256"] != body["request_sha256"]):
        raise support.Rejected(409, "Доказательство не соответствует исходному начальному пакету.")
    return _client_call(store.initial_failure, body["device"], body["installation"], body["grant"], address,
                        proof, binding["binding_sha"], source_sha, job["plan_sha"])


def resolve_initial_failure(device, body):
    """Record explicit operator attestation, never impersonate a client receipt.

    Report hashes pin the operator's retained owner evidence. This handler does
    not claim to have read client files, prove a historical prewrite boundary,
    or authorize installer execution. A fresh patch still requires every guard.
    """
    binding = _binding(device)
    proof = {**body, "device": device}
    job = store.initial_failure_resolution_context(device, proof)
    if job["state"] == "failed":
        return store.public_job(job)
    value = json.loads(job["plan_json"])
    source_sha = _sources(_root())
    entry = value["package"]
    _validate_package(_root(), entry, device, "initial_patch", ["registration.refresh", "module.update"], source_sha)
    if (_prepared_grant(entry) is not None or _package_proof(entry)["manifest_sha256"] != body["manifest_sha256"]
            or entry["request_sha256"] != body["request_sha256"]):
        raise support.Rejected(409, "Отчёт владельца не соответствует исходному начальному пакету.")
    return store.resolve_initial_failure(device, proof, binding["binding_sha"], source_sha, job["plan_sha"])


def resolve_partial_initial_failure(device, body):
    """Accept a retained Setup report as explicit operator attestation.

    The report cannot authorize native execution. A new immutable package and
    all client ownership checks remain required after this negative result.
    """
    binding = _binding(device)
    proof = {**body, "device": device}
    job = store.partial_initial_failure_context(device, proof)
    proof["plan_sha"] = job["plan_sha"]
    if job["state"] == "failed":
        return store.public_job(job)
    value = json.loads(job["plan_json"])
    entry = value["package"]
    path = _validate_package(_root(), entry, device, "initial_patch", ["registration.refresh", "module.update"],
                             entry["source_manifest_sha256"])
    if (_prepared_grant(entry) is not None or _package_proof(entry, source_sha=entry["source_manifest_sha256"])["manifest_sha256"] != body["manifest_sha256"]
            or entry["request_sha256"] != body["request_sha256"]):
        raise support.Rejected(409, "Отчёт не соответствует исходному начальному пакету.")
    try:
        with zipfile.ZipFile(path) as archive:
            info = archive.getinfo("metadata/metadata-update.json")
            if info.file_size > 16384:
                raise ValueError("metadata size")
            metadata = json.loads(archive.read(info))
        if (metadata["package_id"] != body["metadata_package_id"] or metadata["device"] != device
                or metadata["worker_sha256"] != body["worker_sha256"]
                or metadata["platform_sha256"] != body["platform_sha256"]):
            raise ValueError("metadata binding")
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        raise support.Rejected(409, "Отчёт обновления метаданных не соответствует исходному пакету.") from exc
    return store.resolve_initial_failure(device, proof, binding["binding_sha"], entry["source_manifest_sha256"], job["plan_sha"])


def resolve_partial_initial_preflight_failure(device, body):
    """Record a retry's real negative outcome while retaining the original partial state."""
    binding = _binding(device)
    proof = {**body, "device": device}
    admitted = store.partial_initial_preflight_failure_context(device, proof)
    job, original = admitted["job"], admitted["root"]
    proof["plan_sha"] = job["plan_sha"]
    if job["state"] == "failed":
        return store.public_job(job)
    entry = json.loads(job["plan_json"])["package"]
    path = _validate_package(_root(), entry, device, "initial_patch", ["registration.refresh", "module.update"],
                             entry["source_manifest_sha256"])
    if (_prepared_grant(entry) is not None
            or _package_proof(entry, source_sha=entry["source_manifest_sha256"])["manifest_sha256"] != body["manifest_sha256"]
            or entry["request_sha256"] != body["request_sha256"]):
        raise support.Rejected(409, "Отчёт повторной попытки не соответствует её неизменяемому пакету.")
    expected_recovery = {"package_id": original["metadata_package_id"], "receipt_sha256": original["reports"]["metadata_receipt_sha256"],
                         "worker_sha256": original["worker_sha256"], "platform_sha256": original["platform_sha256"]}
    try:
        with zipfile.ZipFile(path) as archive:
            values = {}
            for name in ("metadata/metadata-update.json", "context.json"):
                members = [item for item in archive.infolist() if item.filename == name]
                if len(members) != 1 or members[0].file_size > 16384:
                    raise ValueError("recovery member")
                values[name] = json.loads(archive.read(members[0]).decode("utf-8-sig"))
        metadata, context = values["metadata/metadata-update.json"], values["context.json"]
        if (metadata.get("device") != device or metadata.get("recovery") != expected_recovery
                or context.get("device") != device or context.get("purpose") != "initial_patch"
                or context.get("request_id") != body["request_id"] or context.get("expected_installation") != body["installation"]
                or context.get("previous_initial_request_id") != original["request_id"]
                or context.get("previous_initial_credential_sha256") != original["credential_sha256"]):
            raise ValueError("recovery lineage")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile) as exc:
        raise support.Rejected(409, "Пакет повторной попытки не закрепляет исходные метаданные и ключ обслуживания.") from exc
    return store.resolve_partial_initial_preflight_failure(device, proof, binding["binding_sha"], entry["source_manifest_sha256"], job["plan_sha"])


def poll(body, address):
    binding = _binding(body["device"], client=True)
    proof = tuple(body.get(key) for key in ("reconcile_request_id", "reconcile_manifest_sha256", "reconcile_request_sha256")) if body.get("reconcile_request_id") else None
    progress = {"operation": None, **body["progress"]} if body.get("progress") is not None else None
    result = _client_call(store.poll, body["device"], body["installation"], body["credential"], address,
                          body["claim"], body.get("inventory"), binding["binding_sha"], proof, progress)
    return {**result, "progress_protocol": 1, "computer_inventory_protocol": 1, "network_metric_protocol": 1}


def package(body, address):
    _binding(body["device"], client=True)
    job = _client_call(store.leased, body["device"], body["installation"], body["credential"], address, body["job_id"], body["lease"])
    if job["state"] != "running":
        raise support.Rejected(409, "Пакет отменённого задания не выдаётся.")
    value = json.loads(job["plan_json"])
    if value.get("mode") != "pull":
        raise support.Rejected(409, "Локальное восстановление принимает только квитанции без повторного исполнения.")
    _delivery_expiry(value["package"])
    return _validate_package(_root(), value["package"], body["device"], value["package"]["kind"], value["operations"], _sources(_root()))


def complete(body, address):
    _binding(body["device"], client=True)
    job = _client_call(store.complete, body["device"], body["installation"], body["credential"], address, body["job_id"], body["lease"], body["receipts"])
    return finalize(body["device"], job["request_id"]) if job["state"] == "finalizing" else job


def _client_call(action, *args):
    try:
        return action(*args)
    except support.Rejected as exc:
        if exc.status in {404, 410}:
            raise support.Rejected(403, "Доступ модуля обслуживания отклонён.") from exc
        raise


def _run_finalizer(root, request):
    if os.name != "nt" or os.getenv("COMPUTERNAME", "").upper() != "HOME-PC01":
        raise support.Rejected(503, "Завершение выдачи доступно только оператору Helpnet.")
    try:
        result = subprocess.run([sys.executable, "-X", "utf8", str(_plain(root, _FINALIZER))],
                                input=store.canonical(request).encode("utf-8"), capture_output=True,
                                timeout=420, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode or len(result.stdout) > 16384:
            raise ValueError("finalizer")
        return json.loads(result.stdout.decode("utf-8-sig"))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise support.Rejected(503, "Обновление текущего пакета Helpnet не подтверждено.") from exc


def finalize(device, request_id, plan_sha=None):
    job = store.finalization_context(device, request_id)
    if plan_sha is not None and not secrets.compare_digest(plan_sha, job["plan_sha"]):
        raise support.Rejected(409, "Контрольная сумма плана не совпала.")
    if job["state"] == "verified":
        return store.public_job(job)
    value = json.loads(job["plan_json"])
    try:
        root = _root()
        _validate_package(root, value["package"], device, "recovery", ["registration.refresh"], _sources(root))
        receipt = _run_finalizer(root, {"version": 1, "job_id": job["id"], "device_id": device, "plan_sha256": job["plan_sha"]})
        expected = {"version": 1, "status": "verified", "job_id": job["id"], "device_id": device, "plan_sha256": job["plan_sha"],
                    "new_grant_sha256": value["reenrollment_grant_hash"], "credential_updated": True, "directory_published": True, "identity_preserved": True}
        if (not isinstance(receipt, dict) or set(receipt) != set(expected) | {"package_sha256", "package_revision"}
                or any(type(receipt.get(key)) is not type(expected_value) or receipt.get(key) != expected_value for key, expected_value in expected.items())
                or not isinstance(receipt.get("package_sha256"), str) or not _SHA.fullmatch(receipt["package_sha256"])
                or type(receipt.get("package_revision")) is not int or not 1 <= receipt["package_revision"] <= 999):
            raise support.Rejected(503, "Квитанция текущего пакета Helpnet не подтверждена.")
        return store.finalized(device, request_id, receipt)
    except support.Rejected:
        return store.finalized(device, request_id)
