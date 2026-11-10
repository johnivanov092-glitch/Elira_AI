"""Disposable bootstrap admission/claim fixtures; no real Kit, process, network or client."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.api.routes import helpnet_maintenance as routes
from app.application.it_ops import helpnet_bootstrap as application
from app.infrastructure.it_ops import bootstrap, maintenance, support
from test_helpnet_maintenance import fixture, call, REQUEST, CREDENTIAL
from test_helpnet_support import ADDRESS, DEVICE, HANDLE, TOKEN

URL = f"/api/helpnet/devices/{DEVICE}/maintenance/bootstrap-code"
NONCE = "n" * 43


def issue(fixture, request_id=REQUEST):
    response = call(fixture["operator"], "POST", URL, json={"request_id": request_id})
    assert response.status_code == 200
    return response.json()


def proof(issued, **changes):
    return {"protocol": 1, "device": DEVICE, "installation": HANDLE, "grant": TOKEN,
            "code": issued["code"], "nonce": NONCE, **changes}


def private(fixture, action, body, **kwargs):
    return fixture["private"]("bootstrap-" + action, body, **kwargs)


def table_names():
    with support._connection() as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_code_alphabet_normalization_and_strict_proof_redaction():
    raw, grouped = bootstrap._code()
    assert len(raw) == 26 and len(grouped) == 30 and raw[0] in "01234567"
    assert bootstrap.normalize_code(grouped.lower()) == raw
    assert bootstrap.normalize_code(raw.lower()) == raw
    for value in (" " + grouped, grouped + " ", grouped.replace("-", " "), "I" + raw[1:], "O" + raw[1:], "U" + raw[1:], "8" + raw[1:], "é" + raw[1:]):
        with pytest.raises(ValueError):
            bootstrap.normalize_code(value)
    model = routes.BootstrapProof(protocol=1, device=DEVICE, installation=HANDLE, grant=TOKEN, code=grouped, nonce=NONCE)
    assert grouped not in repr(model) and TOKEN not in repr(model) and NONCE not in repr(model)


def test_lazy_schema_issue_reveal_once_scope_and_hash_only(fixture):
    assert "maintenance_bootstrap_codes" not in table_names()
    assert call(fixture["operator"], "GET", URL).json()["issue"] is None
    body = {"protocol": 1, "device": DEVICE, "installation": HANDLE, "grant": TOKEN, "code": "0" * 26, "nonce": NONCE}
    assert private(fixture, "redeem", body).status_code == 403
    assert "maintenance_bootstrap_codes" not in table_names()
    first = issue(fixture)
    metadata = first["issue"]
    assert metadata["kind"] == "initial_patch" and metadata["operations"] == ["registration.refresh", "module.update"]
    assert 0 < metadata["expires_at"] - metadata["created_at"] <= 900
    again = issue(fixture)
    assert "code" not in again and again["issue"]["id"] == metadata["id"]
    assert len(fixture["built"]) == 1
    with support._connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        saved = dict(conn.execute("SELECT * FROM maintenance_bootstrap_codes").fetchone())
        assert first["code"] not in json.dumps(saved) and bootstrap.normalize_code(first["code"]) not in json.dumps(saved)
        assert saved["nonce_hash"] is None
        assert conn.execute("SELECT COUNT(*) FROM maintenance_jobs").fetchone()[0] == 1


def test_ready_device_automatic_module_only_and_existing_credentials_unchanged(fixture):
    fixture["ready"]()
    with support._connection() as conn:
        before = tuple(conn.execute("SELECT * FROM maintenance_credentials").fetchone())
    first = issue(fixture)
    assert first["issue"]["kind"] == "recovery" and first["issue"]["operations"] == ["module.update"]
    claimed = private(fixture, "redeem", proof(first))
    assert claimed.status_code == 200
    descriptor = claimed.json()["descriptor"]
    assert descriptor["package_request_id"] == REQUEST and descriptor["installation"] == HANDLE
    assert descriptor["operations"] == ["module.update"] and "url" not in descriptor and "path" not in descriptor
    with support._connection() as conn:
        assert tuple(conn.execute("SELECT * FROM maintenance_credentials").fetchone()) == before
        saved = dict(conn.execute("SELECT * FROM maintenance_bootstrap_codes").fetchone())
        assert saved["nonce_hash"] == bootstrap._hash("nonce", NONCE) and NONCE not in json.dumps(saved)


def test_redeem_exact_retry_download_status_after_code_ttl_no_new_native_attempt(fixture, monkeypatch):
    first = issue(fixture)
    body = proof(first)
    assert private(fixture, "package", body).status_code == 403
    claimed = private(fixture, "redeem", body)
    assert claimed.status_code == 200
    descriptor = claimed.json()["descriptor"]
    assert private(fixture, "redeem", body).json()["descriptor"] == descriptor
    archive = private(fixture, "package", body)
    assert archive.status_code == 200 and archive.headers["cache-control"] == "no-store"
    assert hashlib.sha256(archive.content).hexdigest() == descriptor["package_sha256"]
    assert len(archive.content) == descriptor["size"]
    monkeypatch.setattr(bootstrap.time, "time", lambda: first["issue"]["expires_at"] + 1)
    assert private(fixture, "redeem", body).json()["descriptor"] == descriptor
    assert private(fixture, "package", body).content == archive.content
    status = private(fixture, "status", body)
    assert status.status_code == 200 and status.json()["issue"]["state"] == "claimed"
    assert private(fixture, "redeem", proof(first, nonce="q" * 43)).status_code == 403
    with support._connection() as conn:
        assert conn.execute("SELECT attempt FROM maintenance_jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM maintenance_jobs").fetchone()[0] == 1
    monkeypatch.setattr(bootstrap.time, "time", lambda: descriptor["expires_at"] + 1)
    assert private(fixture, "package", body).status_code == 403


def test_expired_unclaimed_replace_keeps_same_package_job_and_expiry(fixture, monkeypatch):
    first = issue(fixture)
    monkeypatch.setattr(bootstrap.time, "time", lambda: first["issue"]["expires_at"] + 1)
    assert private(fixture, "redeem", proof(first)).status_code == 403
    replacement_url = URL + "/" + first["issue"]["id"] + "/replace"
    replaced = call(fixture["operator"], "POST", replacement_url, json={"request_id": "2" * 32})
    assert replaced.status_code == 200
    second = replaced.json()
    assert second["issue"]["expires_at"] > first["issue"]["expires_at"]
    assert second["issue"]["expires_at"] <= first["issue"]["package_expires_at"]
    for key in ("package_request_id", "job_id", "package_sha256", "manifest_sha256", "package_expires_at"):
        assert second["issue"][key] == first["issue"][key]
    assert "code" not in call(fixture["operator"], "POST", replacement_url, json={"request_id": "2" * 32}).json()
    assert private(fixture, "redeem", proof(first)).status_code == 403
    assert private(fixture, "redeem", proof(second)).status_code == 200
    assert call(fixture["operator"], "POST", URL + "/" + second["issue"]["id"] + "/replace", json={"request_id": "3" * 32}).status_code == 409
    assert call(fixture["operator"], "DELETE", URL + "/" + second["issue"]["id"]).status_code == 409
    assert len(fixture["built"]) == 1


@pytest.mark.parametrize("changes", [{"installation": "f" * 32}, {"grant": "z" * 43}, {"device": "client-" + "f" * 24}])
def test_wrong_identity_grant_device_never_claims(fixture, changes):
    first = issue(fixture)
    assert call(fixture["operator"], "GET", URL).headers["cache-control"] == "no-store"
    response = private(fixture, "redeem", proof(first, **changes))
    assert response.status_code == 403
    assert TOKEN not in response.text and first["code"] not in response.text and NONCE not in response.text
    assert call(fixture["operator"], "GET", URL).json()["issue"]["state"] == "issued"


def test_wrong_source_private_envelope_and_validation_never_echo_secrets(fixture):
    first = issue(fixture)
    body = proof(first)
    assert call(fixture["registrar"], "POST", "/maintenance/bootstrap-redeem", port=8743, tls=True,
                address="10.203.77.222", json=body).status_code == 403
    assert private(fixture, "redeem", body, headers={"X-Forwarded-For": ADDRESS}).status_code == 403
    assert call(fixture["operator"], "POST", "/maintenance/bootstrap-redeem", json=body).status_code == 404
    bad = private(fixture, "redeem", {**body, "nonce": "invalid-secret", "extra": TOKEN})
    assert bad.status_code == 422 and TOKEN not in bad.text and "invalid-secret" not in bad.text
    assert call(fixture["operator"], "POST", URL, json={"request_id": "2" * 32, "operations": ["vpn.repair"]}).status_code == 422


def test_failed_attempt_counters_commit_survive_reopen_and_bound_unknown_keys(fixture):
    first = issue(fixture)
    bad = proof(first, code="0" * 26)
    for _ in range(20):
        assert private(fixture, "redeem", bad).status_code == 403
    assert private(fixture, "redeem", proof(first)).status_code == 429
    with support._connection() as conn:
        rows = [dict(row) for row in conn.execute("SELECT * FROM maintenance_bootstrap_limits")]
    assert len(rows) == 2 and {row["scope"] for row in rows} == {"ip", "device"}
    assert all(row["attempts"] == 20 for row in rows)


def test_parallel_claim_one_nonce_wins_and_no_second_job(fixture):
    first = issue(fixture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda nonce: private(fixture, "redeem", proof(first, nonce=nonce)).status_code, [NONCE, "q" * 43]))
    assert sorted(results) == [200, 403]
    assert len(fixture["built"]) == 1


def test_revoke_and_current_lifecycle_source_or_package_drift_block_delivery(fixture):
    first = issue(fixture)
    response = call(fixture["operator"], "DELETE", URL + "/" + first["issue"]["id"])
    assert response.status_code == 200 and response.json()["issue"]["state"] == "revoked"
    assert private(fixture, "redeem", proof(first)).status_code == 403
    with support._connection() as conn:
        assert conn.execute("SELECT state FROM maintenance_jobs").fetchone()[0] == "awaiting_receipt"


@pytest.mark.parametrize("mutation", ["source", "archive", "registration"])
def test_source_archive_registration_drift_never_claim(fixture, mutation):
    first = issue(fixture)
    if mutation == "source":
        (fixture["root"] / "client-package/Install-Helpnet.cmd").write_text("changed", encoding="utf-8")
    elif mutation == "archive":
        with support._connection() as conn:
            relative = json.loads(conn.execute("SELECT descriptor_json FROM maintenance_downloads").fetchone()[0])["path"]
        (fixture["root"] / relative).write_bytes(b"modified")
    else:
        support.revoke(DEVICE)
    assert private(fixture, "redeem", proof(first)).status_code in {403, 409, 503}
    with support._connection() as conn:
        assert conn.execute("SELECT claimed FROM maintenance_bootstrap_codes").fetchone()[0] is None


def test_only_active_registered_scope_and_no_other_package_rebuild(fixture):
    support.revoke(DEVICE)
    assert call(fixture["operator"], "POST", URL, json={"request_id": REQUEST}).status_code == 409
    assert fixture["built"] == []


def test_claimed_status_reports_final_job_without_redelivery(fixture):
    first = issue(fixture)
    body = proof(first)
    assert private(fixture, "redeem", body).status_code == 200
    with support._connection(write=True) as conn:
        conn.execute("UPDATE maintenance_jobs SET state='verified',attempt=1 WHERE id=?", (first["issue"]["job_id"],))
    result = private(fixture, "status", body)
    assert result.status_code == 200 and result.json()["job"]["state"] == "verified"
    assert private(fixture, "redeem", body).status_code == 403
    assert private(fixture, "package", body).status_code == 403


def test_unregistered_identity_is_generic_refusal_not_type_error(fixture):
    first = issue(fixture)
    with support._connection(write=True) as conn:
        conn.execute("UPDATE devices SET installation=NULL,registered=NULL WHERE id=?", (DEVICE,))
    assert private(fixture, "redeem", proof(first)).status_code == 403


def test_shared_installer_fixed_receipt_bytes_no_store_and_no_state(fixture, monkeypatch, tmp_path):
    root = tmp_path / "candidate"
    folder = root / "integrations/helpnet/bootstrap"
    folder.mkdir(parents=True)
    monkeypatch.setattr(application, "__file__", str(root / "backend/app/application/it_ops/helpnet_bootstrap.py"))
    content = b"MZ inert fixture, never executed"
    (folder / "Helpnet-Setup.exe").write_bytes(content)
    (folder / "artifact.json").write_text(json.dumps({"protocol": 1, "filename": "Helpnet-Setup.exe", "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest()}), encoding="utf-8")
    response = call(fixture["operator"], "GET", "/api/helpnet/maintenance/bootstrap-installer")
    assert response.status_code == 200 and response.content == content and response.headers["cache-control"] == "no-store"
    assert "Helpnet-Setup.exe" in response.headers["content-disposition"]
    assert "maintenance_bootstrap_codes" not in table_names() and not fixture["built"]
    (folder / "Helpnet-Setup.exe").write_bytes(b"tamper")
    assert call(fixture["operator"], "GET", "/api/helpnet/maintenance/bootstrap-installer").status_code == 503
