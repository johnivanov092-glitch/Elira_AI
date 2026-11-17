"""Helpnet registration and chat history, isolated from the project and memory stores."""
from __future__ import annotations

import json

import hashlib
import ipaddress
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

from app.core.data_files import data_file
from app.infrastructure.db.connection import connect_sqlite
from app.infrastructure.it_ops.maintenance_schema import SCHEMA as MAINTENANCE_SCHEMA


_SCHEMA = """
CREATE TABLE IF NOT EXISTS support_folders (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    parent_id TEXT REFERENCES support_folders(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS support_folder_siblings ON support_folders(COALESCE(parent_id,''),name);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, address TEXT NOT NULL,
    grant_hash TEXT NOT NULL, expires REAL NOT NULL, installation TEXT,
    hostname TEXT, company TEXT NOT NULL DEFAULT '', registered REAL, revoked REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS live_address ON devices(address) WHERE revoked IS NULL;
CREATE TABLE IF NOT EXISTS pending_enrollments (
    device TEXT PRIMARY KEY REFERENCES devices(id), grant_hash TEXT NOT NULL,
    expires REAL NOT NULL, revoked_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS host_keys (device TEXT PRIMARY KEY REFERENCES devices(id), public_key TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id),
    kind TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS first_message ON events(device) WHERE kind='registered';
CREATE TABLE IF NOT EXISTS replies (
    device TEXT NOT NULL REFERENCES devices(id), request_id TEXT NOT NULL,
    question TEXT NOT NULL, answer TEXT NOT NULL, PRIMARY KEY(device,request_id)
);
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id),
    question TEXT NOT NULL, started REAL NOT NULL, finished REAL, answer TEXT
);
CREATE TABLE IF NOT EXISTS child_agent_runs (
    run_id TEXT PRIMARY KEY, root_run_id TEXT NOT NULL REFERENCES agent_runs(run_id),
    parent_run_id TEXT NOT NULL, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS support_child_runs_by_root ON child_agent_runs(root_run_id);
CREATE TABLE IF NOT EXISTS action_requests (
    device TEXT NOT NULL, request_id TEXT NOT NULL, question TEXT NOT NULL, lease TEXT NOT NULL,
    started REAL NOT NULL, PRIMARY KEY(device,request_id)
);
CREATE TABLE IF NOT EXISTS disconnections (
    device TEXT PRIMARY KEY REFERENCES devices(id), state TEXT NOT NULL, lease TEXT, changed REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS disconnect_queue (
    device TEXT PRIMARY KEY REFERENCES devices(id), attempts INTEGER NOT NULL DEFAULT 0,
    next_due REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS watches (
    device TEXT PRIMARY KEY REFERENCES devices(id), started REAL NOT NULL, until REAL NOT NULL,
    next REAL NOT NULL, last_ok REAL, lease TEXT, state TEXT NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS watch_seen (
    device TEXT NOT NULL, event_key TEXT NOT NULL, PRIMARY KEY(device,event_key)
);
CREATE TABLE IF NOT EXISTS read_cursors (
    device TEXT PRIMARY KEY REFERENCES devices(id), last_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS support_events_by_device ON events(device,id);
CREATE TABLE IF NOT EXISTS service_plans (
    device TEXT PRIMARY KEY REFERENCES devices(id), service TEXT NOT NULL, repair INTEGER NOT NULL,
    attempted INTEGER NOT NULL DEFAULT 0, permit TEXT, last_state TEXT
);
"""

