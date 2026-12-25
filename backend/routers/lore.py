import logging
from typing import Literal, Optional
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from backend.memory.db import db_helper
from backend.memory.rag import add_server_lore, search_server_lore
from backend.middleware.admin_auth import require_admin_token

logger = logging.getLogger("zauq.rag")

router = APIRouter(prefix="/api/lore", tags=["Server Lore"])
memory_router = APIRouter(prefix="/api/memory", tags=["User Memory"])


class AddLoreRequest(BaseModel):
    guild_id: str = Field(..., min_length=1, max_length=30)
    source_type: Literal["repo", "doc", "inside_joke", "rule", "summary"] = "inside_joke"
    content: str = Field(..., min_length=1, max_length=4000)


@router.post("/add")
async def create_lore(req: AddLoreRequest, request: Request):
    if req.guild_id == "global":
        await require_admin_token(request)
    try:
        res = await add_server_lore(req.guild_id, req.source_type, req.content)
        return {"status": "success", "data": res}
    except Exception as e:
        logger.error("Failed to add server lore: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to add server lore.")


@router.get("/search")
async def search_lore(
    guild_id: str = Query(..., max_length=30),
    query: str = Query(..., max_length=500),
    limit: int = Query(default=3, ge=1, le=50),
):
    try:
        results = await search_server_lore(guild_id, query, top_k=limit)
        return {"results": results}
    except Exception as e:
        logger.error("Failed to search server lore: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to search server lore.")


@memory_router.get("/list")
async def list_user_memories(
    user_id: str = Query(..., max_length=30),
    limit: int = Query(default=15, ge=1, le=50),
):
    """List episodic memories belonging strictly to user_id."""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    rows = await db_helper.get_user_memories(user_id, limit=limit)
    trimmed = [
        {
            "memory_id": str(r.get("memory_id", "")),
            "category": r.get("category", "general"),
            "fact_content": r.get("fact_content", ""),
            "importance_score": r.get("importance_score", 1.0),
            "created_at": r.get("created_at"),
        }
        for r in rows
    ]
    return {"user_id": user_id, "memories": trimmed, "count": len(trimmed)}


@memory_router.delete("/purge")
async def purge_own_memories(
    user_id: str = Query(..., max_length=30),
):
    """Self-service deletion of all episodic memories belonging to user_id (/forget)."""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    if not db_helper.supabase:
        return {"status": "success", "user_id": user_id, "deleted_memories_count": 0, "message": "No database attached."}
    try:
        res = await db_helper._run_db(
            lambda: db_helper.supabase.table("user_memories").delete().eq("user_id", user_id).execute(),
            op_name="purge_own_memories",
        )
        count = len(res.data) if (res and res.data) else 0
        return {"status": "success", "user_id": user_id, "deleted_memories_count": count}
    except Exception as e:
        logger.error("Self-service memory purge error for user %s: %s", user_id, type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to purge user memories.")


@memory_router.delete("/{memory_id}")
async def delete_single_memory(
    memory_id: str,
    user_id: str = Query(..., max_length=30),
):
    """Delete one episodic memory owned by user_id (full UUID or >=6 char prefix)."""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    if len(memory_id) > 64:
        raise HTTPException(status_code=400, detail="Invalid memory ID.")
    ok, deleted_id, msg = await db_helper.delete_user_memory(user_id, memory_id)
    if not ok:
        status = 404 if "no matching" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg)
    return {"status": "success", "user_id": user_id, "deleted_memory_id": deleted_id}
