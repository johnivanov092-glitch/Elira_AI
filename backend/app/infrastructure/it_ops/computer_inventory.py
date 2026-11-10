"""Bounded public Windows inventory. No credentials, product keys or arbitrary registry data."""
from __future__ import annotations

import ipaddress
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

COMPUTER_INVENTORY_MAX_BYTES = 196608
POLL_MAX_BYTES = 262144


def _public_text(value: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Control characters are not inventory text")
    return value


Text = Annotated[str, Field(max_length=256, strict=True), AfterValidator(_public_text)]
ShortText = Annotated[str, Field(max_length=80, strict=True), AfterValidator(_public_text)]
Timestamp = Annotated[int, Field(ge=0, le=4102444800, strict=True)]
Bytes = Annotated[int, Field(ge=0, le=1152921504606846976, strict=True)]
Count = Annotated[int, Field(ge=0, le=1000000, strict=True)]
Clock = Annotated[int, Field(ge=0, le=100000, strict=True)]
Address = Annotated[str, Field(max_length=45, strict=True), AfterValidator(lambda value: str(ipaddress.ip_address(value)))]
Mac = Annotated[str, Field(pattern=r"^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$", strict=True)]
ErrorCode = Literal["provider_missing", "access_denied", "query_failed", "timeout", "size_limit"]


class PublicRow(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SystemRow(PublicRow):
    hostname: Text | None = None
    manufacturer: Text | None = None
    model: Text | None = None
    serial: Text | None = None
    domain: Text | None = None
    domain_joined: bool | None = Field(default=None, strict=True)


class OsRow(PublicRow):
    caption: Text | None = None
    edition: ShortText | None = None
    version: ShortText | None = None
    build: ShortText | None = None
    ubr: Count | None = None
    display_version: ShortText | None = None
    architecture: ShortText | None = None
    installed_at: Timestamp | None = None
    boot_at: Timestamp | None = None
    uptime_seconds: Annotated[int, Field(ge=0, le=3155760000, strict=True)] | None = None


class CpuRow(PublicRow):
    name: Text | None = None
    manufacturer: Text | None = None
    socket: ShortText | None = None
    cores: Count | None = None
    threads: Count | None = None
    max_clock_mhz: Clock | None = None
    current_clock_mhz: Clock | None = None


class MemoryRow(PublicRow):
    installed_bytes: Bytes | None = None
    total_visible_bytes: Bytes | None = None
    available_bytes: Bytes | None = None
    used_bytes: Bytes | None = None


class MemoryModuleRow(PublicRow):
    slot: Text | None = None
    manufacturer: Text | None = None
    part_number: Text | None = None
    serial: Text | None = None
    type: ShortText | None = None
    speed_mhz: Clock | None = None
    configured_speed_mhz: Clock | None = None
    capacity_bytes: Bytes | None = None


class BaseboardRow(PublicRow):
    manufacturer: Text | None = None
    product: Text | None = None
    version: Text | None = None
    serial: Text | None = None


class BiosRow(PublicRow):
    manufacturer: Text | None = None
    version: Text | None = None
    serial: Text | None = None
    released_at: Timestamp | None = None


class GpuRow(PublicRow):
    name: Text | None = None
    processor: Text | None = None
    driver_version: ShortText | None = None
    memory_bytes: Bytes | None = None
    status: ShortText | None = None


class PhysicalDiskRow(PublicRow):
    index: Count | None = None
    model: Text | None = None
    serial: Text | None = None
    media_type: ShortText | None = None
    bus: ShortText | None = None
    size_bytes: Bytes | None = None
    status: ShortText | None = None


class VolumeRow(PublicRow):
    name: Text | None = None
    mount: Text | None = None
    label: Text | None = None
    filesystem: ShortText | None = None
    capacity_bytes: Bytes | None = None
    used_bytes: Bytes | None = None
    free_bytes: Bytes | None = None
    status: ShortText | None = None


class AdapterRow(PublicRow):
    name: Text | None = None
    description: Text | None = None
    mac: Mac | None = None
    addresses: list[Address] = Field(default_factory=list, max_length=32)
    link_speed_bps: Annotated[int, Field(ge=0, le=10000000000000, strict=True)] | None = None
    status: ShortText | None = None


class SoftwareRow(PublicRow):
    name: Text | None = None
    version: Text | None = None
    publisher: Text | None = None
    install_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", strict=True)] | None = None
    architecture: Literal["x86", "x64", "arm64", "unknown"] | None = None


class UpdateRow(PublicRow):
    hotfix_id: ShortText | None = None
    description: Text | None = None
    installed_at: Timestamp | None = None


class AntivirusRow(PublicRow):
    name: Text | None = None
    enabled: bool | None = Field(default=None, strict=True)
    up_to_date: bool | None = Field(default=None, strict=True)
    provider_state: Count | None = None


class FirewallRow(PublicRow):
    profile: ShortText | None = None
    enabled: bool | None = Field(default=None, strict=True)
    default_inbound: ShortText | None = None
    default_outbound: ShortText | None = None


class BitlockerRow(PublicRow):
    mount: Text | None = None
    protection_status: ShortText | None = None
    volume_status: ShortText | None = None
    encryption_percentage: Annotated[int, Field(ge=0, le=100, strict=True)] | None = None


Row = TypeVar("Row", bound=PublicRow)


class Section(PublicRow, Generic[Row]):
    status: Literal["available", "partial", "unavailable"]
    collected_at: Timestamp
    error_code: ErrorCode | None = None
    truncated: bool = Field(strict=True)
    total_count: Count | None = None
    rows: list[Row]

    @model_validator(mode="after")
    def honest_availability(self):
        if self.status == "unavailable":
            if self.rows or self.total_count is not None or self.error_code is None or self.truncated:
                raise ValueError("Unavailable inventory must not assert a count or values")
        elif self.total_count is None or self.total_count < len(self.rows):
            raise ValueError("Known inventory requires the observed count")
        elif self.status == "available" and (self.error_code is not None or self.truncated or self.total_count != len(self.rows)):
            raise ValueError("Available inventory must be complete")
        elif not self.truncated and self.total_count != len(self.rows):
            raise ValueError("An omitted row must be marked truncated")
        return self


class ComputerSections(PublicRow):
    system: Section[SystemRow]
    os: Section[OsRow]
    cpu: Section[CpuRow]
    memory: Section[MemoryRow]
    memory_modules: Section[MemoryModuleRow]
    baseboard: Section[BaseboardRow]
    bios: Section[BiosRow]
    gpu: Section[GpuRow]
    physical_disks: Section[PhysicalDiskRow]
    volumes: Section[VolumeRow]
    adapters: Section[AdapterRow]
    software: Section[SoftwareRow]
    updates: Section[UpdateRow]
    antivirus: Section[AntivirusRow]
    firewall: Section[FirewallRow]
    bitlocker: Section[BitlockerRow]

    @model_validator(mode="after")
    def bounded_rows(self):
        limits = {"system": 1, "os": 1, "cpu": 32, "memory": 1, "memory_modules": 128,
                  "baseboard": 8, "bios": 8, "gpu": 32, "physical_disks": 128, "volumes": 128,
                  "adapters": 64, "software": 512, "updates": 128, "antivirus": 16, "firewall": 8, "bitlocker": 128}
        for name, limit in limits.items():
            if len(getattr(self, name).rows) > limit:
                raise ValueError("Inventory section row limit exceeded")
        return self


class ComputerInventory(PublicRow):
    version: int = Field(ge=1, le=1, strict=True)
    collected_at: Timestamp
    sections: ComputerSections

    @model_validator(mode="after")
    def bounded_snapshot(self):
        if any(section.collected_at > self.collected_at for section in self.sections.__dict__.values()):
            raise ValueError("Section timestamp cannot follow the completed snapshot")
        if len(self.model_dump_json().encode("utf-8")) > COMPUTER_INVENTORY_MAX_BYTES:
            raise ValueError("Computer inventory size limit exceeded")
        return self