_SCHEMA_VERSION = 4
# Runs that an operator-side script starts in a PC chat (tools/pc_run.py, pc_ask.py) stay visible to the
# operator but never become the model's history. Measured 17-18.11.2026: a window full of such commands
# made the model copy them instead of opening the skill for a complaint in words. Additive tables, created by
# the first such run; reads check that they exist, user_version stays (a previous build keeps working).
_SERVICE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS service_runs (run_id TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS service_run_events (event_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS service_run_events_by_run ON service_run_events(run_id)",
)
# The operator's clean slate in a PC chat: the model sees nothing above the last such mark.
HISTORY_RESET = "history_reset"
HISTORY_RESET_TEXT = "С этого места Элира начинает разговор заново: сообщения выше она не видит."
_MAX_FOLDER_DEPTH = 8
_MAX_FOLDERS = 2000
_UNSET = object()


class Rejected(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


def _initialize(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == _SCHEMA_VERSION:
        return
    if version > _SCHEMA_VERSION:
        raise Rejected(503, "База Helpnet новее этой версии приложения.")
    # Both private roles may open the old DB at once. DDL, backfill and marker share one lock/commit.
    with conn:
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + MAINTENANCE_SCHEMA)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == _SCHEMA_VERSION:
            return
        if version > _SCHEMA_VERSION:
            raise Rejected(503, "База Helpnet новее этой версии приложения.")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(devices)")}
        if "display_name" not in columns:
            conn.execute("ALTER TABLE devices ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
        if "folder_id" not in columns:
            conn.execute("ALTER TABLE devices ADD COLUMN folder_id TEXT REFERENCES support_folders(id)")
        for name, declaration in {
            "hostname_revision": "INTEGER NOT NULL DEFAULT 0",
            "hostname_ack_revision": "INTEGER NOT NULL DEFAULT 0",
            "previous_hostname": "TEXT",
            "hostname_changed_at": "REAL",
            "last_receipt_at": "REAL",
        }.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE devices ADD COLUMN {name} {declaration}")
        conn.execute("CREATE INDEX IF NOT EXISTS support_devices_by_folder ON devices(folder_id)")
        legacy = conn.execute("SELECT DISTINCT company FROM devices WHERE company<>'' AND folder_id IS NULL").fetchall() if version < 1 else []
        for row in legacy:
            # A legacy label is one literal root name, even if it contains '/' or old whitespace.
            name = row["company"]
            folder = conn.execute("SELECT id FROM support_folders WHERE parent_id IS NULL AND name=?", (name,)).fetchone()
            folder_id = folder["id"] if folder else "folder-" + uuid.uuid4().hex
            if not folder:
                conn.execute("INSERT INTO support_folders(id,name,parent_id) VALUES (?,?,NULL)", (folder_id, name))
            conn.execute("UPDATE devices SET folder_id=? WHERE folder_id IS NULL AND company=?", (folder_id, name))
        watch_columns = {row["name"] for row in conn.execute("PRAGMA table_info(watches)")}
        if "profile" not in watch_columns:
            conn.execute("ALTER TABLE watches ADD COLUMN profile TEXT NOT NULL DEFAULT 'legacy'")
        if "applications_json" not in watch_columns:
            conn.execute("ALTER TABLE watches ADD COLUMN applications_json TEXT NOT NULL DEFAULT '[]'")
        if version < 2:
            conn.execute("UPDATE watches SET profile='service' WHERE profile='legacy' AND device IN (SELECT device FROM service_plans)")
        conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")


@contextmanager
def _connection(*, write=False):
    with closing(connect_sqlite(str(data_file("helpnet_support.sqlite3")), journal_mode=None)) as conn:
        # journal_mode upgrades can return SQLITE_BUSY immediately when both roles first open a legacy DB.
        deadline = time.monotonic() + 5
        while True:
            try:
                if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        conn.execute("PRAGMA foreign_keys=ON")
        _initialize(conn)
        with conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn


def issue(device: str, label: str, address: str, grant_hash: str) -> None:
    with _connection(write=True) as conn:
        row = conn.execute("SELECT * FROM devices WHERE id=?", (device,)).fetchone()
        if row:
            if row["revoked"] is not None:
                raise Rejected(410, "Допуск ПК отозван.")
            if (row["address"], row["grant_hash"]) != (address, grant_hash):
                raise Rejected(409, "Для этого ПК уже выдан другой пакет.")
            return
        if conn.execute("SELECT 1 FROM devices WHERE address=? AND revoked IS NULL", (address,)).fetchone():
            raise Rejected(409, "VPN-адрес уже закреплён за другим устройством.")
        if _address_reserved(conn, address, device):
            raise Rejected(409, "Для этого VPN-адреса ожидается повторная регистрация.")
        conn.execute("INSERT INTO devices(id,label,address,grant_hash,expires) VALUES (?,?,?,?,?)",
                     (device, label, address, grant_hash, time.time() + 30 * 86400))


def _authenticate(conn, device, grant, address):
    digest = hashlib.sha256(grant.encode("ascii")).hexdigest()
    row = conn.execute("SELECT * FROM devices WHERE id=?", (device,)).fetchone()
    if not row or not secrets.compare_digest(digest, row["grant_hash"]) or address != row["address"]:
        raise Rejected(403, "Регистрация отклонена.")
    return row


def reserve_reenrollment(device, label, address, revoked_at, grant_hash):
    """Operator-only issuance. Keep the old access revoked until a new receipt proves readiness."""
    with _connection(write=True) as conn:
        _reserve_reenrollment(conn, device, label, address, revoked_at, grant_hash)


def _reserve_reenrollment(conn, device, label, address, revoked_at, grant_hash):
    if len(grant_hash) != 64 or any(c not in "0123456789abcdef" for c in grant_hash):
        raise ValueError("Invalid grant digest")
    row = _device(conn, device)
    if (row["label"], row["address"], row["revoked"]) != (label, address, revoked_at) or revoked_at is None:
        raise Rejected(409, "Состояние регистрации изменилось.")
    if row["grant_hash"] == grant_hash or not row["registered"] or not row["hostname"]:
        raise Rejected(409, "Для повторной регистрации требуется новый допуск.")
    if conn.execute("SELECT 1 FROM disconnections WHERE device=?", (device,)).fetchone():
        raise Rejected(409, "VPN-подключение отзывается или уже удалено.")
    if _address_reserved(conn, address, device) or conn.execute(
        "SELECT 1 FROM devices WHERE address=? AND revoked IS NULL", (address,)
    ).fetchone():
        raise Rejected(409, "VPN-адрес уже занят.")
    pending = conn.execute("SELECT * FROM pending_enrollments WHERE device=?", (device,)).fetchone()
    if pending and pending["expires"] > time.time():
        if (pending["grant_hash"], pending["revoked_at"]) != (grant_hash, revoked_at):
            raise Rejected(409, "Для этого ПК уже ожидается другая выдача.")
        return
    conn.execute("INSERT OR REPLACE INTO pending_enrollments VALUES (?,?,?,?)",
                 (device, grant_hash, time.time() + 7 * 86400, revoked_at))


def _address_reserved(conn, address, except_device):
    return conn.execute(
        "SELECT 1 FROM pending_enrollments p JOIN devices d ON d.id=p.device "
        "WHERE d.address=? AND d.id!=? AND p.expires>?", (address, except_device, time.time())
    ).fetchone() is not None


def _accept_reenrollment(conn, device, grant, address, installation, hostname, host_key):
    pending = conn.execute("SELECT * FROM pending_enrollments WHERE device=?", (device,)).fetchone()
    if not pending or not secrets.compare_digest(hashlib.sha256(grant.encode("ascii")).hexdigest(), pending["grant_hash"]):
        return False
    row = _device(conn, device)
    if address != row["address"]:
        raise Rejected(403, "Регистрация отклонена.")
    if row["revoked"] != pending["revoked_at"] or time.time() >= pending["expires"]:
        raise Rejected(410, "Срок повторной регистрации истёк.")
    maintenance = conn.execute("SELECT state,plan_json,expires,lease_until FROM maintenance_jobs WHERE device=? "
                               "AND state IN ('planned','queued','running','cancel_requested','unconfirmed','awaiting_receipt') "
                               "ORDER BY created DESC LIMIT 1", (device,)).fetchone()
    maintenance_origin = maintenance and json.loads(maintenance["plan_json"]).get("reenrollment_grant_hash") == pending["grant_hash"]
    if maintenance_origin:
        if (maintenance["state"] not in {"running", "awaiting_receipt"} or time.time() >= maintenance["expires"]
                or maintenance["state"] == "running" and time.time() >= maintenance["lease_until"]):
            raise Rejected(410, "Действующая попытка восстановления регистрации истекла.")
        pinned = conn.execute("SELECT public_key FROM host_keys WHERE device=?", (device,)).fetchone()
        if installation != row["installation"] or not pinned or host_key != pinned["public_key"]:
            raise Rejected(409, "Восстановление не разрешает менять установку или SSH-ключ ПК.")
    elif hostname.casefold() != row["hostname"].casefold():
        raise Rejected(403, "Регистрация отклонена.")
    if not host_key:
        raise Rejected(409, "При повторной регистрации необходим SSH-ключ ПК.")
    if conn.execute("SELECT 1 FROM devices WHERE address=? AND revoked IS NULL", (address,)).fetchone():
        raise Rejected(409, "VPN-адрес уже занят.")
    now = time.time()
    conn.execute("UPDATE devices SET revoked=NULL,registered=?,installation=?,grant_hash=?,expires=?,last_receipt_at=? WHERE id=?",
                 (now, installation, pending["grant_hash"], pending["expires"], now, device))
    conn.execute("INSERT OR REPLACE INTO host_keys VALUES (?,?)", (device, host_key))
    _record_hostname(conn, row, hostname, now)
    conn.execute("DELETE FROM pending_enrollments WHERE device=?", (device,))
    conn.execute("DELETE FROM service_plans WHERE device=?", (device,))
    conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                 (device, "reregistered", f"ПК {hostname} повторно зарегистрирован. SSH-ключ получен.", now))
    return True


def _record_hostname(conn, row, hostname, now):
    conn.execute("UPDATE devices SET hostname=?,last_receipt_at=? WHERE id=?", (hostname, now, row["id"]))
    if row["hostname"] and row["hostname"].casefold() != hostname.casefold():
        conn.execute("UPDATE devices SET previous_hostname=?,hostname_changed_at=?,hostname_revision=hostname_revision+1 WHERE id=?",
                     (row["hostname"], now, row["id"]))
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)", (
            row["id"], "hostname_changed", json.dumps({"old_hostname": row["hostname"], "hostname": hostname}, ensure_ascii=False), now))


