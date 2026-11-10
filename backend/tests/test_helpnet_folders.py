"""Folder metadata never becomes a registration identity or an access target."""
import hashlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI

from app.api.routes import helpnet
from app.infrastructure.it_ops import support
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN, call


@pytest.fixture(autouse=True)
def isolated_support(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)


@pytest.fixture
def operator():
    app = FastAPI()
    app.include_router(helpnet.router)
    return app


def enrolled():
    support.issue(DEVICE, "issuance-label", ADDRESS, hashlib.sha256(TOKEN.encode()).hexdigest())
    support.register(DEVICE, TOKEN, ADDRESS, HANDLE, "WIN-ORIGINAL", "ssh-ed25519 fixture")


def legacy_database(path):
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE devices (
                id TEXT PRIMARY KEY,label TEXT NOT NULL,address TEXT NOT NULL,
                grant_hash TEXT NOT NULL,expires REAL NOT NULL,installation TEXT,
                hostname TEXT,company TEXT NOT NULL DEFAULT '',registered REAL,revoked REAL
            );
            CREATE TABLE events (id INTEGER PRIMARY KEY,device TEXT NOT NULL REFERENCES devices(id),
                kind TEXT NOT NULL,body TEXT NOT NULL,created REAL NOT NULL);
            CREATE TABLE host_keys (device TEXT PRIMARY KEY REFERENCES devices(id),public_key TEXT NOT NULL);
            CREATE TABLE pending_enrollments (device TEXT PRIMARY KEY REFERENCES devices(id),
                grant_hash TEXT NOT NULL,expires REAL NOT NULL,revoked_at REAL NOT NULL);
            CREATE TABLE watches (device TEXT PRIMARY KEY REFERENCES devices(id),started REAL NOT NULL,
                until REAL NOT NULL,next REAL NOT NULL,last_ok REAL,lease TEXT,state TEXT NOT NULL,error TEXT);
        """)
        company = "Репро / Бухгалтерия / ПК"
        conn.executemany("INSERT INTO devices VALUES (?,?,?,?,?,?,?,?,?,?)", [
            (DEVICE, "issuance-label", ADDRESS, "1" * 64, 9999999999, HANDLE, "WIN-OLD", company, 11.5, None),
            ("client-" + "b" * 24, "retired", "10.203.77.132", "2" * 64, 9999999999, "2" * 32, "WIN-RETIRED", company, 12, 20),
        ])
        conn.execute("INSERT INTO events VALUES (7,?,'assistant','История до обновления',12)", (DEVICE,))
        conn.execute("INSERT INTO host_keys VALUES (?,'ssh-ed25519 old-pin')", (DEVICE,))
        conn.execute("INSERT INTO pending_enrollments VALUES (?,?,?,?)", ("client-" + "b" * 24, "3" * 64, 9999999999, 20))
        conn.execute("INSERT INTO watches VALUES (?,10,9999999999,30,9,'old-lease','active',NULL)", (DEVICE,))


def test_legacy_migration_is_atomic_idempotent_and_serializes_two_roles(tmp_path, monkeypatch):
    path = tmp_path / "helpnet_support.sqlite3"
    legacy_database(path)
    monkeypatch.setattr(support, "_MAX_FOLDERS", 0)  # Existing labels are grandfathered, even over a new-folder cap.
    before = {}
    with sqlite3.connect(path) as conn:
        for table in ("devices", "events", "host_keys", "pending_enrollments", "watches"):
            before[table] = conn.execute(f"SELECT * FROM {table}").fetchall()
    gate = threading.Barrier(6)

    def open_role(index):
        gate.wait(timeout=5)
        return support.devices() if index % 2 else support.folders()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(open_role, range(6)))
    folders = support.folders()
    assert len(folders) == 1
    assert folders[0]["name"] == "Репро / Бухгалтерия / ПК"
    assert folders[0]["parent_id"] is None  # Never split a legacy label on '/'.
    assert support.folders() == folders
    assert all(row["folder_id"] == folders[0]["id"] and row["display_name"] == "" for row in support.devices())
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, rows in before.items():
            selected = conn.execute(f"SELECT * FROM {table}").fetchall()
            if table in {"devices", "watches"}:
                count = 10 if table == "devices" else 8
                assert [row[:count] for row in selected] == rows
            else:
                assert selected == rows
    with pytest.raises(support.Rejected) as error:
        support.create_folder("Новая")
    assert error.value.status == 409


def test_failed_backfill_rolls_back_columns_tables_and_version(tmp_path, monkeypatch):
    path = tmp_path / "helpnet_support.sqlite3"
    legacy_database(path)
    original = support.uuid.uuid4

    def fail():
        raise RuntimeError("interrupted migration")

    monkeypatch.setattr(support.uuid, "uuid4", fail)
    with pytest.raises(RuntimeError, match="interrupted migration"):
        support.devices()
    with sqlite3.connect(path) as conn:
        assert "folder_id" not in {row[1] for row in conn.execute("PRAGMA table_info(devices)")}
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='support_folders'").fetchone()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    monkeypatch.setattr(support.uuid, "uuid4", original)
    assert len(support.folders()) == 1


def test_folder_routes_validate_partial_moves_cycles_depth_duplicates_and_nonempty_delete(operator):
    base = "/api/helpnet/folders"
    response = call(operator, "POST", base, json={"name": "  Компания  "})
    assert response.status_code == 201
    root = response.json()
    assert root["name"] == "Компания" and root["parent_id"] is None
    assert call(operator, "GET", base).json() == [root]
    assert call(operator, "POST", base, json={"name": "Компания"}).status_code == 409
    # Exact sibling names are the contract, not an ASCII-only approximation of Unicode casefold.
    assert call(operator, "POST", base, json={"name": "компания"}).status_code == 201
    child = call(operator, "POST", base, json={"name": "Отдел", "parent_id": root["id"]}).json()
    assert call(operator, "DELETE", f"{base}/{root['id']}").status_code == 409
    assert call(operator, "PATCH", f"{base}/{root['id']}", json={"parent_id": child["id"]}).status_code == 422
    assert call(operator, "PATCH", f"{base}/{root['id']}", json={"parent_id": root["id"]}).status_code == 422
    renamed = call(operator, "PATCH", f"{base}/{child['id']}", json={"name": "Бухгалтерия"})
    assert renamed.json() == {**child, "name": "Бухгалтерия"}
    assert call(operator, "PATCH", f"{base}/{child['id']}", json={"parent_id": None}).json()["parent_id"] is None
    missing = "folder-" + "f" * 32
    assert call(operator, "POST", base, json={"name": "x", "parent_id": missing}).status_code == 404
    assert call(operator, "PATCH", f"{base}/{child['id']}", json={"parent_id": missing}).status_code == 404
    for body in ({}, {"name": None}, {"name": " "}, {"name": "x\ny"}, {"name": "x\n"}, {"name": "x" * 121}, {"extra": True}):
        assert call(operator, "PATCH", f"{base}/{child['id']}", json=body).status_code == 422
    current = root["id"]
    for index in range(7):
        current = support.create_folder(str(index), current)["id"]
    assert call(operator, "POST", base, json={"name": "too deep", "parent_id": current}).status_code == 422
    assert call(operator, "PATCH", f"{base}/{child['id']}", json={"parent_id": current}).status_code == 422
    outside = support.create_folder("Другая компания")
    # The moved node would be shallow, but its existing eighth-level descendant would become ninth.
    assert call(operator, "PATCH", f"{base}/{root['id']}", json={"parent_id": outside["id"]}).status_code == 422
    assert next(item for item in support.folders() if item["id"] == root["id"])["parent_id"] is None
    assert call(operator, "PATCH", f"{base}/{child['id']}", json={"name": "Компания"}).status_code == 409
    assert call(operator, "DELETE", f"{base}/{child['id']}").json() == {"ok": True}


def test_metadata_keeps_identity_pin_history_and_registration_binding(operator):
    enrolled()
    support.observation(DEVICE, "Исходное доказательство")
    initial_history = support.history(DEVICE)
    target = support.target(DEVICE)
    with support._connection() as conn:
        identity = dict(conn.execute("SELECT * FROM devices WHERE id=?", (DEVICE,)).fetchone())
    root = support.create_folder("Репроцентр")
    department = support.create_folder("Бухгалтерия", root["id"])
    base = f"/api/helpnet/devices/{DEVICE}"
    saved = call(operator, "PUT", base + "/name", json={"display_name": "  Рабочее место Марины  "}).json()
    assert saved["ok"] is True and saved["catalog_sync"]["state"] == "unavailable"
    assert call(operator, "PUT", base + "/folder", json={"folder_id": department["id"]}).json() == {"ok": True}
    events = support.history(DEVICE)
    assert events[:len(initial_history)] == initial_history
    assert [event["kind"] for event in events[len(initial_history):]] == ["renamed", "moved"]
    for _ in range(3):
        support.devices()
        support.folders()
        support.rename(DEVICE, "Рабочее место Марины")
        support.move_folder(DEVICE, department["id"])
    assert support.history(DEVICE) == events
    assert support.target(DEVICE) == target
    support.update_folder(root["id"], name="Компания")
    parent = support.create_folder("Группа")
    support.update_folder(root["id"], parent_id=parent["id"])
    row = support.devices()[0]
    assert row["company"] == "Группа / Компания / Бухгалтерия"
    assert row["folder_id"] == department["id"] and row["display_name"] == "Рабочее место Марины"
    with support._connection() as conn:
        current = dict(conn.execute("SELECT * FROM devices WHERE id=?", (DEVICE,)).fetchone())
    for key in identity.keys() - {"company", "folder_id", "display_name"}:
        assert current[key] == identity[key]
    support.register(DEVICE, TOKEN, ADDRESS, HANDLE, "WIN-REFRESHED", "ssh-ed25519 fixture")
    row = support.devices()[0]
    assert row["hostname"] == "WIN-REFRESHED" and row["label"] == "issuance-label"
    assert row["folder_id"] == department["id"] and row["display_name"] == "Рабочее место Марины"
    assert call(operator, "PUT", base + "/name", json={"display_name": ""}).status_code == 200
    assert support.devices()[0]["display_name"] == ""
    assert call(operator, "PUT", base + "/folder", json={"folder_id": None}).status_code == 200
    assert support.devices()[0]["company"] == "" and support.devices()[0]["folder_id"] is None
    assert call(operator, "PUT", base + "/company", json={"company": "Корень / буквальное имя"}).status_code == 200
    literal = next(folder for folder in support.folders() if folder["name"] == "Корень / буквальное имя")
    assert literal["parent_id"] is None and support.devices()[0]["folder_id"] == literal["id"]
    support.revoke(DEVICE)
    assert call(operator, "PUT", base + "/name", json={"display_name": "Отказ"}).status_code == 410
    assert call(operator, "PUT", base + "/folder", json={"folder_id": None}).status_code == 410
    assert call(operator, "DELETE", f"/api/helpnet/folders/{literal['id']}").status_code == 409
    assert call(operator, "PUT", base + "/company", json={"company": "Другая"}).status_code == 410


@pytest.mark.parametrize("suffix,body", [
    ("/name", {}), ("/name", {"display_name": None}), ("/name", {"display_name": "x" * 121}),
    ("/name", {"display_name": "x\n"}),
    ("/name", {"display_name": "x\ny"}), ("/name", {"display_name": "x", "hostname": "OTHER"}),
    ("/folder", {}), ("/folder", {"folder_id": "not-an-id"}),
    ("/folder", {"folder_id": None, "company": "extra"}),
])
def test_device_metadata_rejects_unexpected_fields_and_invalid_values(operator, suffix, body):
    enrolled()
    assert call(operator, "PUT", f"/api/helpnet/devices/{DEVICE}{suffix}", json=body).status_code == 422
    assert support.devices()[0]["display_name"] == "" and support.devices()[0]["folder_id"] is None


def test_folder_limit_and_unknown_schema_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "_MAX_FOLDERS", 1)
    support.create_folder("one")
    with pytest.raises(support.Rejected) as error:
        support.create_folder("two")
    assert error.value.status == 409
    path = tmp_path / "helpnet_support.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=5")
    with pytest.raises(support.Rejected) as error:
        support.folders()
    assert error.value.status == 503
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM support_folders").fetchone()[0] == 1
