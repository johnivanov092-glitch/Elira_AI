"""Saved Helpnet fleet data and operator-only maintenance windows."""
from __future__ import annotations

from contextlib import closing
import math
from pathlib import Path
import re
import sqlite3
import time

from app.core import data_files
from app.infrastructure.db.connection import connect_sqlite


SCHEMA = """
CREATE TABLE IF NOT EXISTS fleet_windows (
    scope TEXT NOT NULL CHECK(scope IN ('device','company')),
    scope_id TEXT NOT NULL, until REAL NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY(scope,scope_id)
);
"""
_DEVICE = re.compile(r"client-[a-f0-9]{24}\Z")
_FOLDER = re.compile(r"folder-[a-f0-9]{32}\Z")


def database_path() -> Path:
    # data_file() creates the directory even on a GET.
    return data_files.DATA_DIR / "helpnet_support.sqlite3"


def snapshot():
    """One read-only SQLite snapshot; never migrate, expire jobs or contact clients."""
    from app.infrastructure.it_ops import support

    path = database_path()
    empty = {key: [] for key in ("devices", "folders", "credentials", "inventory", "jobs", "watches", "evidence", "unread", "windows")}
    if not path.exists():
        return empty
    try:
        with closing(connect_sqlite(path, read_only=True)) as conn:
            conn.execute("BEGIN")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != support._SCHEMA_VERSION:
                raise support.Rejected(503, "Сохранённые сведения Helpnet требуют совместимой версии базы.")
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"devices", "support_folders", "disconnections", "maintenance_credentials", "maintenance_inventory",
                        "maintenance_jobs", "watches", "events", "read_cursors"}
            if not required <= tables:
                raise support.Rejected(503, "Сохранённые сведения Helpnet неполны.")
            result = {
                "devices": [dict(row) for row in conn.execute(
                    "SELECT d.id,d.label,d.hostname,d.display_name,d.folder_id,d.registered,d.installation,d.last_receipt_at "
                    "FROM devices d WHERE d.revoked IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM disconnections x WHERE x.device=d.id) ORDER BY d.id")],
                "folders": [dict(row) for row in conn.execute("SELECT id,name,parent_id FROM support_folders ORDER BY name,id")],
                "credentials": [dict(row) for row in conn.execute("SELECT device,installation,disabled FROM maintenance_credentials")],
                "inventory": [dict(row) for row in conn.execute("SELECT device,revision,payload,last_seen FROM maintenance_inventory")],
                "jobs": [dict(row) for row in conn.execute(
                    "SELECT id,device,request_id,plan_json,plan_sha,state,created,expires,lease_until,attempt,receipts_json,error "
                    "FROM (SELECT j.*,ROW_NUMBER() OVER (PARTITION BY j.device ORDER BY j.created DESC,j.rowid DESC) AS position "
                    "FROM maintenance_jobs j JOIN devices d ON d.id=j.device WHERE d.revoked IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM disconnections x WHERE x.device=d.id)) WHERE position<=64 ORDER BY device,position")],
                "watches": [dict(row) for row in conn.execute("SELECT device,state,error,last_ok,until FROM watches")],
                "unread": [dict(row) for row in conn.execute(
                    "SELECT e.device,COUNT(*) AS count FROM events e LEFT JOIN read_cursors r ON r.device=e.device "
                    "WHERE e.kind='alert' AND e.id>COALESCE(r.last_id,0) GROUP BY e.device")],
                "evidence": [dict(row) for row in conn.execute(
                    "SELECT device,body,created FROM (SELECT device,body,created,ROW_NUMBER() OVER "
                    "(PARTITION BY device ORDER BY id DESC) AS position FROM events WHERE kind='evidence' "
                    "AND length(body)<=65536 AND instr(body,'\"free_bytes\"')>0) WHERE position<=32 ORDER BY position")],
                "windows": [dict(row) for row in conn.execute("SELECT scope,scope_id,until,reason FROM fleet_windows")] if "fleet_windows" in tables else [],
            }
            if "maintenance_job_progress" in tables:
                jobs = {row["id"]: row for row in result["jobs"]}
                identifiers = list(jobs)
                for offset in range(0, len(identifiers), 500):
                    batch = identifiers[offset:offset + 500]
                    query = "SELECT * FROM maintenance_job_progress WHERE job_id IN (" + ",".join("?" for _ in batch) + ")"
                    for progress in conn.execute(query, batch):
                        jobs[progress["job_id"]]["progress"] = dict(progress)
            if len(result["devices"]) > 2000 or len(result["folders"]) > 2000:
                raise support.Rejected(503, "Превышен поддерживаемый размер сохранённого парка Helpnet.")
            return result
    except sqlite3.Error as exc:
        raise support.Rejected(503, "Не удалось прочитать сохранённые сведения Helpnet.") from exc


def _scope(conn, scope, identifier):
    from app.infrastructure.it_ops import support

    if scope == "device":
        if not isinstance(identifier, str) or not _DEVICE.fullmatch(identifier):
            raise support.Rejected(422, "Требуется точный идентификатор ПК.")
        row = conn.execute("SELECT revoked FROM devices WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise support.Rejected(404, "ПК не найден.")
        if row["revoked"] is not None or conn.execute("SELECT 1 FROM disconnections WHERE device=?", (identifier,)).fetchone():
            raise support.Rejected(410, "Подключение ПК отозвано или удаляется.")
    elif scope == "company":
        if identifier is not None:
            if not isinstance(identifier, str) or not _FOLDER.fullmatch(identifier):
                raise support.Rejected(422, "Требуется точный идентификатор компании.")
            row = conn.execute("SELECT parent_id FROM support_folders WHERE id=?", (identifier,)).fetchone()
            if not row:
                raise support.Rejected(404, "Компания не найдена.")
            if row["parent_id"] is not None:
                raise support.Rejected(422, "Окно компании задаётся для корневой папки.")
    else:
        raise support.Rejected(422, "Неизвестная область окна обслуживания.")
    return identifier or ""


def _reason(value):
    from app.infrastructure.it_ops import support

    if (not isinstance(value, str) or len(value) > 160
            or any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)):
        raise support.Rejected(422, "Причина окна должна содержать до 160 символов без управляющих знаков.")
    return value.strip()


def set_window(scope, identifier, minutes, reason, *, now=None):
    from app.infrastructure.it_ops import support

    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise support.Rejected(422, "Окно обслуживания допускается на срок от 1 до 1440 минут.")
    reason = _reason(reason)
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
        raise ValueError("Invalid window clock")
    if not database_path().is_file():
        raise support.Rejected(404, "Сохранённый парк Helpnet не найден.")
    with support._connection(write=True) as conn:
        key = _scope(conn, scope, identifier)
        conn.execute(SCHEMA)
        conn.execute("INSERT INTO fleet_windows VALUES (?,?,?,?) ON CONFLICT(scope,scope_id) DO UPDATE SET "
                     "until=excluded.until,reason=excluded.reason", (scope, key, now + minutes * 60, reason))
    return {"scope": scope, "id": identifier, "until": now + minutes * 60, "reason": reason}


def clear_window(scope, identifier):
    from app.infrastructure.it_ops import support

    if not database_path().is_file():
        raise support.Rejected(404, "Сохранённый парк Helpnet не найден.")
    with support._connection(write=True) as conn:
        key = _scope(conn, scope, identifier)
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fleet_windows'").fetchone()
        if exists:
            conn.execute("DELETE FROM fleet_windows WHERE scope=? AND scope_id=?", (scope, key))
    return {"scope": scope, "id": identifier, "cleared": True}