def register(device: str, grant: str, address: str, installation: str, hostname: str, host_key: str | None = None) -> None:
    with _connection(write=True) as conn:
        if _accept_reenrollment(conn, device, grant, address, installation, hostname, host_key):
            return
        row = _authenticate(conn, device, grant, address)
        if row["revoked"] is not None:
            raise Rejected(410, "Допуск ПК отозван.")
        if host_key:
            pinned = conn.execute("SELECT public_key FROM host_keys WHERE device=?", (device,)).fetchone()
            if pinned and pinned[0] != host_key:
                raise Rejected(409, "SSH-ключ компьютера изменился. Нужна новая регистрация.")
            conn.execute("INSERT OR IGNORE INTO host_keys VALUES (?,?)", (device,host_key))
        if row["installation"] is not None:
            if row["installation"] != installation:
                raise Rejected(409, "Этот пакет использован другой установкой.")
            _record_hostname(conn, row, hostname, time.time())
            return
        now = time.time()
        if row["expires"] < now:
            raise Rejected(410, "Истёк срок первой регистрации.")
        conn.execute("UPDATE devices SET installation=?, hostname=?, registered=?,last_receipt_at=? WHERE id=?",
                     (installation, hostname, now, now, device))
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                     (device, "registered", f"ПК {hostname} зарегистрирован в Helpnet. SSH ещё не проверен.", now))


def devices() -> list[dict]:
    with _connection() as conn:
        rows = conn.execute("SELECT d.id,label,hostname,display_name,folder_id,company,registered,revoked,"
                            "hostname_revision,hostname_ack_revision,previous_hostname,hostname_changed_at,last_receipt_at,s.state AS vpn_removal,"
                            "(SELECT COUNT(*) FROM events e WHERE e.device=d.id AND e.kind='alert' AND "
                            "e.id>COALESCE((SELECT last_id FROM read_cursors r WHERE r.device=d.id),0)) AS unread "
                            "FROM devices d LEFT JOIN disconnections s ON s.device=d.id "
                            "WHERE registered IS NOT NULL ORDER BY hostname COLLATE NOCASE,d.id")
        return [{**dict(row), "rename_pending": row["hostname_revision"] > row["hostname_ack_revision"]} for row in rows]


def unread_alerts():
    if not data_file("helpnet_support.sqlite3").is_file():
        return 0
    with _connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM events e JOIN devices d ON d.id=e.device "
                            "LEFT JOIN read_cursors r ON r.device=e.device WHERE e.kind='alert' "
                            "AND d.revoked IS NULL AND e.id>COALESCE(r.last_id,0)").fetchone()[0]


def mark_read(device, last_id):
    with _connection(write=True) as conn:
        row = conn.execute("SELECT 1 FROM events WHERE device=? AND id=?", (device,last_id)).fetchone()
        if not row:
            raise Rejected(404, "Сообщение не найдено.")
        conn.execute("INSERT INTO read_cursors VALUES (?,?) ON CONFLICT(device) DO UPDATE SET "
                     "last_id=MAX(read_cursors.last_id,excluded.last_id)", (device,last_id))


def _device(conn, device, *, active=False):
    row = conn.execute("SELECT * FROM devices WHERE id=?", (device,)).fetchone()
    if not row:
        raise Rejected(404, "ПК не найден.")
    if active and row["revoked"] is not None:
        raise Rejected(410, "Доступ к ПК отозван.")
    return row


def history(device: str) -> list[dict]:
    with _connection() as conn:
        _device(conn, device)
        return [dict(row) for row in conn.execute(
            "SELECT id,kind,body,created FROM events WHERE device=? ORDER BY id", (device,))]


def move(device: str, company: str) -> None:
    """Compatibility: company is a literal root label, never a serialized folder path."""
    company = _metadata_name(company, allow_empty=True)
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        folder_id = None
        if company:
            row = conn.execute("SELECT id FROM support_folders WHERE parent_id IS NULL AND name=?", (company,)).fetchone()
            folder_id = row["id"] if row else _create_folder(conn, company, None)["id"]
        _move_folder(conn, device, folder_id, audit=False)


