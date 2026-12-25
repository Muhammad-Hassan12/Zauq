import hashlib
import logging
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from typing import Literal, Optional
from backend.moderation.content_filter import content_filter
from backend.memory.db import db_helper
from backend.middleware.admin_auth import require_admin_token

logger = logging.getLogger("zauq.moderation.router")

router = APIRouter(prefix="/api/moderation", tags=["Moderation"])

_VALID_SEVERITIES = frozenset({"low", "medium", "high"})


class ModerationCheckRequest(BaseModel):
    guild_id: str = Field(..., min_length=1, max_length=30)
    channel_id: str = Field(..., min_length=1, max_length=30)
    user_id: str = Field(..., min_length=1, max_length=30)
    message_content: str = Field(..., max_length=4000)


class ModerationSettingsRequest(BaseModel):
    guild_id: str = Field(..., min_length=1, max_length=30)
    enabled: bool
    sensitivity: Optional[Literal["low", "medium", "high"]] = None


@router.post("/check")
async def check_content(req: ModerationCheckRequest):
    guild_config = await db_helper.get_guild_config(req.guild_id)
    enabled = guild_config.get("moderation_enabled", False) if guild_config else False
    sensitivity = guild_config.get("moderation_sensitivity", "medium") if guild_config else "medium"

    if not enabled:
        return {"enabled": False, "action": "none", "classification": "safe"}

    result = await content_filter.check_message(req.message_content, sensitivity=sensitivity)
    classification = str(result.get("classification", "safe")).lower()
    raw_sev = str(result.get("severity", "low")).lower()
    severity = raw_sev if raw_sev in _VALID_SEVERITIES else "low"

    if classification != "safe" and db_helper.supabase:
        action = "deleted" if classification == "toxic" else "flagged"
        content_hash = hashlib.sha256(req.message_content[:500].encode("utf-8")).hexdigest()[:32]
        payload = {
            "guild_id": req.guild_id,
            "channel_id": req.channel_id,
            "user_id": req.user_id,
            "message_content": f"[hash:{content_hash}]",
            "action_taken": action,
            "severity": severity,
            "reason": str(result.get("reason", "Automated AI content filter"))[:300],
        }
        try:
            await db_helper._run_db(
                lambda: db_helper.supabase.table("moderation_log").insert(payload).execute(),
                op_name="insert_moderation_log",
            )
        except Exception as exc:
            logger.warning("Failed to record moderation log: %s", type(exc).__name__)

    return {
        "enabled": True,
        "classification": classification,
        "reason": result.get("reason", ""),
        "severity": severity,
        "action": "delete" if classification == "toxic" else ("flag" if classification == "borderline" else "none"),
    }


@router.post("/settings", dependencies=[Depends(require_admin_token)])
async def update_moderation_settings(req: ModerationSettingsRequest):
    if not db_helper.supabase:
        return {"status": "success"}

    kwargs = {
        "guild_id": req.guild_id,
        "moderation_enabled": req.enabled,
    }
    if req.sensitivity is not None:
        kwargs["moderation_sensitivity"] = req.sensitivity

    res = await db_helper.upsert_guild_config(**kwargs)
    return {"status": "success", "data": res}


@router.get("/log", dependencies=[Depends(require_admin_token)])
async def get_moderation_log(guild_id: str = Query(..., max_length=30), limit: int = Query(default=10, ge=1, le=100)):
    if not db_helper.supabase:
        return {"logs": []}

    try:
        res = await db_helper._run_db(
            lambda: db_helper.supabase.table("moderation_log")
                .select("*")
                .eq("guild_id", guild_id)
                .order("created_at", desc=True)
                .limit(limit)
                .execute(),
            op_name="get_moderation_log",
        )
        return {"logs": (res.data or []) if res else []}
    except Exception as exc:
        logger.error("Failed to fetch moderation logs: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to fetch moderation logs.")
