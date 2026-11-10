"""Operator-only update catalogue and deliberate stage transitions."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter
from pydantic import Field

from app.api.routes.helpnet import DeviceId, checked
from app.api.routes.helpnet_maintenance import Hash, RequestId, SanitizedRoute, StrictBody
from app.application.it_ops import helpnet_updates as updates

RolloutId = Annotated[str, Field(pattern=r"^rollout-[a-f0-9]{32}$", strict=True)]
FolderId = Annotated[str, Field(pattern=r"^folder-[a-f0-9]{32}$", strict=True)]
router = APIRouter(prefix="/api/helpnet/updates", tags=["helpnet-updates"], route_class=SanitizedRoute)


class Create(StrictBody):
    request_id: RequestId
    source_sha256: Hash
    lab_device: DeviceId
    pilot_device: DeviceId | None = None
    company_id: FolderId | None = None
    group_devices: list[DeviceId] = Field(default_factory=list, max_length=100)
    operations: list[Literal["module.update", "branding.repair"]] = Field(min_length=1, max_length=2)


class Step(StrictBody):
    index: int = Field(strict=True, ge=0, le=203)


class Apply(Step):
    plan_sha: Hash


class Stop(StrictBody):
    pass


@router.get("")
def overview():
    return checked(updates.overview)


@router.post("/rollouts", status_code=201)
def create(body: Create):
    return checked(updates.create, body.model_dump())


@router.get("/rollouts/{identifier}")
def get(identifier: RolloutId):
    return checked(updates.get, identifier)


@router.post("/rollouts/{identifier}/prepare")
def prepare(identifier: RolloutId, body: Step):
    return checked(updates.prepare, identifier, body.index)


@router.post("/rollouts/{identifier}/apply")
def apply(identifier: RolloutId, body: Apply):
    return checked(updates.apply, identifier, body.index, body.plan_sha)


@router.post("/rollouts/{identifier}/advance")
def advance(identifier: RolloutId, body: Step):
    return checked(updates.advance, identifier, body.index)


@router.post("/rollouts/{identifier}/stop")
def stop(identifier: RolloutId, body: Stop):
    return checked(updates.stop, identifier)
