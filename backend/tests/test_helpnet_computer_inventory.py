"""Authenticated saved hardware inventory, independent of maintenance authorization."""
import json

import pytest

from app.application.it_ops import helpnet_fleet
from app.core import data_files
from app.infrastructure.it_ops import maintenance as store, support
from app.infrastructure.it_ops.computer_inventory import COMPUTER_INVENTORY_MAX_BYTES, ComputerInventory
from test_helpnet_maintenance import CLAIM, call, fixture, inventory, plan_apply
from test_helpnet_support import DEVICE


def computer():
    stamp = 1794200000
    sections = {name: {"status": "unavailable", "collected_at": stamp, "error_code": "provider_missing",
                       "truncated": False, "total_count": None, "rows": []}
                for name in ComputerInventory.model_fields["sections"].annotation.model_fields}

    def available(name, rows):
        sections[name] = {"status": "available", "collected_at": stamp, "error_code": None,
                          "truncated": False, "total_count": len(rows), "rows": rows}

    available("system", [{"hostname": "FIXTURE-WIN", "manufacturer": "Fixture", "model": "Workstation", "serial": "SERIAL1"}])
    available("os", [{"caption": "Windows 11 Pro", "build": "26100", "ubr": 1234, "architecture": "64-bit"}])
    available("cpu", [{"name": "Fixture CPU", "cores": 8, "threads": 16}])
    available("memory", [{"installed_bytes": 16 * 1024 ** 3, "available_bytes": 0, "used_bytes": None}])
    available("physical_disks", [{"index": 0, "model": "Physical one", "size_bytes": 1024 ** 4}])
    available("volumes", [{"mount": "C:", "capacity_bytes": 512 * 1024 ** 3, "free_bytes": 0},
                          {"mount": "D:", "capacity_bytes": 512 * 1024 ** 3, "free_bytes": None}])
    return {"version": 1, "collected_at": stamp, "sections": sections}


def send(fixture, value):
    return fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory={**inventory(), "computer": value}))


def rows(fixture):
    with support._connection() as conn:
        return {row["device"]: dict(row) for row in conn.execute("SELECT * FROM maintenance_inventory")}


def test_snapshot_roundtrip_keeps_counts_nulls_and_separate_timestamps(fixture):
    fixture["ready"]()
    value = computer()
    response = send(fixture, value)
    assert response.is_success, response.text
    assert response.json()["computer_inventory_protocol"] == 1
    state = call(fixture["operator"], "GET", f"/api/helpnet/devices/{DEVICE}/maintenance").json()
    saved = state["computer"]
    assert saved["collected_at"] == value["collected_at"] < state["computer_received_at"] <= state["last_seen"]
    assert saved["sections"]["physical_disks"]["total_count"] == 1
    assert saved["sections"]["volumes"]["total_count"] == 2
    volumes = saved["sections"]["volumes"]["rows"]
    assert volumes[0]["free_bytes"] == 0 and volumes[1]["free_bytes"] is None
    assert saved["sections"]["memory"]["rows"][0]["used_bytes"] is None
    assert saved["sections"]["antivirus"]["status"] == "unavailable"
    assert set(rows(fixture)) == {DEVICE}
    listed = call(fixture["operator"], "GET", "/api/helpnet/maintenance/devices").json()
    assert "computer" not in listed[0]["maintenance"]
    assert "computer_received_at" not in listed[0]["maintenance"]


def test_telemetry_changes_do_not_invalidate_queued_repair_but_controls_do(fixture):
    fixture["ready"]()
    assert send(fixture, computer()).is_success
    planned, _ = plan_apply(fixture)
    revision = store.state(DEVICE)["inventory_revision"]
    value = computer()
    value["collected_at"] += 600
    value["sections"]["memory"]["rows"][0]["available_bytes"] = 1024
    response = send(fixture, value)
    assert response.is_success, response.text
    assert response.json()["inventory_revision"] == revision
    assert response.json()["job"]["id"] == planned["id"]
    assert store.state(DEVICE)["job"]["state"] == "running"


