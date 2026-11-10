"""Operator-only saved fleet projection and explicit maintenance windows."""
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import Field

from app.api.routes.helpnet import checked
from app.api.routes.helpnet_maintenance import SanitizedRoute, StrictBody
from app.application.it_ops import helpnet_fleet as fleet


router = APIRouter(prefix="/api/helpnet/fleet", tags=["helpnet-fleet"], route_class=SanitizedRoute)
Scope = Literal["device", "company"]


class Window(StrictBody):
    scope: Scope
    id: str | None = Field(default=None, max_length=64, strict=True)
    minutes: int = Field(ge=1, le=1440, strict=True)
    reason: str = Field(default="", max_length=160, strict=True)


@router.get("")
def projection():
    return checked(fleet.project)


@router.put("/windows")
def set_window(body: Window):
    return checked(fleet.set_window, body.scope, body.id, body.minutes, body.reason)


@router.delete("/windows")
def clear_window(scope: Scope, id: Annotated[str | None, Query(max_length=64)] = None):
    return checked(fleet.clear_window, scope, id)
