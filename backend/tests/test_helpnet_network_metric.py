"""Optional metric jobs use the real bounded plan/pull/receipt path, inert packages only."""
import hashlib
import json
import zipfile

import pytest

from app.api.routes.helpnet_maintenance import Inventory, Plan
from app.application.it_ops import helpnet_maintenance as service
from app.infrastructure.it_ops import maintenance as store
from app.infrastructure.it_ops.maintenance_schema import LEGACY_OPERATIONS, OPERATIONS
from test_helpnet_maintenance import fixture, call, inventory, receipts, CLAIM, REQUEST
from test_helpnet_support import DEVICE

GUID = "35e55f31-3dda-4150-ace3-d4d4e65d147d"
CHANGE = "b" * 32
BASE = f"/api/helpnet/devices/{DEVICE}/maintenance"
SET, RESTORE = "network.metric.set", "network.metric.restore"


def row(**changes):
    return {"interface_guid": GUID, "index": 4, "name": "Ethernet", "ipv4": ["192.168.1.2"],
            "active": {"automatic": "Enabled", "metric": 25}, "persistent": {"automatic": "Enabled", "metric": 25},
            "fingerprint": "b" * 64, "change_id": None, "original": None, **changes}


def intent(**changes):
    return {"version": 1, "interface_guid": GUID, "address_family": "IPv4", "lan_server_ipv4": "192.168.1.10",
            "target_metric": 1, "expected_fingerprint": "b" * 64, **changes}


def new_inventory(fixture, selected=None):
    value = inventory()
    value.update(capabilities=list(OPERATIONS), module_source_sha256=service._sources(fixture["root"]),
                 network_metric={"version": 1, "interfaces": [selected or row()]})
    value["components"].append({"component": "network", "status": "ok", "ownership": "owned", "version": "1", "fingerprint": "c" * 64})
    return value


def ready(fixture, selected=None):
    fixture["ready"]()
    value = new_inventory(fixture, selected)
    result = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value))
    assert result.is_success, result.text
    return value


def prepare(fixture, operation=SET, parameters=None, request_id=REQUEST):
    return call(fixture["operator"], "POST", BASE + "/plan", json={"request_id": request_id, "operations": [operation], "network_metric": parameters or intent()})


def lease(fixture, selected=None, operation=SET, parameters=None):
    value = ready(fixture, selected)
    plan = prepare(fixture, operation, parameters)
    assert plan.is_success, plan.text
    result = call(fixture["operator"], "POST", BASE + "/apply", json={"request_id": REQUEST, "plan_sha": plan.json()["plan_sha"]})
    assert result.is_success, result.text
    pulled = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value))
    assert pulled.is_success, pulled.text
    return plan.json(), pulled.json()["job"]


def evidence(action="set", **changes):
    return {"interface_guid": GUID, "address_family": "IPv4", "action": action, "change_id": CHANGE,
            "fingerprint": "d" * 64, "status": "applied" if action == "set" else "restored",
            "active": {"automatic": "Disabled", "metric": 1}, "persistent": {"automatic": "Disabled", "metric": 1}, **changes}


def finish(fixture, job, value):
    return fixture["private"]("complete", fixture["identity"](job_id=job["id"], lease=CLAIM,
                              receipts=receipts(job["operations"], **({"network_metric": value} if value is not None else {}))))


def test_negotiation_preserves_legacy_seven_until_authenticated_new_capabilities(fixture):
    fixture["ready"]()
    old = fixture["private"]("poll", fixture["identity"](claim=CLAIM)).json()
    assert old["allowed_operations"] == list(LEGACY_OPERATIONS)
    assert old["network_metric_protocol"] == 1
    value = new_inventory(fixture)
    response = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value)).json()
    assert response["allowed_operations"] == list(OPERATIONS)
    value["capabilities"].remove(RESTORE)
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value)).json()["allowed_operations"] == list(LEGACY_OPERATIONS)


@pytest.mark.parametrize("patch", [{"interface_guid": GUID.upper()}, {"interface_guid": "../Ethernet"}, {"address_family": "IPv6"},
                                  {"lan_server_ipv4": "example.com"}, {"lan_server_ipv4": "127.0.0.1"}, {"lan_server_ipv4": "224.0.0.1"},
                                  {"target_metric": 2}, {"target_metric": True}, {"expected_fingerprint": "bad"}, {"change_id": CHANGE}])
def test_fixed_metric_plan_rejects_unbounded_or_ambiguous_parameters(fixture, patch):
    result = prepare(fixture, parameters=intent(**patch))
    assert result.status_code == 422
    assert fixture["built"] == []


