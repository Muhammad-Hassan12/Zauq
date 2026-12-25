import asyncio
import httpx
import logging
import time
from collections import OrderedDict
from typing import List
from backend.config import settings

logger = logging.getLogger("zauq.embeddings")

_EMBED_CACHE_TTL_SECONDS = 30.0
_EMBED_CACHE_MAX_ENTRIES = 64


class EmbeddingClient:
    def __init__(self, api_key: str = None):
        self.api_key = api_key
        self.base_url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent"
        self._cache: OrderedDict[str, tuple[float, List[float]]] = OrderedDict()

    def _cache_get(self, key: str) -> List[float] | None:
        entry = self._cache.get(key)
        if not entry:
            return None
        ts, vec = entry
        if time.monotonic() - ts >= _EMBED_CACHE_TTL_SECONDS:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return list(vec)

    def _cache_set(self, key: str, vec: List[float]) -> None:
        if len(self._cache) >= _EMBED_CACHE_MAX_ENTRIES:
            self._cache.popitem(last=False)
        self._cache[key] = (time.monotonic(), list(vec))

    async def get_embedding(self, text: str) -> List[float]:
        api_key = self.api_key or settings.GEMINI_API_KEY
        if not api_key:
            logger.warning("GEMINI_API_KEY is not set. Returning 768-dim zero vector.")
            return [0.0] * 768

        safe_text = (text or "")[:8000]
        cached = self._cache_get(safe_text)
        if cached is not None:
            return cached

        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "model": "models/gemini-embedding-001",
            "content": {
                "parts": [{"text": safe_text}]
            },
            "outputDimensionality": 768
        }

        try:
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                response = await client.post(self.base_url, headers=headers, json=payload)
                if response.status_code != 200:
                    logger.error(f"Embedding API Error ({response.status_code})")
                    return [0.0] * 768

                data = response.json()
                vec = data["embedding"]["values"]
                if isinstance(vec, list) and any(v != 0.0 for v in vec):
                    self._cache_set(safe_text, vec)
                return vec
        except Exception as e:
            logger.error("Failed to generate embedding: %s", type(e).__name__)
            return [0.0] * 768


embedding_client = EmbeddingClient()
