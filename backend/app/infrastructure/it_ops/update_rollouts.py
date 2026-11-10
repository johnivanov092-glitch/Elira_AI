"""Operator-controlled rollout records in the existing Helpnet database.

Reads never migrate or expire jobs. Only explicit operator mutations create the
additive table; user_version stays compatible with the previous application.
"""
from __future__ import annotations

from contextlib import closing
import json
import math
import re
import sqlite3
import time
import uuid

from app.core import data_files
from app.infrastructure.db.connection import connect_sqlite
from app.infrastructure.it_ops import maintenance, support

SCHEMA = """CREATE TABLE IF NOT EXISTS helpnet_update_rollouts (
    id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, created REAL NOT NULL,
    updated REAL NOT NULL, specification TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'ready', error TEXT, receipt_observed_at REAL
)"""


_ID = re.compile(r"client-[a-f0-9]{24}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_ROLLOUT = re.compile(r"rollout-[a-f0-9]{32}\Z")
_REQUEST = re.compile(r"[a-f0-9]{32}\Z")
_FOLDER = re.compile(r"folder-[a-f0-9]{32}\Z")
_OPERATIONS = {"module.update", "branding.repair"}
_STATES = {"ready", "preparing", "planned", "applying", "running", "blocked", "stopped", "completed"}


def _valid_text(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _clock(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= time.time() + 60


def _object(encoded):
    if not isinstance(encoded, str) or len(encoded) > 65536:
        raise ValueError("record_size")
    value = json.loads(encoded)
    if not isinstance(value, dict):
        raise ValueError("record_type")
    return value


def _public(row):
    value = _object(row["specification"])
    targets = value.get("targets")
    operations = value.get("operations")
    if (not _valid_text(row["id"], _ROLLOUT) or not _valid_text(row["request_id"], _REQUEST)
            or not _valid_text(value.get("source_sha256"), _HASH)
            or not isinstance(operations, list) or not 1 <= len(operations) <= 2
            or any(not isinstance(op, str) or op not in _OPERATIONS for op in operations)
            or len(set(operations)) != len(operations)
            or not isinstance(targets, list) or not 1 <= len(targets) <= 204
            or type(row["position"]) is not int or not 0 <= row["position"] <= len(targets)
            or row["state"] not in _STATES or not _clock(row["created"]) or not _clock(row["updated"])
            or row["receipt_observed_at"] is not None and not _clock(row["receipt_observed_at"])):
        raise ValueError("record_fields")
    for target in targets:
        if (not isinstance(target, dict) or not _valid_text(target.get("device"), _ID)
                or target.get("stage") not in {"lab", "pilot", "company"}
                or not isinstance(target.get("operations"), list) or len(target["operations"]) != 1
                or target["operations"][0] not in operations
                or target["stage"] == "company" and not _valid_text(target.get("company_id"), _FOLDER)):
            raise ValueError("target_fields")
    if row["position"] == len(targets) and row["state"] != "completed":
        raise ValueError("record_position")
    return {"id": row["id"], "request_id": row["request_id"], "created": row["created"],
            "source_sha256": value["source_sha256"], "operations": value["operations"],
            "state": row["state"], "index": row["position"], "total": len(targets),
            "targets": targets, "current": targets[row["position"]] if row["position"] < len(targets) else None,
            "error": row["error"], "receipt_observed_at": row["receipt_observed_at"]}


def _read():
    path = data_files.DATA_DIR / "helpnet_support.sqlite3"
    if not path.is_file():
        return []
    with closing(connect_sqlite(path, read_only=True)) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='helpnet_update_rollouts'").fetchone():
            return []
        return [_public(row) for row in conn.execute("SELECT * FROM helpnet_update_rollouts ORDER BY created DESC LIMIT 100")]


def list_rollouts():
    try:
        return _read()
    except (sqlite3.DatabaseError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise support.Rejected(503, "Журнал этапов обновления недоступен.") from exc


def get(identifier):
    # The operator list is bounded; direct lookup must still work for old records.
    path = data_files.DATA_DIR / "helpnet_support.sqlite3"
    if not path.is_file():
        raise support.Rejected(404, "Выпуск обновления не найден.")
    try:
        with closing(connect_sqlite(path, read_only=True)) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='helpnet_update_rollouts'").fetchone():
                raise support.Rejected(404, "Выпуск обновления не найден.")
            row = conn.execute("SELECT * FROM helpnet_update_rollouts WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise support.Rejected(404, "Выпуск обновления не найден.")
            return _public(row)
    except (sqlite3.DatabaseError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise support.Rejected(503, "Журнал этапов обновления недоступен.") from exc


def create(request_id, specification):
    encoded = maintenance.canonical(specification)
    with support._connection(write=True) as conn:
        conn.execute(SCHEMA)
        previous = conn.execute("SELECT * FROM helpnet_update_rollouts WHERE request_id=?", (request_id,)).fetchone()
        if previous:
            if previous["specification"] != encoded:
                raise support.Rejected(409, "Этот идентификатор уже использован для другого выпуска.")
            return _public(previous)
        identifier, now = "rollout-" + uuid.uuid4().hex, time.time()
        conn.execute("INSERT INTO helpnet_update_rollouts(id,request_id,created,updated,specification) VALUES (?,?,?,?,?)",
                     (identifier, request_id, now, now, encoded))
        return _public(conn.execute("SELECT * FROM helpnet_update_rollouts WHERE id=?", (identifier,)).fetchone())


def change(identifier, position, state, *, next_position=None, error=None):
    with support._connection(write=True) as conn:
        row = conn.execute("SELECT * FROM helpnet_update_rollouts WHERE id=?", (identifier,)).fetchone()
        if not row or row["position"] != position:
            raise support.Rejected(409, "Этап обновления изменился. Обновите сведения.")
        if next_position is not None and next_position != position:
            conn.execute("UPDATE helpnet_update_rollouts SET receipt_observed_at=NULL WHERE id=?", (identifier,))
        conn.execute("UPDATE helpnet_update_rollouts SET state=?,position=?,error=?,updated=? WHERE id=?",
                     (state, position if next_position is None else next_position, error, time.time(), identifier))
        return _public(conn.execute("SELECT * FROM helpnet_update_rollouts WHERE id=?", (identifier,)).fetchone())


def observe_receipt(identifier, position):
    with support._connection(write=True) as conn:
        row = conn.execute("SELECT * FROM helpnet_update_rollouts WHERE id=?", (identifier,)).fetchone()
        if not row or row["position"] != position or row["state"] in {"stopped", "completed"}:
            raise support.Rejected(409, "Этап изменился; квитанция не зафиксирована.")
        conn.execute("UPDATE helpnet_update_rollouts SET receipt_observed_at=COALESCE(receipt_observed_at,?),updated=? WHERE id=?",
                     (time.time(), time.time(), identifier))
        return _public(conn.execute("SELECT * FROM helpnet_update_rollouts WHERE id=?", (identifier,)).fetchone())


def step_request(identifier, position):
    return maintenance.digest(f"{identifier}:{position}")[:32]


def step_job(identifier, position, device):
    path = data_files.DATA_DIR / "helpnet_support.sqlite3"
    if not path.is_file():
        return None
    try:
        with closing(connect_sqlite(path, read_only=True)) as conn:
            row = conn.execute("SELECT * FROM maintenance_jobs WHERE device=? AND request_id=?", (device, step_request(identifier, position))).fetchone()
            if row is None:
                return None
            plan = _object(row["plan_json"])
            package, operations = plan.get("package"), plan.get("operations")
            if (plan.get("device") != device or plan.get("request_id") != step_request(identifier, position)
                    or plan.get("mode") != "pull" or not isinstance(package, dict)
                    or not _valid_text(package.get("source_manifest_sha256"), _HASH) or not _valid_text(package.get("sha256"), _HASH)
                    or type(plan.get("inventory_revision")) is not int or plan["inventory_revision"] < 0
                    or not isinstance(operations, list) or len(operations) != 1
                    or not isinstance(operations[0], str) or operations[0] not in _OPERATIONS
                    or not _clock(row["created"]) or not _valid_text(row["plan_sha"], _HASH)
                    or not isinstance(row["receipts_json"], str) or len(row["receipts_json"]) > 65536):
                raise ValueError("step_fields")
            receipts = json.loads(row["receipts_json"])
            if not isinstance(receipts, list) or len(receipts) > 7 or any(
                    not isinstance(receipt, dict) or not isinstance(receipt.get("operation"), str)
                    or receipt["operation"] not in operations or not isinstance(receipt.get("status"), str)
                    or receipt["status"] not in {"verified", "failed", "skipped"} or not isinstance(receipt.get("code"), str)
                    or not isinstance(receipt.get("evidence"), dict) for receipt in receipts):
                raise ValueError("step_receipts")
            public = maintenance.public_job(row, maintenance._saved_progress(conn, row))
            public["inventory_revision"] = plan["inventory_revision"]
            public["source_sha256"] = package["source_manifest_sha256"]
            public["package_sha256"] = package["sha256"]
            return public
    except (sqlite3.DatabaseError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise support.Rejected(503, "Сохранённый результат этапа повреждён; выполнение заблокировано.") from exc