def _metadata_name(value: str, *, allow_empty=False) -> str:
    if not isinstance(value, str):
        raise Rejected(422, "Название должно быть строкой.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise Rejected(422, "Название не должно содержать управляющие знаки.")
    value = value.strip()
    if (not value and not allow_empty) or len(value) > 120:
        raise Rejected(422, "Название должно содержать от 1 до 120 символов без управляющих знаков.")
    return value


def _folder(conn, folder_id):
    row = conn.execute("SELECT id,name,parent_id FROM support_folders WHERE id=?", (folder_id,)).fetchone()
    if not row:
        raise Rejected(404, "Папка не найдена.")
    return row


def _folder_tree(conn):
    return {row["id"]: dict(row) for row in conn.execute("SELECT id,name,parent_id FROM support_folders")}


def _folder_chain(tree, folder_id):
    chain = []
    seen = set()
    while folder_id is not None:
        if folder_id in seen or len(chain) >= _MAX_FOLDER_DEPTH:
            raise Rejected(422, "Нельзя создавать цикл или больше восьми уровней папок.")
        row = tree.get(folder_id)
        if row is None:
            raise Rejected(404, "Родительская папка не найдена.")
        seen.add(folder_id)
        chain.append(row)
        folder_id = row["parent_id"]
    return chain


def _folder_company(tree, folder_id):
    return " / ".join(row["name"] for row in reversed(_folder_chain(tree, folder_id)))


def _sibling_available(conn, name, parent_id, except_id=""):
    if conn.execute("SELECT 1 FROM support_folders WHERE name=? AND parent_id IS ? AND id<>?",
                    (name, parent_id, except_id)).fetchone():
        raise Rejected(409, "Папка с таким названием уже есть на этом уровне.")


def folders() -> list[dict]:
    with _connection() as conn:
        return [dict(row) for row in conn.execute("SELECT id,name,parent_id FROM support_folders ORDER BY name,id")]


def _create_folder(conn, name, parent_id):
    name = _metadata_name(name)
    tree = _folder_tree(conn)
    if parent_id is not None:
        _folder(conn, parent_id)
    if len(tree) >= _MAX_FOLDERS:
        raise Rejected(409, "Достигнут предел количества папок Helpnet.")
    if len(_folder_chain(tree, parent_id)) >= _MAX_FOLDER_DEPTH:
        raise Rejected(422, "Нельзя создавать больше восьми уровней папок.")
    _sibling_available(conn, name, parent_id)
    row = {"id": "folder-" + uuid.uuid4().hex, "name": name, "parent_id": parent_id}
    conn.execute("INSERT INTO support_folders(id,name,parent_id) VALUES (?,?,?)", tuple(row.values()))
    return row


def create_folder(name, parent_id=None):
    with _connection(write=True) as conn:
        return _create_folder(conn, name, parent_id)


def update_folder(folder_id, *, name=_UNSET, parent_id=_UNSET):
    with _connection(write=True) as conn:
        current = dict(_folder(conn, folder_id))
        if name is _UNSET and parent_id is _UNSET:
            raise Rejected(422, "Не переданы изменения папки.")
        updated = {**current, "name": current["name"] if name is _UNSET else _metadata_name(name),
                   "parent_id": current["parent_id"] if parent_id is _UNSET else parent_id}
        if updated == current:
            return current
        if updated["parent_id"] is not None:
            _folder(conn, updated["parent_id"])
        _sibling_available(conn, updated["name"], updated["parent_id"], folder_id)
        tree = _folder_tree(conn)
        tree[folder_id] = updated
        for key in tree:
            _folder_chain(tree, key)
        conn.execute("UPDATE support_folders SET name=?,parent_id=? WHERE id=?",
                     (updated["name"], updated["parent_id"], folder_id))
        # Compatibility text is derived, not parsed; moving a parent refreshes every descendant PC.
        for key in tree:
            company = _folder_company(tree, key)
            conn.execute("UPDATE devices SET company=? WHERE folder_id=? AND company<>?", (company, key, company))
        return updated


def delete_folder(folder_id):
    with _connection(write=True) as conn:
        _folder(conn, folder_id)
        if (conn.execute("SELECT 1 FROM support_folders WHERE parent_id=?", (folder_id,)).fetchone()
                or conn.execute("SELECT 1 FROM devices WHERE folder_id=?", (folder_id,)).fetchone()):
            raise Rejected(409, "Можно удалить только пустую папку, без вложенных папок и ПК.")
        conn.execute("DELETE FROM support_folders WHERE id=?", (folder_id,))


def rename(device: str, display_name: str) -> None:
    display_name = _metadata_name(display_name, allow_empty=True)
    with _connection(write=True) as conn:
        row = _device(conn, device, active=True)
        if row["display_name"] == display_name:
            return
        conn.execute("UPDATE devices SET display_name=? WHERE id=?", (display_name, device))
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                     (device, "renamed", json.dumps({"display_name": display_name}, ensure_ascii=False), time.time()))


def acknowledge_hostname(device: str, revision: int) -> None:
    if type(revision) is not int or revision < 1:
        raise Rejected(422, "Требуется номер изменения имени ПК.")
    with _connection(write=True) as conn:
        row = _device(conn, device, active=True)
        if row["hostname_revision"] != revision:
            raise Rejected(409, "Имя ПК изменилось. Обновите данные перед подтверждением.")
        conn.execute("UPDATE devices SET hostname_ack_revision=? WHERE id=?", (revision, device))


def _move_folder(conn, device, folder_id, *, audit=True):
    row = _device(conn, device, active=True)
    if folder_id is not None:
        _folder(conn, folder_id)
    company = _folder_company(_folder_tree(conn), folder_id) if folder_id is not None else ""
    if row["folder_id"] == folder_id and row["company"] == company:
        return
    conn.execute("UPDATE devices SET folder_id=?,company=? WHERE id=?", (folder_id, company, device))
    if audit:
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                     (device, "moved", json.dumps({"folder_id": folder_id, "company": company}, ensure_ascii=False), time.time()))


def move_folder(device: str, folder_id: str | None) -> None:
    with _connection(write=True) as conn:
        _move_folder(conn, device, folder_id)


def target(device):
    with _connection() as conn:
        row = _device(conn, device, active=True)
        if row["registered"] is None:
            raise Rejected(409, "ПК ещё не зарегистрировался.")
        key = conn.execute("SELECT public_key FROM host_keys WHERE device=?", (device,)).fetchone()
        return {"address": row["address"], "hostname": row["hostname"], "host_key":key[0] if key else None}


def observation(device, body):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                     (device, "evidence", body, time.time()))


def revoke(device: str) -> None:
    with _connection(write=True) as conn:
        row = _device(conn, device)
        conn.execute("DELETE FROM pending_enrollments WHERE device=?", (device,))
        _revoke(conn, row)


def _revoke(conn, row):
    _cancel_maintenance(conn, row["id"])
    if row["revoked"] is not None:
        return
    now = time.time()
    conn.execute("UPDATE devices SET revoked=? WHERE id=?", (now, row["id"]))
    conn.execute("UPDATE watches SET state='stopped',lease=NULL WHERE device=?", (row["id"],))
    if row["registered"] is not None:
        conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                     (row["id"], "revoked", "Регистрация ПК в Элире отозвана.", now))


def _cancel_maintenance(conn, device):
    conn.execute("UPDATE maintenance_jobs SET state=CASE WHEN state IN ('running','cancel_requested','awaiting_receipt') "
                 "THEN 'cancel_requested' ELSE 'cancelled' END WHERE device=? "
                 "AND state IN ('planned','queued','running','cancel_requested','awaiting_receipt')", (device,))
    conn.execute("DELETE FROM maintenance_recovery_tickets WHERE device=? AND used IS NULL", (device,))


def retire(device, grant, address, installation, *, full=False):
    with _connection(write=True) as conn:
        row = _authenticate(conn, device, grant, address)
        if row["installation"] not in (None, installation):
            raise Rejected(409, "Регистрация принадлежит другой установке.")
        _revoke(conn, row)
        if full:
            conn.execute("DELETE FROM pending_enrollments WHERE device=?", (device,))
            conn.execute("INSERT INTO disconnections VALUES (?,'queued',NULL,?) "
                         "ON CONFLICT(device) DO NOTHING", (device, time.time()))
            conn.execute("INSERT INTO disconnect_queue SELECT ?,0,? WHERE NOT EXISTS "
                         "(SELECT 1 FROM disconnections WHERE device=? AND state='confirmed') "
                         "ON CONFLICT(device) DO NOTHING", (device, time.time(), device))


