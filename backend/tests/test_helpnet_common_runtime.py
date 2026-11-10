"""The operator uses the normal API/skills/MCP definitions, without copies."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.api.helpnet_runtime import operator_app, receipt_app


def test_shared_mcp_config_remains_the_single_live_source(tmp_path):
    source = tmp_path / "shared" / "mcp_servers.json"
    source.parent.mkdir()
    source.write_text('{"servers":[{"id":"first"}]}', encoding="utf-8")
    script = (
        "import json,os; from pathlib import Path; "
        "from app.application.tool_providers import mcp_runtime as m; "
        "assert m.CONFIG_PATH == Path(os.environ['ELIRA_MCP_CONFIG_PATH']).resolve(); "
        "assert m._read_config()['servers'][0]['id']=='first'; "
        "m.CONFIG_PATH.write_text('{\"servers\":[{\"id\":\"updated\"}]}',encoding='utf-8'); "
        "assert m._read_config()['servers'][0]['id']=='updated'"
    )
    result = subprocess.run([sys.executable, "-c", script], env={**os.environ,
        "ELIRA_MCP_CONFIG_PATH": str(source), "ELIRA_DATA_DIR": str(tmp_path / "private"),
        "PYTHONPATH": os.pathsep.join((str(Path(__file__).resolve().parents[1]),
                                       str(Path(__file__).resolve().parents[2] / "shared")))},
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(source.read_text(encoding="utf-8"))["servers"][0]["id"] == "updated"
    assert not (tmp_path / "private" / "mcp_servers.json").exists()


def test_operator_includes_the_canonical_route_registry(tmp_path):
    from app.api.routes.registry import ALL_ROUTERS
    application = operator_app(tmp_path)
    paths = {getattr(route, "path", "") for route in application.routes}
    canonical = {getattr(route, "path", "") for router in ALL_ROUTERS for route in router.routes}
    assert canonical <= paths
    assert "/api/skills/download/{filename}" in paths


@pytest.mark.parametrize("origin", ["http://tauri.localhost", "http://127.0.0.1:8742"])
def test_operator_native_cors_keeps_loopback_boundary(tmp_path, origin):
    from test_helpnet_support import call
    app = operator_app(tmp_path)
    headers = {"Host": "127.0.0.1:8742", "Origin": origin}
    response = call(app, "GET", "/health", address="127.0.0.1", tls=False, headers=headers)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin
    assert "x-run-id" in response.headers["access-control-expose-headers"].lower()
    preflight = call(app, "OPTIONS", "/api/helpnet/devices", address="127.0.0.1", tls=False,
                     headers={**headers, "Access-Control-Request-Method": "POST",
                              "Access-Control-Request-Headers": "content-type"})
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin
    for overrides, address in [({"Origin": "https://example.com"}, "127.0.0.1"),
                               ({"Host": "attacker.local:8742"}, "127.0.0.1"),
                               ({}, "10.203.77.131")]:
        rejected = call(app, "GET", "/health", address=address, tls=False,
                        headers={**headers, **overrides})
        assert rejected.status_code == 403
        assert "access-control-allow-origin" not in rejected.headers


def test_registrar_wrapper_proves_dynamic_sources_and_rechecks_every_request(monkeypatch):
    from app.api import helpnet_registration
    from app.infrastructure.it_ops import support
    from test_helpnet_support import call
    base_middleware = tuple(helpnet_registration.app.user_middleware)
    allowed = set()
    monkeypatch.setattr(support, "registration_source_allowed", lambda address, **kw: address in allowed)
    app = receipt_app()
    assert call(app, "GET", "/health", address="10.203.77.2").json()["dynamic_sources"] is True
    address = "10.203.77.199"
    assert call(app, "GET", "/not-an-endpoint", address=address).status_code == 403
    allowed.add(address)
    assert call(app, "GET", "/not-an-endpoint", address=address).status_code == 404
    allowed.clear()
    assert call(app, "GET", "/not-an-endpoint", address=address).status_code == 403
    assert tuple(helpnet_registration.app.user_middleware) == base_middleware
    assert call(helpnet_registration.app, "GET", "/health", address="10.203.77.2").json()["dynamic_sources"] is False


def test_registrar_factories_are_fresh_and_preserve_the_direct_receipt_envelope(monkeypatch):
    from app.infrastructure.it_ops import support
    from test_helpnet_support import call

    monkeypatch.setattr(support, "registration_source_allowed", lambda *_args, **_kw: True)
    first, second = receipt_app(), receipt_app()
    assert first is not second
    assert call(first, "GET", "/health", address="10.203.77.2").json()["dynamic_sources"] is True
    assert call(second, "GET", "/health", address="10.203.77.2").json()["dynamic_sources"] is True
    for application in (first, second):
        assert call(application, "POST", "/register", headers={"Forwarded": "for=127.0.0.1"}, json={}).status_code == 400
        assert call(application, "POST", "/retire", content=b"x" * 2049).status_code == 413
