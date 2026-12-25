from __future__ import annotations
from typing import Any, Optional
from fastapi import APIRouter, Query
from backend.mcp_client.manager import mcp_manager
from backend.mcp_client.models import MCPHealthResponse

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


@router.get("/status", response_model=MCPHealthResponse)
async def get_mcp_status(guild_id: Optional[str] = Query(None, max_length=30)) -> dict[str, Any]:
    """Return health and connection status for configured MCP servers.

    When guild_id is supplied, filters to servers visible to that guild.
    Never reveals secrets or endpoints.
    """
    return mcp_manager.get_status(guild_id=guild_id)