def registration_source_allowed(address: str, *, retirement=False) -> bool:
    try:
        ip = ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError:
        return False
    if not ipaddress.IPv4Address('10.203.77.130') <= ip <= ipaddress.IPv4Address('10.203.77.223'):
        return False
    with _connection() as conn:
        if retirement:
            # An authenticated retire remains idempotent after expiry/revocation.
            return conn.execute("SELECT 1 FROM devices WHERE address=?", (str(ip),)).fetchone() is not None
        return conn.execute("SELECT 1 FROM devices d LEFT JOIN pending_enrollments p ON p.device=d.id "
                            "WHERE d.address=? AND ((d.revoked IS NULL AND "
                            "(d.registered IS NOT NULL OR d.expires>?)) OR p.expires>?)",
                            (str(ip), time.time(), time.time())).fetchone() is not None


def enrollment_state(device: str):
    with _connection() as conn:
        row = conn.execute("SELECT id,address,registered,revoked,expires FROM devices WHERE id=?", (device,)).fetchone()
        if not row:
            return {"id": device, "state": "missing"}
        removal = conn.execute("SELECT state FROM disconnections WHERE device=?", (device,)).fetchone()
        return {**dict(row), "state": "revoked" if row["revoked"] is not None else
                "registered" if row["registered"] is not None else "issued",
                "vpn_removal": removal[0] if removal else None}


def pending_disconnections():
    now = time.time()
    with _connection() as conn:
        return [row[0] for row in conn.execute(
            "SELECT q.device FROM disconnect_queue q JOIN disconnections d ON d.device=q.device "
            "WHERE q.attempts<3 AND q.next_due<=? AND "
            "(d.state IN ('queued','unconfirmed') OR d.state='running' AND d.changed<=?) "
            "ORDER BY q.next_due LIMIT 16", (now, now - 240))]


def claim_disconnection(device):
    with _connection(write=True) as conn:
        row = _device(conn, device)
        conn.execute("DELETE FROM pending_enrollments WHERE device=?", (device,))
        _revoke(conn, row)
        last = conn.execute("SELECT * FROM disconnections WHERE device=?", (device,)).fetchone()
        now = time.time()
        if last:
            if last["state"] == "confirmed":
                return None, row["label"]
            if last["state"] == "running" and last["changed"] > now - 240:
                raise Rejected(409, "Отключение уже выполняется.")
        lease = secrets.token_hex(16)
        conn.execute("INSERT INTO disconnections VALUES (?,'running',?,?) ON CONFLICT(device) "
                     "DO UPDATE SET state='running',lease=excluded.lease,changed=excluded.changed",
                     (device, lease, now))
        conn.execute("UPDATE disconnect_queue SET attempts=attempts+1,next_due=? WHERE device=?", (now + 60, device))
        return lease, row["label"]


def finish_disconnection(device, lease, confirmed):
    with _connection(write=True) as conn:
        state = "confirmed" if confirmed else "unconfirmed"
        result = conn.execute("UPDATE disconnections SET state=?,changed=?,lease=NULL "
                              "WHERE device=? AND lease=? AND state='running'",
                              (state, time.time(), device, lease))
        if result.rowcount and confirmed:
            conn.execute("DELETE FROM disconnect_queue WHERE device=?", (device,))
            conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                         (device, "disconnected", "VPN-доступ Helpnet отозван. Локальное удаление не подтверждено.", time.time()))
        elif result.rowcount:
            conn.execute("UPDATE disconnect_queue SET next_due=? WHERE device=?", (time.time() + 60, device))
            job = conn.execute("SELECT attempts FROM disconnect_queue WHERE device=?", (device,)).fetchone()
            if job and job[0] == 3:
                conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)", (
                    device, "alert", "Отзыв VPN не подтверждён после трёх попыток. Нужна проверка оператора.", time.time()))


def _watch_note(conn, device, text, *, alert=False):
    conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                 (device,"alert" if alert else "watch",text,time.time()))


APPLICATION_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,75}\.[eE][xX][eE]$"


