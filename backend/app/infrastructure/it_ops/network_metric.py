"""Typed public metric snapshots and one fixed, device-bound SYSTEM intention."""
from __future__ import annotations

import ipaddress
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.infrastructure.it_ops import support

METRIC_OPERATIONS = ("network.metric.set", "network.metric.restore")
GUID = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", strict=True)]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$", strict=True)]
ChangeId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$", strict=True)]


def _unicast(value: str) -> str:
    address = ipaddress.IPv4Address(value)
    if address.is_multicast or address.is_unspecified or address.is_loopback or address.is_reserved or int(address) >> 24 == 0:
        raise ValueError("A literal unicast LAN IPv4 address is required")
    return str(address)


IPv4 = Annotated[str, Field(max_length=15, strict=True), AfterValidator(_unicast)]


class StrictMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MetricStore(StrictMetric):
    automatic: Literal["Enabled", "Disabled"] | None
    metric: int | None = Field(ge=0, le=4294967295, strict=True)

    @model_validator(mode="after")
    def raw_default_pair(self):
        if (self.automatic is None) != (self.metric is None):
            raise ValueError("Persistent default requires both raw values to be null")
        return self

    @model_serializer(mode="wrap")
    def preserve_raw_default(self, handler):
        value = handler(self)
        if self.automatic is None:
            # Parent poll/receipt DTOs omit optional None fields. These two
            # values are actual provider facts, not missing optional metadata.
            value.update(automatic=None, metric=None)
        return value


class ActiveMetricStore(MetricStore):
    automatic: Literal["Enabled", "Disabled"]
    metric: int = Field(ge=0, le=4294967295, strict=True)


class MetricOriginal(StrictMetric):
    active: ActiveMetricStore
    persistent: MetricStore


class MetricInterface(MetricOriginal):
    interface_guid: GUID
    index: int = Field(ge=1, le=4294967295, strict=True)
    name: str = Field(min_length=1, max_length=128, strict=True)
    ipv4: list[IPv4] = Field(max_length=16)
    fingerprint: Hash
    change_id: ChangeId | None = None
    original: MetricOriginal | None = None

    @model_validator(mode="after")
    def public_state(self):
        if self.interface_guid == "00000000-0000-0000-0000-000000000000" or any(ord(char) < 32 for char in self.name):
            raise ValueError("Invalid network resource")
        if len(set(self.ipv4)) != len(self.ipv4) or (self.change_id is None) != (self.original is None):
            raise ValueError("Incomplete owned metric before-state")
        return self


class NetworkMetricInventory(StrictMetric):
    version: int = Field(ge=1, le=1, strict=True)
    interfaces: list[MetricInterface] = Field(max_length=16)

    @model_validator(mode="after")
    def unique_resources(self):
        if len({row.interface_guid for row in self.interfaces}) != len(self.interfaces):
            raise ValueError("Duplicate network resource")
        return self


class NetworkMetricIntent(StrictMetric):
    version: int = Field(ge=1, le=1, strict=True)
    interface_guid: GUID
    address_family: Literal["IPv4"]
    lan_server_ipv4: IPv4
    target_metric: int = Field(ge=1, le=1, strict=True)
    expected_fingerprint: Hash
    change_id: ChangeId | None = None


class NetworkMetricEvidence(MetricOriginal):
    interface_guid: GUID
    address_family: Literal["IPv4"]
    action: Literal["set", "restore"]
    change_id: ChangeId | None = None
    fingerprint: Hash
    status: Literal["applied", "already_applied", "already_configured_not_adopted", "restored"]

    @model_validator(mode="after")
    def owned_change(self):
        if self.status == "already_configured_not_adopted":
            valid = self.action == "set" and self.change_id is None
        else:
            valid = self.change_id is not None and (self.action == "restore") == (self.status == "restored")
        if not valid:
            raise ValueError("Metric outcome does not prove an owned change")
        return self