def test_no_combined_actions_no_offline_metric_and_no_metric_params_on_ordinary_plan(fixture):
    fixture["ready"]()
    for operations, parameters in [([SET, "vpn.repair"], intent()), ([SET], None), (["vpn.repair"], intent()), ([RESTORE], intent())]:
        result = call(fixture["operator"], "POST", BASE + "/plan", json={"request_id": REQUEST, "operations": operations, "network_metric": parameters})
        assert result.status_code == 422, result.text
    result = call(fixture["operator"], "POST", BASE + "/package-download", json={"request_id": REQUEST, "kind": "recovery", "operations": [SET]})
    assert result.status_code == 422
    assert fixture["built"] == []


@pytest.mark.parametrize("change", ["source", "capabilities", "foreign", "fingerprint", "interface"])
def test_fresh_source_capabilities_and_exact_interface_are_required_before_build(fixture, change):
    value = ready(fixture)
    if change == "source": value["module_source_sha256"] = "e" * 64
    if change == "capabilities": value["capabilities"].remove(RESTORE)
    if change == "foreign": value["components"][-1]["ownership"] = "foreign"
    if change == "fingerprint": value["network_metric"]["interfaces"][0]["fingerprint"] = "e" * 64
    if change == "interface": value["network_metric"]["interfaces"] = []
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value)).is_success
    assert prepare(fixture).status_code == 409
    assert fixture["built"] == []


def test_immutable_plan_binds_selected_snapshot_and_request_and_pulls_exact_parameters(fixture):
    plan, job = lease(fixture)
    assert plan["network_metric"] == intent() == job["network_metric"] == fixture["built"][0]["network_metric"]
    assert plan["network_metric_snapshot"] == row()
    assert job["mode"] == "pull" and job["reconcile_only"] is False
    assert prepare(fixture).json()["plan_sha"] == plan["plan_sha"]
    assert prepare(fixture, parameters=intent(lan_server_ipv4="192.168.1.11")).status_code == 409
    assert len(fixture["built"]) == 1
    assert finish(fixture, job, evidence()).json()["state"] == "verified"


def test_snapshot_change_without_control_revision_still_invalidates_apply(fixture):
    value = ready(fixture)
    plan = prepare(fixture).json()
    revision = store.context(DEVICE)["inventory_revision"]
    value["network_metric"]["interfaces"][0]["fingerprint"] = "e" * 64
    fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value))
    assert store.context(DEVICE)["inventory_revision"] == revision
    result = call(fixture["operator"], "POST", BASE + "/apply", json={"request_id": REQUEST, "plan_sha": plan["plan_sha"]})
    assert result.status_code == 409


def test_same_snapshot_change_after_queue_refuses_lease_before_execution(fixture):
    value = ready(fixture)
    plan = prepare(fixture).json()
    assert call(fixture["operator"], "POST", BASE + "/apply", json={"request_id": REQUEST, "plan_sha": plan["plan_sha"]}).is_success
    value["network_metric"]["interfaces"][0]["fingerprint"] = "e" * 64
    assert fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=value)).json()["job"] is None
    assert store.state(DEVICE)["job"]["state"] == "failed"


@pytest.mark.parametrize("bad", [None, {"interface_guid": "a5e55f31-3dda-4150-ace3-d4d4e65d147d"}, {"action": "restore", "status": "restored"},
                               {"active": {"automatic": "Enabled", "metric": 1}}, {"persistent": {"automatic": "Disabled", "metric": 2}},
                               {"change_id": None}, {"status": "restored"}, {"fingerprint": "bad"}])
def test_verified_receipt_requires_exact_owned_metric_postcondition(fixture, bad):
    _, job = lease(fixture)
    result = finish(fixture, job, None if bad is None else evidence(**bad))
    assert result.status_code == 422, result.text
    assert store.state(DEVICE)["job"]["state"] == "running"


def test_already_configured_noop_does_not_adopt_somebody_elses_beforeimage(fixture):
    _, job = lease(fixture)
    result = finish(fixture, job, evidence(status="already_configured_not_adopted", change_id=None))
    assert result.is_success and result.json()["state"] == "verified", result.text
    assert store.state(DEVICE)["job"]["receipts"][0]["evidence"]["network_metric"].get("change_id") is None


def test_restore_requires_owned_change_and_compares_automatic_semantics(fixture):
    original = {"active": {"automatic": "Enabled", "metric": 25}, "persistent": {"automatic": "Enabled", "metric": 25}}
    selected = row(change_id=CHANGE, original=original)
    plan, job = lease(fixture, selected, RESTORE, intent(change_id=CHANGE))
    assert plan["network_metric_snapshot"]["original"] == original
    bad = evidence("restore", change_id="e" * 32, **original)
    assert finish(fixture, job, bad).status_code == 422
    # Automatic values are recomputed by Windows; restoring auto is the postcondition.
    good = evidence("restore", active={"automatic": "Enabled", "metric": 35}, persistent={"automatic": "Enabled", "metric": 45})
    assert finish(fixture, job, good).json()["state"] == "verified"


