import asyncio
import logging
import urllib.parse
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Any, Dict, List, Optional
from backend.config import settings
from backend.memory.metrics import get_metrics_summary
from backend.memory.db import db_helper
from backend.middleware.admin_auth import require_admin_token
from backend.models.catalog import list_providers, validate_provider_credentials
from backend.models.router import model_router
from backend.search.quota import serper_quota
from backend.sandbox.code_runner import get_sandbox_status
from backend.mcp_client.manager import mcp_manager

logger = logging.getLogger("zauq.admin")

_admin_dep = Depends(require_admin_token)

router = APIRouter(
    prefix="/api/admin",
    tags=["Admin & Privacy"],
    dependencies=[_admin_dep],
)

@router.get("/config")
async def get_admin_config(guild_id: str = Query(..., max_length=30)):
    """Returns guild configuration including admin_role_id and default models."""
    if not guild_id or guild_id == "dm":
        return {}
    config = await db_helper.get_guild_config(guild_id)
    return config or {}

class SetRoleRequest(BaseModel):
    guild_id: str
    role_id: Optional[str] = None

@router.post("/set_role")
async def set_admin_role(req: SetRoleRequest):
    """Sets or clears the designated admin/staff role for Zauq management."""
    if not req.guild_id or req.guild_id == "dm":
        raise HTTPException(status_code=400, detail="Valid guild_id is required.")
    res = await db_helper.upsert_guild_config(
        guild_id=req.guild_id,
        admin_role_id=req.role_id,
        clear_admin_role=(req.role_id is None),
    )
    return {"status": "success", "guild_id": req.guild_id, "admin_role_id": req.role_id, "data": res}

@router.get("/metrics")
async def get_metrics(guild_id: Optional[str] = Query(None, max_length=30)):
    try:
        summary = await get_metrics_summary(guild_id)
        return summary
    except Exception as e:
        raise HTTPException(status_code=500, detail="Metrics unavailable. Please try again.")

@router.delete("/purge_user_data")
async def purge_user_data(user_id: str = Query(..., max_length=30)):
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required.")

    if not db_helper.supabase:
        return {"status": "success", "message": "No database attached. Nothing to delete."}

    try:
        res = await asyncio.to_thread(
            lambda: db_helper.supabase.table("user_memories").delete().eq("user_id", user_id).execute()
        )
        count = len(res.data) if res.data else 0
        return {
            "status": "success",
            "user_id": user_id,
            "deleted_memories_count": count
        }
    except Exception as e:
        logger.error(f"Purge error for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to purge user data. Please try again.")

@router.get("/memory_stats")
async def memory_stats(guild_id: Optional[str] = Query(None, max_length=30)):
    """Returns count of user memories and server lore entries, optionally filtered by guild."""
    if not db_helper.supabase:
        return {"user_memories": 0, "server_lore": 0, "source": "no_db"}

    try:
        mem_query = lambda: db_helper.supabase.table("user_memories").select("memory_id", count="exact", head=True).execute()
        lore_query_builder = db_helper.supabase.table("server_lore").select("lore_id", count="exact", head=True)
        if guild_id:
            lore_query_builder = lore_query_builder.eq("guild_id", guild_id)
        lore_query = lambda: lore_query_builder.execute()

        mem_res = await asyncio.to_thread(mem_query)
        lore_res = await asyncio.to_thread(lore_query)

        return {
            "user_memories": mem_res.count if mem_res.count is not None else len(mem_res.data or []),
            "server_lore": lore_res.count if lore_res.count is not None else len(lore_res.data or []),
            "source": "supabase"
        }
    except Exception as e:
        logger.warning(f"Could not fetch memory stats: {e}")
        return {"user_memories": 0, "server_lore": 0, "source": "error", "detail": "Operation failed."}

@router.get("/active_channels")
async def active_channels(guild_id: Optional[str] = Query(None, max_length=30)):
    """Returns channels that have configured profiles."""
    if not db_helper.supabase:
        return {"channels": [], "source": "no_db"}

    try:
        import asyncio
        query_builder = db_helper.supabase.table("channel_profiles").select("*")
        if guild_id:
            query_builder = query_builder.eq("guild_id", guild_id)
        query = lambda: query_builder.limit(50).execute()

        res = await asyncio.to_thread(query)
        return {
            "channels": res.data or [],
            "count": len(res.data or []),
            "source": "supabase"
        }
    except Exception as e:
        logger.warning(f"Could not fetch active channels: {e}")
        return {"channels": [], "source": "error", "detail": "Operation failed."}

@router.get("/xp_leaderboard")
async def xp_leaderboard(guild_id: Optional[str] = Query(None, max_length=30), limit: int = Query(default=10, ge=1, le=100)):
    """Returns server-wide XP leaderboard."""
    if not db_helper.supabase:
        return {"leaderboard": [], "source": "no_db"}

    try:
        import asyncio
        query_builder = db_helper.supabase.table("user_stats").select("*").order("xp", desc=True).limit(limit)
        if guild_id:
            query_builder = query_builder.eq("guild_id", guild_id)
        query = lambda: query_builder.execute()

        res = await asyncio.to_thread(query)
        return {
            "leaderboard": res.data or [],
            "count": len(res.data or []),
            "source": "supabase"
        }
    except Exception as e:
        logger.warning(f"Could not fetch XP leaderboard: {e}")
        return {"leaderboard": [], "source": "error", "detail": "Operation failed."}


