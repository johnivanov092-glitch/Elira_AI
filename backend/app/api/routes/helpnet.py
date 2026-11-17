"""Operator API. The device callback runs in a separate, registration-only ASGI app."""
from __future__ import annotations

import ipaddress
from typing import Annotated
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from app.infrastructure.it_ops import support
from app.application.it_ops import support_chat
from app.application.it_ops.helpnet_disconnect import disconnect
from app.application.it_ops import helpnet_diagnostics
from app.application.it_ops import helpnet_watch
from app.application.it_ops import helpnet_agent
from app.application.it_ops import helpnet_operator

router = APIRouter(prefix="/api/helpnet", tags=["helpnet"])
DeviceId = Annotated[str, Field(pattern=r"^client-[a-f0-9]{24}$")]
FolderId = Annotated[str, Field(pattern=r"^folder-[a-f0-9]{32}$")]


def _metadata_text(value):
    if isinstance(value, str):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Название не должно содержать управляющие знаки.")
        return value.strip()
    return value


MetadataText = Annotated[str, BeforeValidator(_metadata_text)]


@router.get("/enrollment/status")
def enrollment_status(device: DeviceId | None = None):
    from app.application.it_ops import helpnet_enrollment
    return helpnet_enrollment.status(device)


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device: DeviceId
    label: str = Field(min_length=1, max_length=80)
    address: str
    grant_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("address")
    @classmethod
    def enrollment_address(cls, value: str) -> str:
        ip = ipaddress.IPv4Address(value)
        if not ipaddress.IPv4Address("10.203.77.130") <= ip <= ipaddress.IPv4Address("10.203.77.223"):
            raise ValueError("Адрес вне диапазона клиентских ПК Helpnet.")
        return str(ip)


class Folder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    company: MetadataText = Field(max_length=120)


class SupportFolderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: MetadataText = Field(min_length=1, max_length=120)
    parent_id: FolderId | None = None


class SupportFolderPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: MetadataText | None = Field(default=None, min_length=1, max_length=120)
    parent_id: FolderId | None = None

    @field_validator("name")
    @classmethod
    def provided_name(cls, value):
        if value is None:
            raise ValueError("Название папки не может быть null.")
        return value


class DeviceDisplayName(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: MetadataText = Field(max_length=120)


class DeviceFolder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder_id: FolderId | None


class HostnameAcknowledgement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)


class Question(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    request_id: str = Field(pattern=r"^(?:[a-f0-9]{32}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})$")


class PackageIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    target_family: Literal["workstation", "server"]
    new_generation: bool = Field(default=False, strict=True)


class NewPackageIssue(PackageIssue):
    name: MetadataText = Field(min_length=1, max_length=64)


class Watch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes: int = Field(ge=1, le=240)
    service: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_.-]{1,80}$")
    start_once: bool = False
    profile: Literal["legacy", "apps", "system", "service"] | None = None
    applications: list[str] | None = Field(default=None, max_length=8)


class EventsSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: Literal["legacy", "apps", "system"] = "legacy"
    applications: list[str] | None = Field(default=None, max_length=8)


def checked(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except support.Rejected as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/grants")
def issue(body: Grant):
    checked(support.issue, body.device, body.label, body.address, body.grant_hash)
    return {"ok": True}


@router.get("/devices")
def devices():
    return checked(support.devices)


@router.get("/folders")
def folders():
    return checked(support.folders)


@router.post("/folders", status_code=201)
def create_folder(body: SupportFolderCreate):
    return checked(support.create_folder, body.name, body.parent_id)


@router.patch("/folders/{folder_id}")
def update_folder(folder_id: FolderId, body: SupportFolderPatch):
    return checked(support.update_folder, folder_id, **body.model_dump(exclude_unset=True))


@router.delete("/folders/{folder_id}")
def delete_folder(folder_id: FolderId):
    checked(support.delete_folder, folder_id)
    return {"ok": True}


@router.put("/devices/{device}/name")
def rename_device(device: DeviceId, body: DeviceDisplayName):
    checked(support.rename, device, body.display_name)
    from app.application.it_ops import helpnet_directory
    return {"ok": True, "catalog_sync": helpnet_directory.status()}


@router.put("/devices/{device}/folder")
def move_device(device: DeviceId, body: DeviceFolder):
    checked(support.move_folder, device, body.folder_id)
    return {"ok": True}


@router.put("/devices/{device}/hostname/ack")
def acknowledge_hostname(device: DeviceId, body: HostnameAcknowledgement):
    checked(support.acknowledge_hostname, device, body.revision)
    return {"ok": True}


@router.get("/alerts")
def alerts():
    return {"unread":support.unread_alerts()}


@router.put("/devices/{device}/seen/{last_id}")
def seen(device: DeviceId, last_id: int):
    checked(support.mark_read, device, last_id)
    return {"ok":True}


@router.get("/devices/{device}/events")
def events(device: DeviceId):
    return checked(support.history, device)


@router.get("/devices/{device}/transcript")
def transcript(device: DeviceId):
    return checked(helpnet_agent.transcript, device)


@router.get("/devices/{device}/files")
def device_files(device: DeviceId):
    return checked(helpnet_operator.files, device)


@router.get("/devices/{device}/files/{file_id}")
def device_file(device: DeviceId, file_id: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]):
    path = checked(helpnet_operator.file_path, device, file_id)
    return FileResponse(path, filename=path.name, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/factory/packages", status_code=202)
def issue_new_package(body: NewPackageIssue):
    return checked(helpnet_operator.issue_package, body.request_id, body.name, body.target_family, body.new_generation)


@router.post("/devices/{device}/package", status_code=202)
def issue_device_package(device: DeviceId, body: PackageIssue):
    return checked(helpnet_operator.issue_package, body.request_id, None, body.target_family, body.new_generation, device=device)


@router.get("/factory/packages/{request_id}")
def package_status(request_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]):
    return checked(helpnet_operator.package_status, request_id)