def watch_options(profile=None, applications=None, service=None, repair=False):
    profile = profile if profile is not None else "service" if service else "legacy"
    if not isinstance(profile, str) or profile not in {"legacy", "apps", "system", "service"} or type(repair) is not bool:
        raise Rejected(422, "Некорректный профиль наблюдения.")
    if applications is not None and profile != "apps":
        raise Rejected(422, "Список программ относится только к профилю программ.")
    if profile == "service":
        if not isinstance(service, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", service):
            raise Rejected(422, "Требуется точное системное имя службы.")
    elif service is not None or repair:
        raise Rejected(422, "Запуск и имя службы относятся только к профилю службы.")
    if applications is None:
        applications = []
    if (not isinstance(applications, list) or len(applications) > 8
            or any(not isinstance(name, str) or not re.fullmatch(APPLICATION_NAME_PATTERN, name.strip()) for name in applications)):
        raise Rejected(422, "Укажите до восьми имён программ *.exe без путей и шаблонов.")
    return {"profile": profile, "applications": sorted({name.strip().lower() for name in applications}),
            "service": service, "repair": repair}


def _watch_options(row, plan):
    profile = row["profile"]
    # A retained old runtime can create a service plan using the new column's legacy default.
    if profile == "legacy" and plan:
        profile = "service"
    try:
        applications = json.loads(row["applications_json"])
    except (ValueError, TypeError) as exc:
        raise Rejected(503, "Сохранённые параметры наблюдения повреждены.") from exc
    if profile != "apps" and applications != []:
        raise Rejected(503, "Сохранённые параметры наблюдения не соответствуют профилю.")
    # Re-enrollment removes the service permit, but retains the terminal watch.
    if profile == "service" and plan is None and row["state"] in {"stopped", "expired"}:
        return {"profile": "service", "applications": [], "service": None, "repair": False}
    return watch_options(profile, applications if profile == "apps" else None,
                         plan["service"] if plan else None, bool(plan and plan["repair"]))


def start_watch(device, minutes, service=None, repair=False, *, profile=None, applications=None):
    options = watch_options(profile, applications, service, repair)
    if type(minutes) is not int or not 1 <= minutes <= 240:
        raise Rejected(422, "Наблюдение допускается на срок от 1 до 240 минут.")
    with _connection(write=True) as conn:
        row = _device(conn, device, active=True)
        if row["registered"] is None:
            raise Rejected(409, "ПК ещё не зарегистрировался.")
        now = time.time()
        old = conn.execute("SELECT * FROM watches WHERE device=?", (device,)).fetchone()
        plan = conn.execute("SELECT service,repair FROM service_plans WHERE device=?", (device,)).fetchone()
        if old and old["state"] == "active" and old["until"] > now:
            if _watch_options(old, plan) != options:
                raise Rejected(409, "На этом ПК уже действует другое наблюдение. Сначала остановите его.")
            return {"state": old["state"], "until": old["until"], **options}
        conn.execute("INSERT OR REPLACE INTO watches(device,started,until,next,state,profile,applications_json) VALUES (?,?,?,?,'active',?,?)",
                     (device,now,now+60*minutes,now,options["profile"],json.dumps(options["applications"])))
        conn.execute("DELETE FROM watch_seen WHERE device=?", (device,))
        conn.execute("DELETE FROM service_plans WHERE device=?", (device,))
        if options["profile"] == "service":
            conn.execute("INSERT INTO service_plans(device,service,repair) VALUES (?,?,?)",(device,service,int(repair)))
            action = " При остановке разрешён один запуск." if repair else ""
            _watch_note(conn, device, f"Наблюдение за службой {service} на {minutes} мин." + action)
        elif options["profile"] == "legacy":
            _watch_note(conn, device, f"Начато наблюдение за событиями Проводника и Excel на {minutes} мин.")
        else:
            scope = "программ " + (", ".join(options["applications"]) or "(все ошибки приложений)") if options["profile"] == "apps" else "стабильности Windows"
            _watch_note(conn, device, f"Начато наблюдение {scope} на {minutes} мин. Только чтение.")
        return {"state":"active","until":now+60*minutes, **options}


def stop_watch(device):
    with _connection(write=True) as conn:
        _device(conn, device)
        result = conn.execute("UPDATE watches SET state='stopped',lease=NULL WHERE device=? AND state='active'", (device,))
        if result.rowcount:
            _watch_note(conn, device, "Наблюдение остановлено оператором.")


def claim_watch():
    with _connection(write=True) as conn:
        now = time.time()
        expired = conn.execute("SELECT device,last_ok,error FROM watches WHERE state='active' AND until<=?", (now,)).fetchall()
        for row in expired:
            conn.execute("UPDATE watches SET state='expired',lease=NULL WHERE device=?", (row["device"],))
            suffix = " Последняя проверка не подтверждена." if row["error"] or not row["last_ok"] else ""
            _watch_note(conn, row["device"], "Время наблюдения истекло." + suffix)
        row = conn.execute("SELECT * FROM watches WHERE state='active' AND next<=? ORDER BY next LIMIT 1", (now,)).fetchone()
        if not row:
            return None
        lease = secrets.token_hex(16)
        conn.execute("UPDATE watches SET next=?,lease=? WHERE device=?", (now+60,lease,row["device"]))
        plan = conn.execute("SELECT service,repair FROM service_plans WHERE device=?", (row["device"],)).fetchone()
        return {**dict(row), "lease":lease, "sample_started":now, **_watch_options(row, plan)}


def observe_service(job, state):
    with _connection(write=True) as conn:
        device = job["device"]
        row = conn.execute("SELECT p.* FROM service_plans p JOIN watches w ON w.device=p.device WHERE "
                           "w.device=? AND w.lease=? AND w.state='active' AND w.until>?",
                           (device,job["lease"],time.time())).fetchone()
        if not row or row["service"] != job["service"]:
            return None
        if row["last_state"] != state:
            conn.execute("UPDATE service_plans SET last_state=? WHERE device=?", (state,device))
            _watch_note(conn,device,f"Служба {row['service']}: {state}.",alert=state != "Running")
        if state == "Stopped" and row["repair"] and not row["attempted"]:
            permit = secrets.token_hex(24)
            conn.execute("UPDATE service_plans SET attempted=1,permit=? WHERE device=?", (permit,device))
            _watch_note(conn,device,f"Зарезервирована единственная попытка запуска {row['service']}.")
            return permit
        return None


def consume_service_permit(device, service, permit):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        result = conn.execute("UPDATE service_plans SET permit=NULL WHERE device=? AND service=? "
                              "AND repair=1 AND attempted=1 AND permit=? AND EXISTS "
                              "(SELECT 1 FROM watches WHERE device=? AND state='active' AND until>?)",
                              (device,service,permit,device,time.time()))
        if not result.rowcount:
            raise Rejected(409, "Действующего разрешения на запуск службы нет.")


def finish_watch(job, rows, *, error=None, limited=False):
    with _connection(write=True) as conn:
        device = job["device"]
        row = conn.execute("SELECT * FROM watches WHERE device=? AND lease=? AND state='active' AND until>?",
                           (device,job["lease"],time.time())).fetchone()
        if not row:
            return
        if error and error != row["error"]:
            _watch_note(conn, device, "Пробел наблюдения: " + error, alert=True)
        if not error and row["error"]:
            _watch_note(conn, device, "Связь восстановлена.")
        for key, message in rows:
            if conn.execute("INSERT OR IGNORE INTO watch_seen VALUES (?,?)", (device,key)).rowcount:
                _watch_note(conn, device, message, alert=True)
        if limited:
            legacy = job.get("profile", "legacy") == "legacy"
            report = not row["error"] if legacy else not error and conn.execute(
                "INSERT OR IGNORE INTO watch_seen VALUES (?,?)", (device, "profile:limited")).rowcount
            if report:
                _watch_note(conn, device, "Достигнут предел выборки. Часть событий могла не попасть в чат." if legacy else
                            "Неполная выборка Windows: часть событий могла не попасть в чат.")
        conn.execute("UPDATE watches SET next=?,last_ok=?,lease=NULL,error=? WHERE device=?",
                     (time.time()+(60 if job.get("profile", "legacy") in {"apps", "system"} else 30),row["last_ok"] if error else job["sample_started"],error,device))


def watch_state(device):
    with _connection() as conn:
        _device(conn, device)
        row = conn.execute("SELECT * FROM watches WHERE device=?", (device,)).fetchone()
        plan = conn.execute("SELECT service,repair FROM service_plans WHERE device=?", (device,)).fetchone()
        return ({key: row[key] for key in ("state", "until", "last_ok", "error")} | _watch_options(row, plan)) if row else {
            "state":"idle", "until":None, "last_ok":None, "error":None, "profile":"legacy", "applications":[], "service":None, "repair":False}


def has_active_watches():
    with _connection() as conn:
        return conn.execute("SELECT 1 FROM watches WHERE state='active' LIMIT 1").fetchone() is not None


def _cached(conn, device, request_id, question):
    saved = conn.execute("SELECT question,answer FROM replies WHERE device=? AND request_id=?",
                         (device, request_id)).fetchone()
    if saved and saved["question"] != question:
        raise Rejected(409, "Идентификатор сообщения уже использован.")
    return saved["answer"] if saved else None


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _is_service_run(conn, run_id: str) -> bool:
    return _has_table(conn, "service_runs") and conn.execute(
        "SELECT 1 FROM service_runs WHERE run_id=?", (run_id,)).fetchone() is not None


def _last_reset(conn, device: str):
    """The PC chat's last clean-slate mark (id, created), or None."""
    row = conn.execute("SELECT id,created FROM events WHERE device=? AND kind=? ORDER BY id DESC LIMIT 1",
                       (device, HISTORY_RESET)).fetchone()
    return (row["id"], row["created"]) if row else None


def prepare_reply(device: str, request_id: str, question: str, *, include_observations: bool = True):
    with _connection() as conn:
        row = _device(conn, device, active=True)
        if row["registered"] is None:
            raise Rejected(409, "ПК ещё не зарегистрировался.")
        query, args = "SELECT id,kind,body FROM events WHERE device=?", [device]
        if not include_observations:
            # The model's window: chat turns after the last clean-slate mark, without operator-script runs.
            reset = _last_reset(conn, device)
            query += " AND kind IN ('user','assistant') AND id>?"
            args.append(reset[0] if reset else 0)
            if _has_table(conn, "service_run_events"):
                query += " AND NOT EXISTS (SELECT 1 FROM service_run_events s WHERE s.event_id=events.id)"
        rows = conn.execute(query + " ORDER BY id DESC LIMIT 24", args).fetchall()
        history_rows = []
        remaining = 20000
        for item in rows:
            if remaining <= 0:
                break
            history_rows.append({**dict(item), "body": item["body"][:remaining]})
            remaining -= len(history_rows[-1]["body"])
        return history_rows[::-1], _cached(conn, device, request_id, question)


def context_observations(device: str) -> dict:
    """Bounded real support observations; native model receipts belong to journals."""
    with _connection() as conn:
        _device(conn, device, active=True)
        reset = _last_reset(conn, device)
        rows = conn.execute("SELECT id,kind,body,created FROM events WHERE device=? AND id>? "
                            "AND kind NOT IN ('user','assistant') ORDER BY id DESC LIMIT 256",
                            (device, reset[0] if reset else 0)).fetchall()
    selected = []
    remaining = 20000
    partial = len(rows) == 256
    for item in rows:
        try:
            payload = json.loads(item["body"])
        except (ValueError, TypeError):
            payload = None
        if (isinstance(payload, dict) and isinstance(payload.get("tool"), str)
                and {"tool", "arguments", "ok", "result"}.issubset(payload)):
            continue
        if remaining <= 0 or len(selected) == 24:
            partial = True
            break
        body = item["body"][:remaining]
        partial = partial or len(body) < len(item["body"])
        selected.append({**dict(item), "body": body})
        remaining -= len(body)
    return {"events": selected[::-1], "partial": partial}


def bind_agent_run(run_id: str, device: str, question: str, *, service: bool = False):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        if conn.execute("SELECT 1 FROM agent_runs WHERE run_id=? UNION ALL "
                        "SELECT 1 FROM child_agent_runs WHERE run_id=?", (run_id, run_id)).fetchone():
            raise Rejected(409, "Этот прогон уже создан. Используйте продолжение.")
        running = conn.execute("SELECT 1 FROM agent_runs WHERE device=? AND finished IS NULL", (device,)).fetchone()
        if running:
            raise Rejected(409, "На этом ПК уже выполняется прогон.")
        conn.execute("INSERT INTO agent_runs VALUES (?,?,?,?,NULL,NULL)", (run_id, device, question, time.time()))
        event = conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                             (device, "user", question, time.time()))
        if service:
            # One statement per execute: executescript would commit and end this BEGIN IMMEDIATE.
            for statement in _SERVICE_SCHEMA:
                conn.execute(statement)
            conn.execute("INSERT INTO service_runs VALUES (?)", (run_id,))
            conn.execute("INSERT INTO service_run_events VALUES (?,?)", (event.lastrowid, run_id))
        return event.lastrowid


