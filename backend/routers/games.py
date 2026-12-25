import logging
from typing import Literal, Optional
from fastapi import APIRouter, HTTPException, Query
from backend.games.trivia import generate_trivia_question

logger = logging.getLogger("zauq.trivia")

router = APIRouter(prefix="/api/games", tags=["Mini-Games"])


@router.get("/trivia")
async def get_trivia_question(
    guild_id: Optional[str] = Query("global", max_length=30),
    difficulty: Optional[Literal["easy", "medium", "hard"]] = Query(None),
):
    try:
        data = await generate_trivia_question(guild_id or "global", difficulty=difficulty)
        return data
    except Exception as e:
        logger.error(f"Trivia generation error: {e}")
        raise HTTPException(status_code=500, detail="Failed to generate trivia question.")