@router.post("/factory/packages/{request_id}/recover")
def package_recover(request_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]):
    return checked(helpnet_operator.recover_package, request_id)


@router.get("/factory/packages/{request_id}/download")
def package_download(request_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]):
    path = checked(helpnet_operator.package_file, request_id)
    return FileResponse(path, filename=path.name, media_type="application/zip",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.put("/devices/{device}/company")
def move(device: DeviceId, body: Folder):
    checked(support.move, device, body.company.strip())
    return {"ok": True}


@router.delete("/devices/{device}")
def revoke(device: DeviceId):
    checked(support.revoke, device)
    helpnet_agent.cancel_device(device)
    helpnet_diagnostics.cancel(device)
    return {"ok": True}


@router.post("/devices/{device}/messages")
def message(device: DeviceId, body: Question):
    try:
        if checked(support_chat._explicit_action, body.text):
            answer = checked(support_chat.reply, device, body.text, body.request_id)
        else:
            from app.api.routes.code_agent_routes import helpnet_compat_reply
            answer = helpnet_compat_reply(device, body.text, body.request_id)
    except RuntimeError as exc:
        raise HTTPException(503, "Модель Элиры недоступна. Можно повторить отправку.") from exc
    return {"answer": answer}


@router.delete("/devices/{device}/helpnet")
def revoke_helpnet(device: DeviceId):
    checked(support.revoke, device)
    helpnet_agent.cancel_device(device)
    helpnet_diagnostics.cancel(device)
    checked(disconnect, device)
    removal = checked(support.enrollment_state, device).get("vpn_removal")
    return {"vpn_revoked": removal == "confirmed", "vpn_removal": removal, "endpoint_cleanup": "unconfirmed"}


@router.post("/devices/{device}/diagnostics/{kind}")
def diagnostics(device: DeviceId, kind: Literal["snapshot", "events"], body: EventsSelection | None = None):
    if kind == "snapshot" and body is not None:
        raise HTTPException(422, "Профиль журнала не относится к снимку ПК.")
    return checked(helpnet_diagnostics.diagnose, device, kind,
                   profile=body.profile if body else "legacy", applications=body.applications if body else None)


@router.get("/devices/{device}/watch")
def watch_status(device: DeviceId):
    return checked(support.watch_state, device)


@router.get("/devices/{device}/agent")
def agent_status(device: DeviceId):
    from app.api.routes.code_agent_routes import _composer_workflow_run_id
    result = checked(helpnet_agent.status, device)
    result["workflow_root"] = _composer_workflow_run_id(result["run_id"]) if result["run_id"] else None
    return result


@router.post("/devices/{device}/watch")
def watch_start(device: DeviceId, body: Watch):
    if body.start_once and not body.service:
        raise HTTPException(422, "Для запуска требуется точное имя службы.")
    result = checked(support.start_watch, device, body.minutes, body.service, body.start_once,
                     profile=body.profile, applications=body.applications)
    helpnet_watch.start_worker()
    return result


@router.delete("/devices/{device}/watch")
def watch_stop(device: DeviceId):
    checked(support.stop_watch, device)
    helpnet_diagnostics.cancel(device)
    return {"ok": True}


@router.post("/devices/{device}/fresh")
def fresh_start(device: DeviceId):
    """Clean slate: Elira does not see the chat above this mark; the operator still does."""
    return {"ok": True, "event_id": checked(support.fresh_start, device)}
