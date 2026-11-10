"""Factory admission and durable revocation: no gateway or OS mutation in these tests."""
import hashlib
import json
import ssl
import time

import pytest

from app.api import helpnet_registration
from app.application.it_ops import helpnet_disconnect, helpnet_enrollment
from app.infrastructure.it_ops import support
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN, call, issue, receive


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    monkeypatch.setenv("ELIRA_DATA_DIR", str(tmp_path))
    helpnet_disconnect._stop.clear()


def full_retire(**changes):
    return call(helpnet_registration.app, "POST", "/retire",
                headers={"Authorization": "Bearer " + TOKEN},
                json={"device": DEVICE, "hostname": "DESKTOP-MARINA", "installation": HANDLE,
                      "scope": "all", **changes})


def test_dynamic_source_uses_current_admission_and_keeps_retire_idempotent(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(support.time, "time", lambda: now[0])
    assert not support.registration_source_allowed(ADDRESS)
    issue()
    assert support.registration_source_allowed(ADDRESS)
    for invalid in ("10.203.77.129", "10.203.77.224", "10.203.77.132", "127.0.0.1", "::1", "bad"):
        assert not support.registration_source_allowed(invalid)
    now[0] += 31 * 86400
    assert not support.registration_source_allowed(ADDRESS)
    assert support.registration_source_allowed(ADDRESS, retirement=True)


def test_registered_source_survives_grant_expiry_but_revocation_closes_it(monkeypatch):
    issue()
    assert receive().is_success
    monkeypatch.setattr(support.time, "time", lambda: 4_000_000_000.)
    assert support.registration_source_allowed(ADDRESS)
    support.revoke(DEVICE)
    assert not support.registration_source_allowed(ADDRESS)
    assert support.registration_source_allowed(ADDRESS, retirement=True)


def test_retire_default_is_legacy_registration_only_and_all_is_queued():
    issue()
    assert receive().is_success
    assert receive("/retire").json() == {"revoked": True, "device": DEVICE}
    assert support.pending_disconnections() == []
    assert full_retire().json() == {"revoked": True, "device": DEVICE, "vpn_removal": "queued"}
    assert full_retire().is_success
    assert support.pending_disconnections() == [DEVICE]
    assert support.enrollment_state(DEVICE)["vpn_removal"] == "queued"


@pytest.mark.parametrize("changes,status", [({"installation": "2" * 32}, 409),
                                           ({"scope": "other"}, 422)])
def test_bad_retire_never_queues_or_revokes(changes, status):
    issue()
    receive()
    assert full_retire(**changes).status_code == status
    assert support.pending_disconnections() == []
    assert support.enrollment_state(DEVICE)["state"] == "registered"


def test_full_retire_cancels_unfinished_reenrollment():
    issue()
    receive()
    receive("/retire")
    support.reserve_reenrollment(DEVICE, "Marina", ADDRESS, support.devices()[0]["revoked"],
                                 hashlib.sha256(("n" * 43).encode()).hexdigest())
    assert support.registration_source_allowed(ADDRESS)
    assert full_retire().is_success
    assert not support.registration_source_allowed(ADDRESS)
    assert receive(token="n" * 43).status_code == 403


def test_durable_queue_has_three_attempts_backoff_and_manual_retry(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(support.time, "time", lambda: now[0])
    issue()
    receive()
    full_retire()
    for attempt in range(3):
        assert support.pending_disconnections() == [DEVICE]
        lease, _ = support.claim_disconnection(DEVICE)
        assert support.pending_disconnections() == []
        support.finish_disconnection(DEVICE, lease, False)
        support.finish_disconnection(DEVICE, lease, False)
        assert support.pending_disconnections() == []
        now[0] += 61
    assert support.pending_disconnections() == []
    assert len([e for e in support.history(DEVICE) if e["kind"] == "alert"]) == 1
    lease, _ = support.claim_disconnection(DEVICE)  # Explicit operator retry remains possible.
    support.finish_disconnection(DEVICE, lease, True)
    support.finish_disconnection(DEVICE, lease, True)
    assert support.enrollment_state(DEVICE)["vpn_removal"] == "confirmed"
    assert len([e for e in support.history(DEVICE) if e["kind"] == "disconnected"]) == 1
    assert full_retire().json()["vpn_removal"] == "confirmed"
    with support._connection() as conn:
        assert conn.execute("SELECT count(*) FROM disconnect_queue").fetchone()[0] == 0


def test_stale_lease_recovers_and_old_completion_cannot_confirm(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(support.time, "time", lambda: now[0])
    issue()
    receive()
    full_retire()
    old, _ = support.claim_disconnection(DEVICE)
    now[0] += 241
    assert support.pending_disconnections() == [DEVICE]
    current, _ = support.claim_disconnection(DEVICE)
    support.finish_disconnection(DEVICE, old, True)
    assert support.enrollment_state(DEVICE)["vpn_removal"] == "running"
    support.finish_disconnection(DEVICE, current, True)
    assert support.enrollment_state(DEVICE)["vpn_removal"] == "confirmed"


def test_worker_cancels_bound_runs_then_confirms_with_existing_coordinator(monkeypatch):
    from app.application.it_ops import helpnet_agent, helpnet_diagnostics
    issue()
    receive()
    full_retire()
    calls = []
    monkeypatch.setattr(helpnet_agent, "cancel_device", lambda d: calls.append(("agent", d)))
    monkeypatch.setattr(helpnet_diagnostics, "cancel", lambda d: calls.append(("mcp", d)))
    monkeypatch.setattr(helpnet_disconnect, "_call_coordinator", lambda d, label: calls.append((label, d)) or True)
    helpnet_disconnect.process_pending()
    assert calls == [("agent", DEVICE), ("mcp", DEVICE), ("Marina", DEVICE)]
    assert support.enrollment_state(DEVICE)["vpn_removal"] == "confirmed"


@pytest.mark.parametrize("address,tls,status", [("10.203.77.2", True, 200), ("127.0.0.1", True, 200),
                                                (ADDRESS, True, 403), ("127.0.0.1", False, 403)])
def test_private_health_is_operator_tls_only(address, tls, status):
    response = call(helpnet_registration.app, "GET", "/health", address=address, tls=tls)
    assert response.status_code == status
    if status == 200:
        assert response.json() == {"status": "ok", "protocol": 1, "dynamic_sources": False, "maintenance_protocol": 1}


def configured(tmp_path, monkeypatch):
    settings_dir = tmp_path / "secrets/elira-runtime"
    settings_dir.mkdir(parents=True)
    options = {"registration_url": "https://10.203.77.2:8743/register", "ssh_operator": "10.203.77.2",
               "registrar_cert_sha256": "A" * 64}
    (tmp_path / "elira-support.json").write_text(json.dumps(options))
    (settings_dir / "settings.json").write_text(json.dumps({"cert": str(tmp_path / "cert.pem")}))
    monkeypatch.setenv("ELIRA_HELPNET_OPERATOR_ROOT", str(tmp_path))
    return options


def test_status_requires_real_registrar_readiness_and_reports_no_secrets(tmp_path, monkeypatch):
    configured(tmp_path, monkeypatch)
    monkeypatch.setattr(helpnet_enrollment, "_registrar_status", lambda *args: {"ready": False, "maintenance_ready": False})
    assert helpnet_enrollment.status()["error"] == "registrar_unavailable"
    monkeypatch.setattr(helpnet_enrollment, "_registrar_status", lambda *args: {"ready": True, "maintenance_ready": True})
    result = helpnet_enrollment.status(DEVICE)
    assert result["ready"] and result["dynamic_sources"]
    assert result["maintenance_registrar_ready"] is True
    assert result["device"] == {"id": DEVICE, "state": "missing"}
    issue()
    result = helpnet_enrollment.status(DEVICE)
    assert result["device"]["state"] == "issued"
    assert not ({"grant_hash", "installation", "host_key", "label"} & result["device"].keys())
    monkeypatch.setattr(helpnet_enrollment.time, "time", lambda: 4_000_000_000.)
    assert helpnet_enrollment.status(DEVICE)["error"] == "grant_expired"
    assert helpnet_enrollment.status(DEVICE)["ready"] is False


@pytest.mark.parametrize("invalid", [[], {"registration_url": 4},
    {"registration_url": "http://10.203.77.2:8743/register", "ssh_operator": "10.203.77.2", "registrar_cert_sha256": "A" * 64}])
def test_status_malformed_configuration_fails_closed(tmp_path, monkeypatch, invalid):
    configured(tmp_path, monkeypatch)
    (tmp_path / "elira-support.json").write_text(json.dumps(invalid))
    assert helpnet_enrollment.status()["ready"] is False


def test_status_tls_failure_is_bounded_and_fail_closed(tmp_path, monkeypatch):
    configured(tmp_path, monkeypatch)
    def fail(*args):
        raise ssl.SSLCertVerificationError("rejected")
    monkeypatch.setattr(helpnet_enrollment, "_registrar_status", fail)
    assert helpnet_enrollment.status()["error"] == "registrar_unavailable"


@pytest.mark.parametrize("pin,body,expected,maintenance_expected", [
    (hashlib.sha256(b"certificate").hexdigest(), b'{"status":"ok","protocol":1,"dynamic_sources":true}', True, False),
    ("0" * 64, b'{"status":"ok","protocol":1,"dynamic_sources":true}', False, False),
    (hashlib.sha256(b"certificate").hexdigest(), b'{"status":"ok","protocol":true,"dynamic_sources":true}', False, False),
    (hashlib.sha256(b"certificate").hexdigest(), b'{"status":"ok","protocol":1,"dynamic_sources":false}', False, False),
    (hashlib.sha256(b"certificate").hexdigest(), b" " * 2049, False, False),
    (hashlib.sha256(b"certificate").hexdigest(), b'{"status":"ok","protocol":1,"dynamic_sources":true,"maintenance_protocol":1}', True, True),
    (hashlib.sha256(b"certificate").hexdigest(), b'{"status":"ok","protocol":1,"dynamic_sources":true,"maintenance_protocol":true}', True, False),
    (hashlib.sha256(b"certificate").hexdigest(), b'{"status":"ok","protocol":1,"dynamic_sources":true,"maintenance_protocol":2}', True, False),
])
def test_registrar_checks_ca_pin_and_protocol_and_closes_connection(tmp_path, monkeypatch, pin, body, expected, maintenance_expected):
    calls = []
    expected_context = object()
    cert = tmp_path / "certificate.pem"
    monkeypatch.setattr(helpnet_enrollment.ssl, "create_default_context",
                        lambda **kwargs: calls.append(kwargs) or expected_context)
    class Peer:
        def getpeercert(self, *, binary_form):
            assert binary_form is True
            return b"certificate"
    class Connection:
        sock = Peer()
        status = 200
        def connect(self):
            calls.append("connect")
        def request(self, *args, **kwargs):
            assert args == ('GET', '/health')
            calls.append("request")
        def getresponse(self):
            return self
        def read(self, size):
            assert size == 2049
            return body
        def close(self):
            calls.append("closed")
    def connection(host, port, *, timeout, context):
        assert (host, port, timeout, context) == ("10.203.77.2", 8743, 4, expected_context)
        return Connection()
    monkeypatch.setattr(helpnet_enrollment.http.client, "HTTPSConnection", connection)
    result = helpnet_enrollment._registrar_status("https://10.203.77.2:8743/register", cert, pin)
    assert result == {"ready": expected, "maintenance_ready": maintenance_expected}
    assert calls[0] == {"cafile": str(cert)} and calls[-1] == "closed"
    if pin == "0" * 64:
        assert "request" not in calls
    # A new operator's local source readiness cannot manufacture a capability absent from the actual old TLS role.
    from app.application.it_ops import helpnet_maintenance
    options = configured(tmp_path, monkeypatch)
    options["registrar_cert_sha256"] = pin
    (tmp_path / "elira-support.json").write_text(json.dumps(options))
    monkeypatch.setattr(helpnet_maintenance, "source_status", lambda: {"maintenance_protocol": 1,
        "maintenance_source_ready": True, "maintenance_source_manifest_sha256": "b" * 64})
    status = helpnet_enrollment.status()
    assert status["ready"] is expected and status["dynamic_sources"] is expected
    assert status["maintenance_source_ready"] is True
    assert status["maintenance_registrar_ready"] is maintenance_expected