def agent_run_device(run_id: str):
    with _connection() as conn:
        row = conn.execute("SELECT device FROM agent_runs WHERE run_id=? UNION ALL "
                           "SELECT r.device FROM child_agent_runs c JOIN agent_runs r ON r.run_id=c.root_run_id "
                           "WHERE c.run_id=?", (run_id, run_id)).fetchone()
        return row[0] if row else None


def agent_run_root(run_id: str):
    with _connection() as conn:
        row = conn.execute("SELECT run_id FROM agent_runs WHERE run_id=? UNION ALL "
                           "SELECT root_run_id FROM child_agent_runs WHERE run_id=?", (run_id, run_id)).fetchone()
        return row[0] if row else None


def agent_run_ids(root_run_id: str):
    with _connection() as conn:
        if not conn.execute("SELECT 1 FROM agent_runs WHERE run_id=?", (root_run_id,)).fetchone():
            return []
        return [root_run_id, *[row[0] for row in conn.execute(
            "SELECT run_id FROM child_agent_runs WHERE root_run_id=? ORDER BY created,run_id", (root_run_id,))]]


def bind_child_agent_run(run_id: str, parent_run_id: str):
    if not run_id or run_id == parent_run_id:
        raise Rejected(422, "Некорректная привязка дочернего прогона.")
    with _connection(write=True) as conn:
        parent = conn.execute("SELECT run_id,device,finished FROM agent_runs WHERE run_id=? UNION ALL "
                              "SELECT r.run_id,r.device,r.finished FROM child_agent_runs c "
                              "JOIN agent_runs r ON r.run_id=c.root_run_id WHERE c.run_id=?",
                              (parent_run_id, parent_run_id)).fetchone()
        if not parent:
            raise Rejected(403, "Родительский прогон не принадлежит Helpnet.")
        _device(conn, parent["device"], active=True)
        if parent["finished"] is not None:
            raise Rejected(409, "Родительский прогон уже завершён.")
        if conn.execute("SELECT 1 FROM agent_runs WHERE run_id=?", (run_id,)).fetchone():
            raise Rejected(409, "Идентификатор дочернего прогона уже занят.")
        existing = conn.execute("SELECT root_run_id,parent_run_id FROM child_agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if existing:
            if (existing["root_run_id"], existing["parent_run_id"]) != (parent["run_id"], parent_run_id):
                raise Rejected(409, "Дочерний прогон уже принадлежит другому контексту.")
            return
        conn.execute("INSERT INTO child_agent_runs VALUES (?,?,?,?)", (run_id, parent["run_id"], parent_run_id, time.time()))


def latest_agent_run(device: str, *, chat_only: bool = False):
    """The PC's newest run; `chat_only` is the model's history anchor: no operator-script run, none before
    the last clean-slate mark (no run can be active when a mark is written)."""
    with _connection() as conn:
        _device(conn, device)
        query, args = "SELECT * FROM agent_runs WHERE device=?", [device]
        if chat_only:
            reset = _last_reset(conn, device)
            if reset:
                query += " AND started>?"
                args.append(reset[1])
            if _has_table(conn, "service_runs"):
                query += " AND NOT EXISTS (SELECT 1 FROM service_runs s WHERE s.run_id=agent_runs.run_id)"
        row = conn.execute(query + " ORDER BY started DESC,rowid DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None


def agent_history(device: str) -> list[dict]:
    """Bounded root-run metadata for this PC, never another chat's journal."""
    with _connection() as conn:
        _device(conn, device)
        rows = conn.execute("SELECT * FROM agent_runs WHERE device=? ORDER BY started DESC,rowid DESC LIMIT 50", (device,))
        return list(reversed([dict(row) for row in rows]))


def active_agent_runs(device: str):
    with _connection() as conn:
        return [row[0] for row in conn.execute("SELECT run_id FROM agent_runs WHERE device=? AND finished IS NULL", (device,))]


def resume_agent_run(run_id: str, device: str):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        row = conn.execute("SELECT * FROM agent_runs WHERE run_id=? AND device=?", (run_id, device)).fetchone()
        if not row:
            raise Rejected(403, "Прогон не принадлежит выбранному ПК.")
        if row["finished"] is None or conn.execute(
            "SELECT 1 FROM agent_runs WHERE device=? AND finished IS NULL", (device,)
        ).fetchone():
            raise Rejected(409, "На этом ПК уже выполняется прогон.")
        conn.execute("UPDATE agent_runs SET finished=NULL,answer=NULL WHERE run_id=?", (run_id,))


def recover_agent_runs():
    """Operator startup only: old process-owned executions cannot still be live."""
    with _connection(write=True) as conn:
        conn.execute("UPDATE agent_runs SET finished=? WHERE finished IS NULL", (time.time(),))


def agent_event(run_id: str, device: str, kind: str, body: str):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        row = conn.execute("SELECT device FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row or row[0] != device:
            raise Rejected(403, "Прогон не принадлежит выбранному ПК.")
        event = conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                             (device, kind, body[:50000], time.time()))
        if _is_service_run(conn, run_id):
            conn.execute("INSERT INTO service_run_events VALUES (?,?)", (event.lastrowid, run_id))
        if kind == "assistant":
            conn.execute("UPDATE agent_runs SET answer=? WHERE run_id=?", (body[:50000], run_id))
        return event.lastrowid


def fresh_start(device: str) -> int:
    """Operator's clean slate: the model's window, observations and history anchor start after this mark.

    The operator still sees the whole chat. Refused while a run of this PC is active or queued, so every
    earlier run started before the mark. A repeated press returns the mark already at the end of the chat.
    """
    with _connection(write=True) as conn:
        row = _device(conn, device, active=True)
        if row["registered"] is None:
            raise Rejected(409, "ПК ещё не зарегистрировался.")
        if conn.execute("SELECT 1 FROM agent_runs WHERE device=? AND finished IS NULL", (device,)).fetchone():
            raise Rejected(409, "На этом ПК выполняется прогон. Дождитесь его окончания или остановите его.")
        last = conn.execute("SELECT id,kind FROM events WHERE device=? ORDER BY id DESC LIMIT 1", (device,)).fetchone()
        if last and last["kind"] == HISTORY_RESET:
            return last["id"]
        event = conn.execute("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                             (device, HISTORY_RESET, HISTORY_RESET_TEXT, time.time()))
        return event.lastrowid


def finish_agent_run(run_id: str, device: str, *, ok=False):
    with _connection(write=True) as conn:
        conn.execute("UPDATE agent_runs SET finished=? WHERE run_id=? AND device=?",
                     (time.time(), run_id, device))
        row = conn.execute("SELECT * FROM agent_runs WHERE run_id=? AND device=?", (run_id, device)).fetchone()
        if ok and row and row["answer"]:
            conn.execute("INSERT OR IGNORE INTO replies VALUES (?,?,?,?)", (device, run_id, row["question"], row["answer"]))


def claim_chat_action(device, request_id, question):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        cached = _cached(conn, device, request_id, question)
        if cached is not None:
            return None, cached
        running = conn.execute("SELECT * FROM action_requests WHERE device=? AND request_id=?", (device, request_id)).fetchone()
        if running and (running["question"] != question or running["started"] > time.time()-120):
            raise Rejected(409, "Задание с таким идентификатором уже выполняется.")
        lease = secrets.token_hex(16)
        conn.execute("INSERT OR REPLACE INTO action_requests VALUES (?,?,?,?,?)",
                     (device, request_id, question, lease, time.time()))
        return lease, None


def finish_chat_action(device, request_id, question, lease, answer, *, evidence=False):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        deleted = conn.execute("DELETE FROM action_requests WHERE device=? AND request_id=? AND lease=?",
                               (device,request_id,lease))
        if not deleted.rowcount:
            raise Rejected(409, "Это задание уже было повторено.")
        now = time.time()
        conn.executemany("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                         [(device,"user",question,now), (device,"evidence" if evidence else "assistant",answer,now)])
        conn.execute("INSERT INTO replies VALUES (?,?,?,?)", (device,request_id,question,answer))
        return answer


def finish_reply(device, request_id, question, answer, previous):
    with _connection(write=True) as conn:
        _device(conn, device, active=True)
        cached = _cached(conn, device, request_id, question)
        if cached is not None:
            return cached
        last = conn.execute("SELECT MAX(id) FROM events WHERE device=?", (device,)).fetchone()[0]
        if last != previous[-1]["id"]:
            raise Rejected(409, "Появилось новое сообщение. Повторите запрос в обновлённом чате.")
        now = time.time()
        conn.executemany("INSERT INTO events(device,kind,body,created) VALUES (?,?,?,?)",
                         [(device, "user", question, now), (device, "assistant", answer, now)])
        conn.execute("INSERT INTO replies(device,request_id,question,answer) VALUES (?,?,?,?)",
                     (device, request_id, question, answer))
        return answer
