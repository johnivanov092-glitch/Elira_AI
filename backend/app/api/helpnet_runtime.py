"""Compose isolated Helpnet listeners from the canonical API and services.

The private process entry point supplies its data/settings paths before calling
these factories. No operator kit or workspace artifact is needed to import them.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import FileResponse, RedirectResponse, Response

CONTROL_PORT = 8742


def operator_app(ui_dir: str | Path) -> FastAPI:
    from app.api.routes.registry import ALL_ROUTERS
    from app.application.it_ops import helpnet_disconnect, helpnet_watch
    from app.core.config import DATA_DIR
    from app.infrastructure.it_ops import operator_code, support

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(support.recover_agent_runs)
        if await asyncio.to_thread(support.has_active_watches):
            helpnet_watch.start_worker()
        helpnet_disconnect.start_worker(directory_sync=True)
        try:
            yield
        finally:
            helpnet_watch.stop_worker()
            helpnet_disconnect.stop_worker()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # Taken when the operator process builds its app: the code it is about to serve. Only the operator
    # sets it, so the shared /api/helpnet/runtime routes answer here and 404 in desktop Elira.
    app.state.helpnet_operator_code = operator_code.OperatorCode(DATA_DIR)
    allowed_hosts = {f"127.0.0.1:{CONTROL_PORT}", f"localhost:{CONTROL_PORT}"}
    # Only the same-origin web UI and Tauri's bundled Windows origin may call it.
    allowed_origins = {"http://" + host for host in allowed_hosts} | {"http://tauri.localhost"}
    app.add_middleware(
        CORSMiddleware, allow_origins=sorted(allowed_origins),
        allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type"], expose_headers=["X-Run-Id"], allow_credentials=False,
    )

    @app.middleware("http")
    async def local_browser_only(request, call_next):
        host = request.headers.get("host", "").lower()
        origin = request.headers.get("origin")
        if not request.client or request.client.host != "127.0.0.1" or host not in allowed_hosts:
            return Response(status_code=403)
        if origin and origin not in allowed_origins:
            return Response(status_code=403)
        return await call_next(request)

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "helpnet-operator"}

    for router in ALL_ROUTERS:
        app.include_router(router)

    @app.get("/")
    def home(request: Request):
        if request.query_params.get("view") != "helpnet":
            return RedirectResponse("/?view=helpnet")
        return FileResponse(Path(ui_dir) / "index.html")

    app.mount("/", StaticFiles(directory=ui_dir, html=True))
    return app


def receipt_app() -> FastAPI:
    from app.api import helpnet_registration
    from app.infrastructure.it_ops import support

    # Each listener/test gets its own middleware stack and readiness flag. Reuse
    # the existing receipt routes and envelope guard rather than mutating the
    # registration module's compatibility app or duplicating its protocol.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(helpnet_registration.app.router)
    app.middleware("http")(helpnet_registration.direct_receipts_only)

    @app.middleware("http")
    async def admitted_peer_only(request, call_next):
        if request.url.path == "/health" or request.url.path.startswith("/maintenance/"):
            # The separate maintenance credential/source/lifecycle guard applies in its own routes.
            return await call_next(request)
        if not request.client or not support.registration_source_allowed(
            request.client.host, retirement=request.url.path == "/retire",
        ):
            return Response(status_code=403)
        return await call_next(request)

    app.state.helpnet_dynamic_sources = True
    return app