async def _probe_supabase_migrations() -> tuple[bool, List[str]]:
    """Read-only check for pending v4 migrations (004, 005, 007)."""
    if not db_helper.supabase:
        return False, []
    pending: List[str] = []

    async def _check(fn, migration_name: str) -> None:
        try:
            await asyncio.to_thread(fn)
        except Exception:
            if migration_name not in pending:
                pending.append(migration_name)

    await _check(
        lambda: db_helper.supabase.table("guild_configs").select("guild_id,agent_runtime_enabled,mcp_enabled").limit(1).execute(),
        "004_v4_rollout.sql",
    )
    await _check(
        lambda: db_helper.supabase.table("channel_profiles").select("channel_id,agent_runtime_enabled,mcp_enabled").limit(1).execute(),
        "004_v4_rollout.sql",
    )
    await _check(
        lambda: db_helper.supabase.table("request_logs").select("log_id,tool_steps,provider_usage,status").limit(1).execute(),
        "005_v4_metrics.sql",
    )
    await _check(
        lambda: db_helper.supabase.rpc("v4_metrics_summary", {"requested_guild": None}).execute(),
        "005_v4_metrics.sql",
    )
    await _check(
        lambda: db_helper.supabase.table("model_selection").select("channel_id,endpoint_url").limit(1).execute(),
        "007_v4_tier3_endpoints.sql",
    )
    await _check(
        lambda: db_helper.supabase.table("guild_configs").select("guild_id,default_endpoint_url").limit(1).execute(),
        "007_v4_tier3_endpoints.sql",
    )
    await _check(
        lambda: db_helper.supabase.table("scheduled_reminders").select("reminder_id,delivering").limit(1).execute(),
        "008_v4_reconcile_schema.sql",
    )
    return True, pending


@router.get("/health")
async def admin_health(
    channel_id: Optional[str] = Query(None, max_length=30),
    guild_id: Optional[str] = Query(None, max_length=30),
) -> Dict[str, Any]:
    """Comprehensive non-sensitive operator diagnostics."""
    providers_map: Dict[str, bool] = {}
    ep_url, ep_scope = await db_helper.resolve_tier3_endpoint(channel_id, guild_id)
    for spec in list_providers():
        ok, _ = validate_provider_credentials(
            spec.id,
            endpoint_url=ep_url if spec.id == "kaggle" else None,
        )
        providers_map[spec.id] = ok

    db_connected, pending_migrations = await _probe_supabase_migrations()
    sandbox_info = await get_sandbox_status()
    mcp_info = mcp_manager.get_status()
    mcp_servers = mcp_info.get("servers", [])

    tier3_info: Dict[str, Any] = {
        "configured": bool(ep_url),
        "scope": ep_scope,
        "host": (urllib.parse.urlsplit(ep_url).hostname or "").lower() if ep_url else None,
        "online": None,
        "detected_model": None,
    }
    if ep_url:
        try:
            kclient = model_router._get_kaggle_client(tunnel_url=ep_url)
            is_online, detected_model, probe_err = await kclient.probe(force=False)
            tier3_info["online"] = is_online
            tier3_info["detected_model"] = detected_model
            if probe_err and not is_online:
                tier3_info["error"] = probe_err
        except Exception as exc:
            tier3_info["online"] = False
            tier3_info["error"] = f"Probe failed ({type(exc).__name__})"

    return {
        "status": "ok",
        "providers_configured": providers_map,
        "search": {
            "provider": settings.WEB_SEARCH_PROVIDER,
            "auto_search_mode": settings.AUTO_SEARCH_MODE,
            "serper_configured": bool(settings.SERPER_API_KEY),
            "native_arxiv_enabled": settings.SEARCH_ENABLE_NATIVE_ARXIV,
            "serper_quota": serper_quota.snapshot(),
        },
        "database": {
            "connected": db_connected,
            "pending_migrations": pending_migrations,
        },
        "sandbox": {
            "status": sandbox_info.get("status"),
            "docker_available": bool(sandbox_info.get("docker_available")),
            "isolated_runner": bool(sandbox_info.get("isolated_runner", False)),
        },
        "mcp": {
            "master_enabled": settings.MCP_ENABLED,
            "servers_connected": len([s for s in mcp_servers if s.get("connected")]),
            "servers_total": len(mcp_servers),
        },
        "tier3": tier3_info,
        "auxiliary_model": (
            settings.AUXILIARY_MODEL or settings.GEMINI_FALLBACK_MODEL or settings.GEMINI_DEFAULT_MODEL
        ),
    }
