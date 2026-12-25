import asyncio
import logging
import math
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import List
from backend.memory.embeddings import embedding_client

logger = logging.getLogger("zauq.context")

router = APIRouter(prefix="/api/context", tags=["Context Optimization"])


class CandidateMessage(BaseModel):
    role: str = Field(..., max_length=32)
    content: str = Field(..., max_length=4000)


class ContextRankRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    candidates: List[CandidateMessage] = Field(..., max_length=50)
    top_k: int = Field(default=8, ge=1, le=50)


def cosine_similarity(vec1: List[float], vec2: List[float]) -> float:
    if not vec1 or not vec2 or len(vec1) != len(vec2):
        return 0.0
    dot = sum(a * b for a, b in zip(vec1, vec2))
    norm1 = math.sqrt(sum(a * a for a in vec1))
    norm2 = math.sqrt(sum(b * b for b in vec2))
    if norm1 == 0 or norm2 == 0:
        return 0.0
    return dot / (norm1 * norm2)


@router.post("/rank")
async def rank_context(req: ContextRankRequest):
    if not req.candidates:
        return {"ranked_messages": []}

    try:
        query_vec = await embedding_client.get_embedding(req.query)
        sem = asyncio.Semaphore(5)

        async def _embed_candidate(idx: int, msg: CandidateMessage):
            async with sem:
                msg_vec = await embedding_client.get_embedding(msg.content[:500])
            sim = cosine_similarity(query_vec, msg_vec)
            return (idx, sim, msg.model_dump())

        scored_messages = await asyncio.gather(
            *(_embed_candidate(i, m) for i, m in enumerate(req.candidates))
        )
        scored_messages.sort(key=lambda x: x[1], reverse=True)
        top_candidates = scored_messages[: req.top_k]
        top_candidates.sort(key=lambda x: x[0])

        return {"ranked_messages": [item[2] for item in top_candidates]}
    except Exception as e:
        logger.error("Context ranking error: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Context ranking computation failed.")
