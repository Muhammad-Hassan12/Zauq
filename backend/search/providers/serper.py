from __future__ import annotations
import logging
import httpx
from backend.search.models import SearchResult, SearchResponse
from backend.search.quota import serper_quota
from backend.config import settings

logger = logging.getLogger("zauq.search.providers.serper")

# Category → Serper endpoint / query modifier map
_CATEGORY_CONFIG: dict[str, dict] = {
    "all":       {"endpoint": "/search",    "query_prefix": ""},
    "github":    {"endpoint": "/search",    "query_prefix": "site:github.com "},
    "arxiv":     {"endpoint": "/search",    "query_prefix": "site:arxiv.org "},
    "docs":      {"endpoint": "/search",    "query_prefix": ""},
    "wikipedia": {"endpoint": "/search",    "query_prefix": "site:wikipedia.org "},
    "news":      {"endpoint": "/news",      "query_prefix": ""},
}

_FRESHNESS_TO_TBS: dict[str, str] = {
    "day": "qdr:d",
    "week": "qdr:w",
    "month": "qdr:m",
    "year": "qdr:y",
}


class SerperProvider:
    """
    Serper.dev Google Search API provider.

    Implements normalized search compatible with SearchService.
    Enforces daily UTC quota limits and returns explicit unavailability
    when SERPER_API_KEY is not set (no hidden fallback).
    """

    BASE_URL = "https://google.serper.dev"

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key if api_key is not None else settings.SERPER_API_KEY

    @property
    def available(self) -> bool:
        """True when an API key is configured."""
        return bool(self._api_key)

    def _build_query(self, query: str, category: str) -> str:
        """Apply category-specific query prefix/modification."""
        category = (category or "all").lower().strip()
        cfg = _CATEGORY_CONFIG.get(category, _CATEGORY_CONFIG["all"])
        prefix = cfg["query_prefix"]
        q = query.strip()
        if category == "docs":
            return f"{q} official documentation"
        return f"{prefix}{q}"

    def _parse_results(
        self,
        data: dict,
        query: str,
        category: str,
        max_results: int,
        freshness: str | None = None,
    ) -> SearchResponse:
        """
        Parse the Serper JSON payload into a normalized SearchResponse.
        Handles both /search (organic) and /news (news items) endpoints, plus
        structured SERP metadata (answerBox, knowledgeGraph, peopleAlsoAsk).
        """
        results: list[SearchResult] = []

        # /news endpoint uses 'news' key; /search uses 'organic'.
        # Use `or` so an empty 'organic': [] still falls back cleanly to 'news'.
        items = data.get("organic") or data.get("news") or []

        for idx, item in enumerate(items[:max_results]):
            url = item.get("link", "")
            if not url:
                continue
            results.append(SearchResult(
                title=item.get("title", "Untitled"),
                url=url,
                snippet=item.get("snippet", ""),
                position=idx + 1,
                source="serper",
                published_at=item.get("date"),
            ))

        answer_box = data.get("answerBox") if isinstance(data.get("answerBox"), dict) else None
        knowledge_graph = data.get("knowledgeGraph") if isinstance(data.get("knowledgeGraph"), dict) else None
        paa_raw = data.get("peopleAlsoAsk")
        people_also_ask = [
            q.get("question", "").strip()
            for q in (paa_raw if isinstance(paa_raw, list) else [])
            if isinstance(q, dict) and q.get("question")
        ][:5]

        return SearchResponse(
            query=query,
            results=results,
            category=category,
            provider="serper",
            answer_box=answer_box,
            knowledge_graph=knowledge_graph,
            people_also_ask=people_also_ask,
            freshness=freshness,
        )

    async def search(
        self,
        query: str,
        category: str = "all",
        max_results: int | None = None,
        freshness: str | None = None,
        is_explicit: bool = True,
    ) -> SearchResponse:
        """
        Execute a Serper search call.

        Returns explicit unavailability when the key is absent or daily quota is reached;
        no hidden fallback.
        """
        n = max(1, min(int(max_results or settings.WEB_SEARCH_MAX_RESULTS), 10))
        effective_query = self._build_query(query, category)
        norm_freshness = (freshness or "").lower().strip() or None
        if norm_freshness == "none":
            norm_freshness = None

        if not self.available:
            logger.warning("SerperProvider: no API key — skipping search")
            return SearchResponse(
                query=query,
                results=[],
                category=category,
                provider="serper",
                error="Search unavailable: SERPER_API_KEY is not configured",
                search_calls=0,
                freshness=norm_freshness,
            )

        allowed, _remaining, quota_reason = serper_quota.check(is_explicit=is_explicit, requested=1)
        if not allowed:
            logger.info(f"SerperProvider quota blocked search: {quota_reason}")
            return SearchResponse(
                query=query,
                results=[],
                category=category,
                provider="serper",
                error=quota_reason,
                search_calls=0,
                freshness=norm_freshness,
                quota_exhausted=True,
            )

        cat = (category or "all").lower().strip()
        cfg = _CATEGORY_CONFIG.get(cat, _CATEGORY_CONFIG["all"])
        endpoint = self.BASE_URL + cfg["endpoint"]

        payload: dict[str, object] = {
            "q": effective_query,
            "num": n,  # Serper caps at 10 per credit
        }
        tbs = _FRESHNESS_TO_TBS.get(norm_freshness or "")
        if tbs:
            payload["tbs"] = tbs

        headers = {
            "X-API-KEY": self._api_key,
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                serper_quota.record(1)
                res = await client.post(endpoint, json=payload, headers=headers)
                if res.status_code != 200:
                    logger.warning(f"Serper returned HTTP {res.status_code}")
                    return SearchResponse(
                        query=query,
                        results=[],
                        category=category,
                        provider="serper",
                        error=f"Search provider returned HTTP {res.status_code}",
                        freshness=norm_freshness,
                    )

                data = res.json()
                response = self._parse_results(data, query, category, n, freshness=norm_freshness)
                logger.info(
                    f"Serper search ok: category={category} freshness={norm_freshness or 'none'} "
                    f"results={len(response.results)}"
                )
                return response

        except Exception as exc:
            logger.warning("Serper request failed (%s)", type(exc).__name__)
            return SearchResponse(
                query=query,
                results=[],
                category=category,
                provider="serper",
                error="Search provider request failed",
                freshness=norm_freshness,
            )


# Module-level singleton
serper = SerperProvider()
