"""Terminal watch history remains readable after real re-enrollment; no remote calls."""
from contextlib import closing
import hashlib
import sqlite3

import pytest
from fastapi import FastAPI

from app.api.routes import helpnet
from app.application.it_ops import helpnet_diagnostics, helpnet_watch
from app.infrastructure.it_ops import support
from test_helpnet_support import call

DEVICE = "client-" + "a" * 24
ADDRESS = "10.203.77.131"
INSTALLATION = "1" * 32
HOSTNAME = "OLD-LAB"
LABEL = "Archive Lab"
TOKEN = "x" * 43


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    monkeypatch.setenv("ELIRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(helpnet_watch, "start_worker", lambda: None)
    monkeypatch.setattr(helpnet_diagnostics, "collect", lambda *_a, **_k: pytest.fail("unexpected remote probe"))
    support.issue(DEVICE, LABEL, ADDRESS, hashlib.sha256(TOKEN.encode()).hexdigest())
    support.register(DEVICE, TOKEN, ADDRESS, INSTALLATION, HOSTNAME, "host-key")
    app = FastAPI()
    app.include_router(helpnet.router)
    return app, tmp_path / "helpnet_support.sqlite3"


def snapshot(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute("PRAGMA user_version").fetchone()[0], tuple(connection.iterdump())


def orphan_after_reenrollment():
    support.start_watch(DEVICE, 30, "Spooler", True)
    support.revoke(DEVICE)
    # Revoke stops the watch; it does not remove the retained service plan.
    assert support.watch_state(DEVICE)["service"] == "Spooler"
    revoked = support.devices()[0]["revoked"]
    new_token = "n" * 43
    support.reserve_reenrollment(DEVICE, LABEL, ADDRESS, revoked, hashlib.sha256(new_token.encode()).hexdigest())
    support.register(DEVICE, new_token, ADDRESS, INSTALLATION, HOSTNAME, "host-key")


def test_revoked_archive_after_reenrollment_is_readable_without_changing_storage(registry):
    app, database = registry
    orphan_after_reenrollment()
    support.revoke(DEVICE)
    before = snapshot(database)
    history = support.history(DEVICE)
    for _ in range(2):
        response = call(app, "GET", f"/api/helpnet/devices/{DEVICE}/watch")
        assert response.status_code == 200, response.text
        assert response.json() == {
            "state": "stopped", "until": support.watch_state(DEVICE)["until"],
            "last_ok": None, "error": None, "profile": "service",
            "applications": [], "service": None, "repair": False,
        }
    assert snapshot(database) == before
    assert support.history(DEVICE) == history
    assert before[0] == 4
    with support._connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM service_plans").fetchone()[0] == 0
    assert helpnet_watch.tick() is False
    assert call(app, "POST", f"/api/helpnet/devices/{DEVICE}/watch", json={"minutes": 1, "service": "Spooler"}).status_code == 410


def test_expired_history_preserves_last_result_and_does_not_recreate_service_permission(registry, monkeypatch):
    app, database = registry
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    support.start_watch(DEVICE, 1, "Spooler", True)
    job = support.claim_watch()
    support.finish_watch(job, [], error="prior sample unavailable")
    clock[0] += 61
    assert support.claim_watch() is None
    support.revoke(DEVICE)
    new_token = "n" * 43
    support.reserve_reenrollment(DEVICE, LABEL, ADDRESS, support.devices()[0]["revoked"], hashlib.sha256(new_token.encode()).hexdigest())
    support.register(DEVICE, new_token, ADDRESS, INSTALLATION, HOSTNAME, "host-key")
    # Revoke intentionally marks watches stopped; retain an expired historical
    # row to cover the other accepted terminal state without changing its sample.
    with support._connection(write=True) as connection:
        connection.execute("UPDATE watches SET state='expired' WHERE device=?", (DEVICE,))
    before = snapshot(database)
    response = call(app, "GET", f"/api/helpnet/devices/{DEVICE}/watch")
    assert response.status_code == 200
    assert response.json() == {"state": "expired", "until": 1700000060., "last_ok": None,
                               "error": "prior sample unavailable", "profile": "service",
                               "applications": [], "service": None, "repair": False}
    assert snapshot(database) == before


def test_active_missing_service_plan_still_fails_before_probe_or_lease_commit(registry):
    app, database = registry
    orphan_after_reenrollment()
    with support._connection(write=True) as connection:
        connection.execute("UPDATE watches SET state='active' WHERE device=?", (DEVICE,))
    before = snapshot(database)
    assert call(app, "GET", f"/api/helpnet/devices/{DEVICE}/watch").status_code == 422
    with pytest.raises(support.Rejected):
        helpnet_watch.tick()
    assert snapshot(database) == before
    assert call(app, "POST", f"/api/helpnet/devices/{DEVICE}/watch", json={"minutes": 1, "profile": "service"}).status_code == 422
    assert snapshot(database) == before


@pytest.mark.parametrize("applications", ["{broken", "null", '["chrome.exe"]'])
def test_terminal_fallback_does_not_hide_corrupt_or_mismatched_applications(registry, applications):
    app, database = registry
    orphan_after_reenrollment()
    with support._connection(write=True) as connection:
        connection.execute("UPDATE watches SET applications_json=? WHERE device=?", (applications, DEVICE))
    before = snapshot(database)
    assert call(app, "GET", f"/api/helpnet/devices/{DEVICE}/watch").status_code == 503
    assert snapshot(database) == before


@pytest.mark.parametrize("terminal", ["stopped", "expired"])
def test_retained_valid_service_plan_is_unchanged(registry, terminal):
    app, database = registry
    support.start_watch(DEVICE, 30, "Spooler", True)
    with support._connection(write=True) as connection:
        connection.execute("UPDATE watches SET state=?,lease=NULL WHERE device=?", (terminal, DEVICE))
    before = snapshot(database)
    response = call(app, "GET", f"/api/helpnet/devices/{DEVICE}/watch")
    assert response.status_code == 200
    assert response.json()["service"] == "Spooler"
    assert response.json()["repair"] is True
    assert snapshot(database) == before


def test_explicit_new_watch_replaces_terminal_scope_without_reusing_old_permission(registry):
    app, _ = registry
    orphan_after_reenrollment()
    url = f"/api/helpnet/devices/{DEVICE}/watch"
    assert call(app, "POST", url, json={"minutes": 1, "profile": "service"}).status_code == 422
    response = call(app, "POST", url, json={"minutes": 1, "profile": "service", "service": "EventLog"})
    assert response.status_code == 200
    assert response.json()["service"] == "EventLog" and response.json()["repair"] is False
    assert support.watch_state(DEVICE)["profile"] == "service"
    assert support.watch_state(DEVICE)["service"] == "EventLog"


def test_unknown_state_is_not_treated_as_terminal_history(registry):
    app, database = registry
    orphan_after_reenrollment()
    with support._connection(write=True) as connection:
        connection.execute("UPDATE watches SET state='unknown' WHERE device=?", (DEVICE,))
    before = snapshot(database)
    assert call(app, "GET", f"/api/helpnet/devices/{DEVICE}/watch").status_code == 422
    assert snapshot(database) == before


def test_missing_plan_never_borrows_another_pcs_service(registry):
    app, database = registry
    orphan_after_reenrollment()
    other = "client-" + "b" * 24
    address = "10.203.77.132"
    support.issue(other, "Other", address, hashlib.sha256(TOKEN.encode()).hexdigest())
    support.register(other, TOKEN, address, INSTALLATION, "OTHER-PC", "other-key")
    support.start_watch(other, 30, "EventLog", True)
    before = snapshot(database)
    assert call(app, "GET", f"/api/helpnet/devices/{DEVICE}/watch").json()["service"] is None
    assert call(app, "GET", f"/api/helpnet/devices/{other}/watch").json()["service"] == "EventLog"
    assert snapshot(database) == before