def test_restore_manual_metric_must_match_saved_beforeimage(fixture):
    original = {"active": {"automatic": "Disabled", "metric": 25}, "persistent": {"automatic": "Disabled", "metric": 25}}
    _, job = lease(fixture, row(change_id=CHANGE, original=original), RESTORE, intent(change_id=CHANGE))
    assert finish(fixture, job, evidence("restore")).status_code == 422
    assert finish(fixture, job, evidence("restore", **original)).json()["state"] == "verified"


def test_inventory_limits_and_unique_interface_identity():
    with pytest.raises(ValueError): Inventory.model_validate({**inventory(), "network_metric": {"version": 1, "interfaces": [row(), row()]}})
    with pytest.raises(ValueError): Inventory.model_validate({**inventory(), "network_metric": {"version": 1, "interfaces": [row()] * 17}})
    with pytest.raises(ValueError): Plan.model_validate({"request_id": REQUEST, "operations": [SET, RESTORE], "network_metric": intent()})


def test_builder_cannot_silently_omit_metric_binding_from_an_otherwise_valid_zip(fixture, monkeypatch):
    ready(fixture)
    original = service._run_builder

    def legacy_builder(root, arguments):
        result = original(root, arguments)
        if "path" not in result:
            return result
        path = root / result["path"]
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        manifest.pop("network_metric")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            archive.writestr("fixture.txt", "inert legacy builder")
        result["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        catalog = root / "secrets/maintenance/catalog.json"
        saved = json.loads(catalog.read_text(encoding="utf-8"))
        saved["packages"][-1]["sha256"] = result["sha256"]
        catalog.write_text(json.dumps(saved), encoding="utf-8")
        return result

    monkeypatch.setattr(service, "_run_builder", legacy_builder)
    result = prepare(fixture)
    assert result.status_code == 503
    assert store.state(DEVICE)["job"] is None


def test_persistent_raw_default_survives_poll_serialization_plan_and_saved_snapshot(fixture):
    default = {"automatic": None, "metric": None}
    ready(fixture, row(persistent=default))
    saved = call(fixture["operator"], "GET", BASE).json()["network_metric"]["interfaces"][0]
    assert saved["persistent"] == default
    assert saved["active"] == {"automatic": "Enabled", "metric": 25}
    assert prepare(fixture).json()["network_metric_snapshot"]["persistent"] == default


@pytest.mark.parametrize("which_store, value", [("active", {"automatic": None, "metric": None}),
                                        ("persistent", {"automatic": None, "metric": 25}),
                                        ("persistent", {"automatic": "Enabled", "metric": None}),
                                        ("persistent", {"automatic": "Disabled", "metric": None}),
                                        ("persistent", {})])
def test_partial_nulls_or_unknown_active_state_are_never_guessed(fixture, which_store, value):
    fixture["ready"]()
    payload = new_inventory(fixture, row(**{which_store: value}))
    result = fixture["private"]("poll", fixture["identity"](claim=CLAIM, inventory=payload))
    assert result.status_code == 422
    assert "network_metric" not in store.context(DEVICE)["inventory"]


@pytest.mark.parametrize("persistent", [{"automatic": None, "metric": None}, {"automatic": "Enabled", "metric": 1},
                                        {"automatic": "Enabled", "metric": 4294967295}])
def test_restore_default_accepts_observed_default_or_materialized_automatic_mode(fixture, persistent):
    original = {"active": {"automatic": "Enabled", "metric": 15}, "persistent": {"automatic": None, "metric": None}}
    selected = row(active={"automatic": "Disabled", "metric": 1}, persistent={"automatic": "Disabled", "metric": 1},
                   change_id=CHANGE, original=original)
    _, job = lease(fixture, selected, RESTORE, intent(change_id=CHANGE))
    value = evidence("restore", active={"automatic": "Enabled", "metric": 15}, persistent=persistent)
    result = finish(fixture, job, value)
    assert result.is_success and result.json()["state"] == "verified", result.text
    assert store.state(DEVICE)["job"]["receipts"][0]["evidence"]["network_metric"]["persistent"] == persistent


def test_default_does_not_prove_set_or_restore_to_manual(fixture):
    original = {"active": {"automatic": "Enabled", "metric": 15}, "persistent": {"automatic": None, "metric": None}}
    _, job = lease(fixture, row(change_id=CHANGE, original=original), RESTORE, intent(change_id=CHANGE))
    assert finish(fixture, job, evidence("restore", active=original["active"], persistent={"automatic": "Disabled", "metric": 15})).status_code == 422


def test_successful_set_requires_explicit_disabled_one_in_both_stores(fixture):
    _, job = lease(fixture, row(persistent={"automatic": None, "metric": None}))
    assert finish(fixture, job, evidence(persistent={"automatic": None, "metric": None})).status_code == 422
    assert finish(fixture, job, evidence()).json()["state"] == "verified"
