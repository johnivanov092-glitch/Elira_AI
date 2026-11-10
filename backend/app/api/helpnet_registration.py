"""Private VPN listener. Run directly with TLS and --no-proxy-headers (see Helpnet runbook)."""
import re
import base64

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.responses import Response

from app.api.routes.helpnet import DeviceId, checked
from app.api.routes.helpnet_maintenance import private_router as maintenance_router
from app.infrastructure.it_ops import support

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(maintenance_router)


@app.middleware("http")
async def direct_receipts_only(request, call_next):
    if request.url.path in ("/register", "/retire") and request.method == "POST":
        if any(name in request.headers for name in ("forwarded", "x-forwarded-for", "x-forwarded-proto", "transfer-encoding")):
            return Response(status_code=400)
        size = request.headers.get("content-length", "")
        if not size or not size.isascii() or not size.isdecimal() or len(size) > 4 or int(size) > 2048:
            return Response(status_code=413)
    return await call_next(request)


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device: DeviceId
    installation: str = Field(pattern=r"^[a-f0-9]{32}$")
    hostname: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
    host_key: str | None = Field(default=None, max_length=128)

    @field_validator("host_key")
    @classmethod
    def ed25519_key(cls, value):
        if value is None:
            return value
        match = re.fullmatch(r"ssh-ed25519 ([A-Za-z0-9+/=]+)", value)
        if not match:
            raise ValueError("Invalid host key")
        raw = base64.b64decode(match[1], validate=True)
        if len(raw) != 51 or not raw.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"):
            raise ValueError("Invalid host key")
        return value


class RetireReceipt(Receipt):
    scope: str = Field(default="registration", pattern=r"^(registration|all)$")


@app.get("/health")
def health(request: Request):
    if (request.url.scheme != "https" or not request.client
            or request.client.host not in {"127.0.0.1", "10.203.77.2"}):
        raise HTTPException(403, "Проверка доступна оператору по TLS.")
    return {"status": "ok", "protocol": 1, "maintenance_protocol": 1,
            "dynamic_sources": getattr(request.app.state, "helpnet_dynamic_sources", False) is True}


def credential(request, authorization):
    if request.url.scheme != "https" or not request.client:
        raise HTTPException(403, "Требуется прямое TLS-соединение через VPN.")
    token = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", authorization)
    if not token:
        raise HTTPException(403, "Регистрация отклонена.")
    return token[1], request.client.host


@app.post("/register")
def register(body: Receipt, request: Request, authorization: str = Header(default="")):
    checked(support.register, body.device, *credential(request, authorization), body.installation, body.hostname, body.host_key)
    return {"registered": True, "device": body.device}


@app.post("/retire")
def retire(body: RetireReceipt, request: Request, authorization: str = Header(default="")):
    try:
        support.retire(body.device, *credential(request, authorization), body.installation, full=body.scope == "all")
    except support.Rejected as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    state = checked(support.enrollment_state, body.device)
    return {"revoked": True, "device": body.device,
            **({"vpn_removal": state["vpn_removal"]} if body.scope == "all" else {})}
