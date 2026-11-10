"""Publish owned Helpnet/RustDesk directory metadata from the operator's existing worker."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
import uuid

from app.application.it_ops import helpnet_maintenance as factory
from app.infrastructure.it_ops import maintenance, support

_guard = threading.Lock()
_PUBLISHER = "scripts/publish-client-directory.ps1"
_METADATA = "secrets/elira-runtime/client-directory-metadata.json"
_RECEIPT = "secrets/elira-runtime/client-directory-receipt.json"
_STATE = "secrets/elira-runtime/client-directory-sync-state.json"
_ERRORS = {None, "publisher_busy", "publication_unconfirmed", "source_not_ready"}


def _projection():
    root = factory._root()
    bindings = factory.inventory()
    with support._connection() as conn:
        rows = {row["id"]: dict(row) for row in conn.execute("SELECT id,address,hostname,display_name FROM devices")}
    devices = []
    for identifier, binding in sorted(bindings.items()):
        if binding["blocked_reason"] == "tombstoned":
            continue
        row = rows.get(identifier)
        if row and row["address"] != binding["address"]:
            raise support.Rejected(409, "Личность описания не совпала с каталогом Helpnet.")
        devices.append({"id": identifier, "peer": binding["source_peer"], "label": binding["label"], "address": binding["address"],
                        "description": row["display_name"] if row else "", "hostname": (row["hostname"] or "") if row else ""})
    projection = {"version": 1, "devices": devices}
    value = maintenance.digest(maintenance.canonical(projection))
    body = {**projection, "projection_sha256": value}
    clients = factory._json(root, "clients.json")
    return root, body, len(clients)


def _publisher(root):
    try:
        source = factory._json(root, "secrets/maintenance/source-manifest.json")
        files = source.get("files") if isinstance(source, dict) else None
        if not isinstance(source, dict) or source.get("version") != 1 or source.get("protocol") != 1 or not isinstance(files, dict):
            return None
        for name in (_PUBLISHER, "scripts/Helpnet-Paths.ps1"):
            expected = files.get(name)
            if not isinstance(expected, str) or not factory._SHA.fullmatch(expected) or factory._sha(factory._plain(root, name)) != expected:
                return None
        if b"HELPNET_DIRECTORY_METADATA_PROTOCOL = 1" not in factory._plain(root, _PUBLISHER).read_bytes():
            return None
        return maintenance.digest(files[_PUBLISHER] + ":" + files["scripts/Helpnet-Paths.ps1"])
    except (support.Rejected, OSError, ValueError):
        return None


def _optional(root, relative):
    return factory._json(root, relative, 32768) if (root / relative).exists() else None


def _epoch(body, source):
    return maintenance.digest(body["projection_sha256"] + ":" + (source or "unavailable"))


def _state(root, epoch):
    saved = _optional(root, _STATE)
    if saved is None:
        return {"version": 1, "epoch": epoch, "attempts": 0, "next_retry": 0, "error": None}
    if (not isinstance(saved, dict) or set(saved) != {"version", "epoch", "attempts", "next_retry", "error"} or saved["version"] != 1
            or type(saved["attempts"]) is not int or not 0 <= saved["attempts"] <= 3 or type(saved["next_retry"]) not in {int, float}
            or not isinstance(saved["epoch"], str) or not factory._SHA.fullmatch(saved["epoch"])
            or saved["error"] is not None and (not isinstance(saved["error"], str) or saved["error"] not in _ERRORS)):
        raise support.Rejected(503, "Состояние публикации каталога не подтверждено.")
    if saved["epoch"] != epoch:
        return {"version": 1, "epoch": epoch, "attempts": 0, "next_retry": 0, "error": None}
    return saved


def _save(root, relative, value):
    path = factory._plain(root, relative, exists=False)
    if not path.parent.is_dir():
        raise support.Rejected(503, "Защищённый каталог оператора недоступен.")
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".new")
    try:
        with temporary.open("xb") as stream:
            stream.write((maintenance.canonical(value) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _current(root, body, count):
    receipt = _optional(root, _RECEIPT)
    if (not isinstance(receipt, dict) or set(receipt) != {"version", "applied", "projection_sha256", "metadata_sha256", "clients_count", "completed_utc"}
            or receipt["version"] != 1 or receipt["applied"] is not True or receipt["projection_sha256"] != body["projection_sha256"]
            or type(receipt["clients_count"]) is not int or receipt["clients_count"] != count
            or not isinstance(receipt["metadata_sha256"], str) or not factory._SHA.fullmatch(receipt["metadata_sha256"])
            or not isinstance(receipt["completed_utc"], str) or not 1 <= len(receipt["completed_utc"]) <= 64):
        return None
    path = root / _METADATA
    expected_sha = hashlib.sha256((maintenance.canonical(body) + "\n").encode("utf-8")).hexdigest()
    if not path.exists() or factory._sha(factory._plain(root, _METADATA)) != receipt["metadata_sha256"] or receipt["metadata_sha256"] != expected_sha:
        return None
    return receipt


def status():
    try:
        root, body, count = _projection()
        source = _publisher(root)
        saved = _state(root, _epoch(body, source))
        receipt = _current(root, body, count)
        state = "synced" if receipt else "unavailable" if not source else "unconfirmed" if saved["attempts"] >= 3 else "waiting" if saved["error"] == "publisher_busy" else "pending"
        return {"state": state, "source_ready": bool(source), "projection_sha256": body["projection_sha256"], "attempts": saved["attempts"],
                "max_attempts": 3, "retry_available": bool(source and not receipt), "last_applied": receipt["completed_utc"] if receipt else None,
                "error": None if receipt else "source_not_ready" if not source else saved["error"]}
    except (support.Rejected, OSError, ValueError, sqlite3.Error):
        return {"state": "unavailable", "source_ready": False, "projection_sha256": None, "attempts": 0, "max_attempts": 3,
                "retry_available": False, "last_applied": None, "error": "catalog_unavailable"}


def retry():
    if not _guard.acquire(blocking=False):
        return status()
    try:
        root, body, _ = _projection()
        source = _publisher(root)
        if source:
            try:
                with _enrollment_lock(root):
                    _save(root, _STATE, {"version": 1, "epoch": _epoch(body, source), "attempts": 0, "next_retry": 0, "error": None})
            except OSError:
                return status()
        return status()
    finally:
        _guard.release()


@contextmanager
def _enrollment_lock(root):
    if os.name != "nt":
        raise support.Rejected(503, "Публикация каталога доступна на Windows оператора.")
    import msvcrt

    path = factory._plain(root, "secrets/wireguard/enrollment/lock")
    with path.open("r+b") as stream:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _run_publisher(root):
    if os.name != "nt" or os.getenv("COMPUTERNAME", "").upper() != "HOME-PC01":
        raise support.Rejected(503, "Публикация каталога доступна только оператору Helpnet.")
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    environment = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    environment["PSMODULEPATH"] = str(executable.parent / "Modules")
    try:
        result = subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(factory._plain(root, _PUBLISHER))],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=15, env=environment, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise support.Rejected(503, "Обновление каталога не подтверждено.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise support.Rejected(503, "Обновление каталога не подтверждено.") from exc


def process_pending(*, operator_role=False):
    if not operator_role or not _guard.acquire(blocking=False):
        return False
    try:
        root, body, count = _projection()
        source = _publisher(root)
        if not source or _current(root, body, count):
            return False  # Source-not-ready and idle polling never consume publication attempts.
        epoch = _epoch(body, source)
        saved = _state(root, epoch)
        if saved["attempts"] >= 3 or saved["next_retry"] > time.time():
            return False
        try:
            with _enrollment_lock(root):
                # A concurrent factory operation may change clients/peers before the lock was acquired.
                root, body, count = _projection()
                source = _publisher(root)
                if not source or _current(root, body, count):
                    return False
                epoch = _epoch(body, source)
                saved = _state(root, epoch)
                if saved["attempts"] >= 3 or saved["next_retry"] > time.time():
                    return False
                saved.update(attempts=saved["attempts"] + 1, next_retry=time.time() + 30, error="publication_unconfirmed")
                _save(root, _STATE, saved)  # Durable attempt before a bounded child process; restart cannot reset the budget.
                _save(root, _METADATA, body)
                expected_sha = hashlib.sha256((maintenance.canonical(body) + "\n").encode("utf-8")).hexdigest()
                try:
                    _run_publisher(root)
                    receipt = _current(root, body, count)
                    if not receipt or receipt["metadata_sha256"] != expected_sha:
                        raise support.Rejected(503, "Квитанция каталога не подтверждена.")
                    saved.update(error=None, next_retry=0)
                except (support.Rejected, OSError):
                    saved.update(error="publication_unconfirmed")
                _save(root, _STATE, saved)
                return True
        except OSError:
            # Busy canonical byte lock: wait without spending one of the three actual publisher attempts.
            return False
    except (support.Rejected, OSError, ValueError, sqlite3.Error):
        return False
    finally:
        _guard.release()