def intention(operations, value):
    """No metric parameters on ordinary jobs, no combined metric actions."""
    selected = [operation for operation in operations if operation in METRIC_OPERATIONS]
    if not selected:
        if value is not None:
            raise support.Rejected(422, "Параметры сетевой метрики допустимы только для отдельного сетевого действия.")
        return None
    if len(operations) != 1 or value is None:
        raise support.Rejected(422, "Сетевая метрика выполняется отдельным заданием с выбранным LAN-интерфейсом.")
    try:
        parsed = NetworkMetricIntent.model_validate(value).model_dump(exclude_none=True)
    except (ValueError, TypeError) as exc:
        raise support.Rejected(422, "Некорректные параметры сетевой метрики.") from exc
    if (operations[0] == "network.metric.restore") != (parsed.get("change_id") is not None):
        raise support.Rejected(422, "Для отмены нужен сохранённый ID изменения; применение создаёт новое изменение.")
    return parsed


def bind_snapshot(inventory, parameters, operation, source_sha):
    """Use authenticated saved facts; the client checks the live route before writing."""
    if not inventory or inventory.get("module_source_sha256") != source_sha or not all(
            operation in inventory.get("capabilities", []) for operation in METRIC_OPERATIONS):
        raise support.Rejected(409, "Сначала обновите модуль обслуживания и дождитесь свежего подтверждения исходника.")
    component = next((item for item in inventory.get("components", []) if item.get("component") == "network"), None)
    if not component or component.get("ownership") != "owned" or component.get("status") != "ok" or not component.get("fingerprint"):
        raise support.Rejected(409, "Модуль ещё не подтвердил доступные LAN-интерфейсы.")
    try:
        snapshot = NetworkMetricInventory.model_validate(inventory.get("network_metric"))
    except (ValueError, TypeError) as exc:
        raise support.Rejected(409, "Нет проверенного снимка LAN-интерфейсов.") from exc
    selected = next((row for row in snapshot.interfaces if row.interface_guid == parameters["interface_guid"]), None)
    if not selected or selected.fingerprint != parameters["expected_fingerprint"]:
        raise support.Rejected(409, "LAN-интерфейс или его состояние изменились. Обновите данные и подготовьте новый план.")
    if operation == "network.metric.restore" and selected.change_id != parameters["change_id"]:
        raise support.Rejected(409, "Сохранённое изменение этого интерфейса не подтверждено.")
    return selected.model_dump()


def verify_receipt(plan, receipt):
    if receipt["operation"] not in METRIC_OPERATIONS or receipt["status"] != "verified":
        return
    try:
        value = NetworkMetricEvidence.model_validate(receipt["evidence"].get("network_metric"))
        params = plan["network_metric"]
        restoring = receipt["operation"] == "network.metric.restore"
        if (plan.get("mode") != "pull" or value.interface_guid != params["interface_guid"]
                or value.action != ("restore" if restoring else "set")):
            raise ValueError("Metric receipt identity")
        if restoring:
            original = plan["network_metric_snapshot"]["original"]
            if value.change_id != params["change_id"] or original is None:
                raise ValueError("Metric restore ownership")
            for store in ("active", "persistent"):
                expected, actual = original[store], getattr(value, store)
                if store == "persistent" and expected["automatic"] is None and expected["metric"] is None:
                    # Restoring the documented default automatic MODE may
                    # materialize explicit Enabled. Never invent a metric.
                    valid = actual.automatic in {None, "Enabled"}
                else:
                    valid = actual.automatic == expected["automatic"] and (actual.automatic != "Disabled" or actual.metric == expected["metric"])
                if not valid:
                    raise ValueError("Metric restore postcondition")
        elif any(store.automatic != "Disabled" or store.metric != 1 for store in (value.active, value.persistent)):
            raise ValueError("Metric set postcondition")
    except (ValueError, TypeError, KeyError) as exc:
        raise support.Rejected(422, "Квитанция не подтверждает результат выбранного сетевого действия.") from exc
