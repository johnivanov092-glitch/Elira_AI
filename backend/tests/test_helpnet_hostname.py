"""Authenticated Windows rename keeps the software identity; acknowledgement is revision-bound."""
import base64
import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI

from app.api import helpnet_registration, helpnet_runtime
from app.api.routes import helpnet
from app.infrastructure.it_ops import support
from test_helpnet_folders import legacy_database
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN, call

PIN = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"k" * 32).decode("ascii")
OTHER_PIN = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"z" * 32).decode("ascii")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)


def receipt(app, hostname="DESKTOP-ORIGINAL", *, address=ADDRESS, token=TOKEN, **changes):
    return call(app, "POST", "/register", address=address, headers={"Authorization": "Bearer " + token},
                json={"device": DEVICE, "installation": HANDLE, "hostname": hostname, "host_key": PIN, **changes})


def enrolled():
    support.issue(DEVICE, "original-issuance-label", ADDRESS, hashlib.sha256(TOKEN.encode()).hexdigest())
    registrar = helpnet_runtime.receipt_app()
    assert receipt(registrar).json() == {"registered": True, "device": DEVICE}
    operator = FastAPI()
    operator.include_router(helpnet.router)
    return operator, registrar


def test_authenticated_rename_after_initial_expiry_preserves_identity_description_folder_and_history(monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    operator, registrar = enrolled()
    first = call(operator, "GET", "/api/helpnet/devices").json()[0]
    assert first["hostname_revision"] == first["hostname_ack_revision"] == 0
    assert first["rename_pending"] is False and first["previous_hostname"] is None
    assert first["hostname_changed_at"] is None and first["last_receipt_at"] == clock[0]
    assert not ({"grant_hash", "installation", "host_key", "address"} & first.keys())
    folder = support.create_folder("Company")
    support.move_folder(DEVICE, folder["id"])
    support.rename(DEVICE, "Repro-Marina")
    initial = support.history(DEVICE)
    original_target = support.target(DEVICE)
    clock[0] += 31 * 86400  # The first-registration grant deadline does not revoke an active installation.
    assert receipt(registrar, "REPRO-PC001").is_success
    row = call(operator, "GET", "/api/helpnet/devices").json()[0]
    assert (row["id"], row["label"], row["display_name"], row["folder_id"]) == (
        DEVICE, "original-issuance-label", "Repro-Marina", folder["id"])
    assert row["hostname"] == "REPRO-PC001" and row["previous_hostname"] == "DESKTOP-ORIGINAL"
    assert row["hostname_revision"] == 1 and row["hostname_ack_revision"] == 0 and row["rename_pending"] is True
    assert row["last_receipt_at"] == row["hostname_changed_at"] == clock[0]
    assert row["registered"] == first["registered"]
    assert support.target(DEVICE) == {**original_target, "hostname": "REPRO-PC001"}
    history = support.history(DEVICE)
    assert history[:-1] == initial and history[-1]["kind"] == "hostname_changed"
    assert json.loads(history[-1]["body"]) == {"old_hostname": "DESKTOP-ORIGINAL", "hostname": "REPRO-PC001"}


def test_duplicate_and_case_only_receipts_only_refresh_last_receipt(monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    _, registrar = enrolled()
    clock[0] += 10
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(response.is_success for response in pool.map(lambda _: receipt(registrar, "REPRO-PC001"), range(6)))
    renamed = support.devices()[0]
    history = support.history(DEVICE)
    assert renamed["hostname_revision"] == 1
    clock[0] += 10
    assert receipt(registrar, "Repro-PC001").is_success
    current = support.devices()[0]
    assert current["hostname"] == "Repro-PC001" and current["last_receipt_at"] == clock[0]
    for field in ("hostname_revision", "hostname_ack_revision", "previous_hostname", "hostname_changed_at"):
        assert current[field] == renamed[field]
    assert support.history(DEVICE) == history


def test_acknowledgement_race_cannot_clear_a_newer_rename():
    operator, registrar = enrolled()
    assert receipt(registrar, "REPRO-PC001").is_success
    url = f"/api/helpnet/devices/{DEVICE}/hostname/ack"
    barrier = threading.Barrier(2)

    def acknowledge():
        barrier.wait(timeout=5)
        return call(operator, "PUT", url, json={"revision": 1})

    def rename_again():
        barrier.wait(timeout=5)
        return receipt(registrar, "REPRO-PC002")

    with ThreadPoolExecutor(max_workers=2) as pool:
        ack, rename = pool.submit(acknowledge), pool.submit(rename_again)
        assert ack.result().status_code in {200, 409} and rename.result().is_success
    row = support.devices()[0]
    assert row["hostname_revision"] == 2 and row["hostname_ack_revision"] in {0, 1} and row["rename_pending"] is True
    assert call(operator, "PUT", url, json={"revision": 1}).status_code == 409
    history = support.history(DEVICE)
    for _ in range(2):
        assert call(operator, "PUT", url, json={"revision": 2}).json() == {"ok": True}
    assert support.devices()[0]["rename_pending"] is False and support.devices()[0]["hostname_ack_revision"] == 2
    assert support.history(DEVICE) == history


@pytest.mark.parametrize("changes,status", [({"installation": "2" * 32}, 409), ({"host_key": OTHER_PIN}, 409),
                                           ({"address": "10.203.77.132"}, 403), ({"token": "y" * 43}, 403)])
def test_rejected_receipts_never_update_rename_or_receipt_metadata(changes, status):
    _, registrar = enrolled()
    before, history, target = support.devices(), support.history(DEVICE), support.target(DEVICE)
    assert receipt(registrar, "REPRO-PC001", **changes).status_code == status
    assert support.devices() == before and support.history(DEVICE) == history and support.target(DEVICE) == target


def test_ack_validation_and_revocation_remain_fail_closed():
    operator, registrar = enrolled()
    url = f"/api/helpnet/devices/{DEVICE}/hostname/ack"
    for body in ({}, {"revision": 0}, {"revision": -1}, {"revision": True}, {"revision": "1"},
                 {"revision": 1.0}, {"revision": 1, "hostname": "OTHER"}):
        assert call(operator, "PUT", url, json=body).status_code == 422
    assert call(operator, "PUT", url, json={"revision": 1}).status_code == 409
    assert call(operator, "PUT", url.replace(DEVICE, "client-" + "b" * 24), json={"revision": 1}).status_code == 404
    assert receipt(registrar, "REPRO-PC001").is_success
    support.revoke(DEVICE)
    before, history = support.devices(), support.history(DEVICE)
    assert receipt(registrar, "REPRO-PC002").status_code == 403  # Admission middleware blocks revoked source.
    assert receipt(helpnet_registration.app, "REPRO-PC002").status_code == 410  # Storage guard also rejects it.
    assert call(operator, "PUT", url, json={"revision": 1}).status_code == 410
    assert support.devices() == before and support.history(DEVICE) == history


def test_v2_migration_concurrently_adds_unknown_receipt_metadata_without_synthetic_rename(tmp_path):
    path = tmp_path / "helpnet_support.sqlite3"
    legacy_database(path)
    with sqlite3.connect(path) as conn:
        conn.executescript("""CREATE TABLE support_folders(id TEXT PRIMARY KEY,name TEXT NOT NULL,parent_id TEXT REFERENCES support_folders(id));
            ALTER TABLE devices ADD COLUMN display_name TEXT NOT NULL DEFAULT '';
            ALTER TABLE devices ADD COLUMN folder_id TEXT REFERENCES support_folders(id);
            ALTER TABLE watches ADD COLUMN profile TEXT NOT NULL DEFAULT 'legacy';
            ALTER TABLE watches ADD COLUMN applications_json TEXT NOT NULL DEFAULT '[]';
            PRAGMA user_version=2;""")
        conn.execute("UPDATE devices SET display_name='Repro-Marina' WHERE id=?", (DEVICE,))
        conn.execute("UPDATE watches SET profile='apps',applications_json='[\"chrome.exe\"]' WHERE device=?", (DEVICE,))
        before = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in
                  ("devices", "events", "host_keys", "pending_enrollments", "watches")}
    gate = threading.Barrier(4)

    def open_role(_):
        gate.wait(timeout=5)
        return support.devices()

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(open_role, range(4)))
    assert rows[1:] == rows[:-1]
    for row in rows[0]:
        assert row["hostname_revision"] == row["hostname_ack_revision"] == 0 and row["rename_pending"] is False
        assert row["previous_hostname"] is row["hostname_changed_at"] is row["last_receipt_at"] is None
    assert support.devices() == rows[0]
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, old_rows in before.items():
            actual = conn.execute(f"SELECT * FROM {table}").fetchall()
            assert ([row[:12] for row in actual] if table == "devices" else actual) == old_rows
