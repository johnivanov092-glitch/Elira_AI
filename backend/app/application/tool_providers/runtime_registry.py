"""Canonical provider registry shared by agent and Workflow tool steps."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path

from app.application.tool_providers.base import ToolProvider
from app.application.tool_providers.builtin import BuiltinToolProvider
from app.application.tool_providers.mcp_provider import build_mcp_providers
from app.application.tool_providers.registry import ToolRegistry


def build_runtime_tool_registry(
    project_root: Path | str,
    *,
    include_builtin: bool = True,
    builtin_tool_names: Collection[str] | None = None,
    mcp_server_ids: Collection[str] | None = None,
    mcp_schema_queries: Mapping[str, str] | None = None,
) -> ToolRegistry:
    """Build the one registry over existing providers.

    ``builtin_tool_names=None`` keeps the full inventory/API view for
    compatibility. The agent passes explicit per-run built-in groups and
    integration sets, so optional schemas contribute no prompt tokens until
    requested by the model.
    """
    root = Path(project_root).expanduser().resolve()
    from app.application.it_ops.helpnet_agent import device_for_root
    device = device_for_root(root)
    if device:
        from app.application.tool_providers.helpnet import HelpnetToolProvider
        return ToolRegistry([
            HelpnetToolProvider(root, device, builtin_tool_names),
            *build_mcp_providers(mcp_server_ids, schema_queries=dict(mcp_schema_queries or {})),
        ])
    providers: list[ToolProvider] = []
    if include_builtin:
        providers.append(BuiltinToolProvider(root, builtin_tool_names))
    providers.extend(build_mcp_providers(
        mcp_server_ids,
        schema_queries=dict(mcp_schema_queries or {}),
    ))
    return ToolRegistry(providers)