def test_legacy_poll_preserves_old_snapshot_without_claiming_new_collection(fixture):
    fixture["ready"]()
    assert send(fixture, computer()).is_success
    previous = store.state(DEVICE)
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory())).is_success
    current = store.state(DEVICE)
    assert current["computer"] == previous["computer"]
    assert current["computer_received_at"] == previous["computer_received_at"]
    assert current["inventory_revision"] == previous["inventory_revision"]
    assert current["last_seen"] >= previous["last_seen"]


def test_legacy_module_has_no_invented_hardware_and_controls_still_change_revision(fixture):
    fixture["ready"]()
    old = store.state(DEVICE)
    assert "computer" not in old
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=inventory(ssh={"status": "broken"}))).is_success
    assert store.state(DEVICE)["inventory_revision"] == old["inventory_revision"] + 1


@pytest.mark.parametrize("mutate", [
    lambda value: value.update(product_key="do-not-echo-private-key"),
    lambda value: value["sections"]["software"]["rows"].append({"uninstall_string": "secret"}),
    lambda value: value["sections"]["system"]["rows"][0].update(serial="x" * 257),
    lambda value: value["sections"]["memory"]["rows"][0].update(available_bytes=-1),
    lambda value: value["sections"]["memory"]["rows"][0].update(available_bytes=True),
    lambda value: value["sections"]["volumes"].update(total_count=1),
    lambda value: value["sections"]["antivirus"].update(total_count=0),
    lambda value: value["sections"]["cpu"].update(truncated=True),
    lambda value: value["sections"]["cpu"].update(collected_at=value["collected_at"] + 1),
    lambda value: value["sections"]["cpu"].update(rows=[{}] * 33, total_count=33),
    lambda value: value["sections"]["system"]["rows"][0].update(hostname="invalid\nlog"),
])
def test_invalid_or_overcollected_snapshot_is_sanitized_and_not_saved(fixture, mutate):
    fixture["ready"]()
    before = rows(fixture)
    value = computer()
    mutate(value)
    response = send(fixture, value)
    assert response.status_code == 422, response.text
    assert "do-not-echo" not in response.text and "invalid\nlog" not in response.text
    assert rows(fixture) == before


def test_large_software_inventory_allowed_only_on_poll_and_fleet_parser_remains_valid(fixture, monkeypatch):
    monkeypatch.setattr(data_files, "DATA_DIR", fixture["data"])
    fixture["ready"]()
    value = computer()
    section = value["sections"]["software"]
    section.update(status="partial", error_code="size_limit", total_count=1000, truncated=True,
                   rows=[{"name": f"App {index} " + "x" * 120, "version": "1.0", "architecture": "x64"} for index in range(300)])
    assert 32768 < len(json.dumps(value).encode("utf-8")) < COMPUTER_INVENTORY_MAX_BYTES
    response = send(fixture, value)
    assert response.is_success, response.text
    device = helpnet_fleet.project()["devices"][0]
    assert "inventory_invalid" not in {issue["code"] for issue in device["issues"]}
    assert device["maintenance"]["components"]
    assert "computer" not in device["maintenance"]  # Full details use the selected-PC maintenance endpoint.
    body = fixture["identity"](job_id="maintenance-" + "a" * 32, lease=CLAIM, unknown="x" * 33000)
    assert fixture["private"]("package", body).status_code == 413


def test_computer_size_and_poll_envelope_are_bounded(fixture):
    fixture["ready"]()
    before = rows(fixture)
    value = computer()
    section = value["sections"]["software"]
    section.update(status="available", error_code=None, total_count=512,
                   rows=[{"name": "x" * 220, "publisher": "y" * 220, "version": "z" * 120} for _ in range(512)])
    response = send(fixture, value)
    assert response.status_code == 413
    section.update(total_count=400, rows=section["rows"][:400])
    response = send(fixture, value)
    assert response.status_code == 422, response.text
    assert rows(fixture) == before


def test_revoked_or_wrong_installation_cannot_ingest_inventory(fixture):
    fixture["ready"]()
    before = rows(fixture)
    wrong = fixture["private"]("poll", fixture["identity"](claim=CLAIM, installation="f" * 32,
                                                         inventory={**inventory(), "computer": computer()}))
    assert wrong.status_code == 403
    support.revoke(DEVICE)
    response = send(fixture, computer())
    assert response.status_code in {200, 403}
    if response.is_success:
        assert response.json()["state"] == "blocked"
    assert rows(fixture) == before
