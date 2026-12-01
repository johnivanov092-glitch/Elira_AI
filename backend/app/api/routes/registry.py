from __future__ import annotations

from app.api.routes.advanced_routes import router as advanced_router
from app.api.routes.chat_agent import router as chat_agent_router
from app.api.routes.code_agent_routes import router as code_agent_router
from app.api.routes.drift import router as drift_router
from app.api.routes.elira_state import router as elira_state_router
from app.api.routes.event_bus_routes import router as event_bus_router
from app.api.routes.helpnet import router as helpnet_router
from app.api.routes.helpnet_maintenance import router as helpnet_maintenance_router
from app.api.routes.helpnet_fleet import router as helpnet_fleet_router
from app.api.routes.helpnet_updates import router as helpnet_updates_router
from app.api.routes.helpnet_operator_code import router as helpnet_operator_code_router
from app.api.routes.library_sqlite import router as library_sqlite_router
from app.api.routes.media_routes import router as media_router
from app.api.routes.mcp_routes import router as mcp_router
from app.api.routes.models import router as models_router
from app.api.routes.persona import router as persona_router
from app.api.routes.skills_routes import router as skills_router
from app.api.routes.telegram_routes import router as telegram_router
from app.api.routes.terminal_routes import router as terminal_router
from app.api.routes.voice_routes import router as voice_router
from app.api.routes.workflow_routes import router as workflow_router

ALL_ROUTERS = (
    elira_state_router,
    chat_agent_router,
    models_router,
    persona_router,
    library_sqlite_router,
    media_router,
    mcp_router,
    advanced_router,
    skills_router,
    event_bus_router,
    helpnet_router,
    helpnet_maintenance_router,
    helpnet_fleet_router,
    helpnet_updates_router,
    helpnet_operator_code_router,
    workflow_router,
    voice_router,
    telegram_router,
    code_agent_router,
    drift_router,
    terminal_router,
)

__all__ = ["ALL_ROUTERS"]
