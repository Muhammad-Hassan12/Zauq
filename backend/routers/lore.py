import logging
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from typing import Optional
from backend.memory.db import db_helper
from backend.memory.rag import add_server_lore, search_server_lore

logger = logging.getLogger("zauq.rag")

router = APIRouter(prefix="/api/lore", tags=["Server Lore"])
memory_router = APIRouter(prefix="/api/memory", tags=["User Memory"])


class AddLoreRequest(BaseModel):
    guild_id: str
    source_type: Optional[str] = "inside_joke"
    content: str


@router.post("/add")
async def create_lore(req: AddLoreRequest):
    try:
        res = await add_server_lore(req.guild_id, req.source_type or "inside_joke", req.content)
        return {"status": "success", "data": res}
    except Exception as e:
        logger.error(f"Failed to add server lore: {e}")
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
        logger.error(f"Failed to search server lore: {e}")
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


@memory_router.delete("/{memory_id}")
async def delete_single_memory(
    memory_id: str,
    user_id: str = Query(..., max_length=30),
):
    """Delete one episodic memory owned by user_id (full UUID or >=6 char prefix)."""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    ok, deleted_id, msg = await db_helper.delete_user_memory(user_id, memory_id)
    if not ok:
        status = 404 if "no matching" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg)
    return {"status": "success", "user_id": user_id, "deleted_memory_id": deleted_id}
