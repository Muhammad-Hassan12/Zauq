"""Free public arXiv Atom API provider (no API key required).

Paired in hybrid mode with Serper when category='arxiv':
- Exact arXiv IDs / URLs and focused academic keywords/titles/authors -> arXiv API first (0 Serper credits).
- Fuzzy / conversational / ranking queries or cooldown/empty/error -> Serper fallback.
- Respects arXiv's polite ~3s rate spacing via a non-blocking cooldown check.
"""

from __future__ import annotations
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
import httpx

from backend.config import settings
from backend.search.models import SearchResponse, SearchResult

logger = logging.getLogger("zauq.search.providers.arxiv")

_ARXIV_API_URL = "https://export.arxiv.org/api/query"
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
_USER_AGENT = "Zauq-Bot/4.5.0 (research assistant; https://github.com/Muhammad-Hassan12/Zauq)"
_MIN_INTERVAL_SECONDS = 3.0
_last_request_ts = 0.0

_ARXIV_ID_PATTERNS = (
    re.compile(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?", re.IGNORECASE),
    re.compile(r"arxiv\.org/(?:abs|pdf|html)/([a-z\-]+/\d{7}(?:v\d+)?)(?:\.pdf)?", re.IGNORECASE),
    re.compile(r"\barxiv\s*:\s*(\d{4}\.\d{4,5}(?:v\d+)?)\b", re.IGNORECASE),
    re.compile(r"\b((?:0[7-9]|[1-3]\d)(?:0[1-9]|1[0-2])\.\d{4,5}(?:v\d+)?)\b"),
)

_CONVERSATIONAL_OR_RANKING = re.compile(
    r"\b(?:best|top|most\s+cited|recommended|compare|comparison|vs\.?|versus|"
    r"what\s+are|which\s+paper|breakthroughs?|trending|state[\s-]+of[\s-]+the[\s-]+art|"
    r"recent\s+advances|latest\s+news|overview\s+of\s+recent|summary\s+of\s+best)\b",
    re.IGNORECASE,
)


def extract_arxiv_id(text: str) -> str | None:
    """Extract an arXiv paper ID (e.g. '2401.12345' or 'cs/0601001') if present."""
    if not text:
        return None
    for pat in _ARXIV_ID_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


def should_prefer_arxiv_api(query: str) -> bool:
    """Decide whether the free arXiv Atom API is a strong first choice over Serper."""
    q = (query or "").strip()
    if not q:
        return False
    if extract_arxiv_id(q):
        return True
    if _CONVERSATIONAL_OR_RANKING.search(q):
        return False
    # Focused academic keywords, paper titles, or author names work best on arXiv Atom API
    words = q.split()
    return 1 <= len(words) <= 10


_ARXIV_STOP_WORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "in", "on", "at", "of", "for", "to", "from", "by", "with", "as", "into",
    "and", "or", "not", "all", "you", "your", "this", "that", "it", "its",
    "about", "paper", "papers", "arxiv", "research", "study", "find", "search",
})


def _clean_ws(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def parse_arxiv_atom(xml_text: str, query: str, max_results: int = 5) -> SearchResponse:
    """Parse arXiv Atom XML safely into a normalized SearchResponse."""
    if not xml_text or "<!DOCTYPE" in xml_text.upper() or "<!ENTITY" in xml_text.upper():
        return SearchResponse(query=query, results=[], category="arxiv", provider="arxiv", error="Invalid arXiv XML", search_calls=0)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.warning(f"Failed to parse arXiv XML: {exc}")
        return SearchResponse(query=query, results=[], category="arxiv", provider="arxiv", error="Failed to parse arXiv response", search_calls=0)

    results: list[SearchResult] = []
    entries = root.findall("atom:entry", _ATOM_NS)
    for idx, entry in enumerate(entries[:max_results]):
        raw_id = _clean_ws(entry.findtext("atom:id", default="", namespaces=_ATOM_NS))
        title = _clean_ws(entry.findtext("atom:title", default="Untitled", namespaces=_ATOM_NS))
        summary = _clean_ws(entry.findtext("atom:summary", default="", namespaces=_ATOM_NS))
        published = _clean_ws(entry.findtext("atom:published", default="", namespaces=_ATOM_NS))[:10] or None
        updated = _clean_ws(entry.findtext("atom:updated", default="", namespaces=_ATOM_NS))[:10] or None

        # Skip error entries arXiv occasionally returns with title "Error"
        if title.lower() == "error" and "arxiv" not in raw_id.lower():
            continue

        authors = [
            _clean_ws(a.findtext("atom:name", default="", namespaces=_ATOM_NS))
            for a in entry.findall("atom:author", _ATOM_NS)
        ]
        authors = [a for a in authors if a]

        categories = [
            c.attrib.get("term", "").strip()
            for c in entry.findall("atom:category", _ATOM_NS)
            if c.attrib.get("term")
        ]

        # Canonicalize to https://arxiv.org/abs/<id>
        paper_id = extract_arxiv_id(raw_id) or ""
        if paper_id:
            url = f"https://arxiv.org/abs/{re.sub(r'v\d+$', '', paper_id)}"
        elif raw_id.startswith("http"):
            url = raw_id.replace("http://", "https://", 1)
        else:
            continue

        meta_prefix = ""
        if authors:
            shown = ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else "")
            meta_prefix += f"Authors: {shown}. "
        if categories:
            meta_prefix += f"Categories: {', '.join(categories[:3])}. "
        if updated and updated != published:
            meta_prefix += f"Updated: {updated}. "

        results.append(SearchResult(
            title=title,
            url=url,
            snippet=(meta_prefix + summary)[:2500],
            position=idx + 1,
            source="arxiv",
            published_at=published,
            authors=authors,
            categories=categories,
        ))

    return SearchResponse(
        query=query,
        results=results,
        category="arxiv",
        provider="arxiv",
        search_calls=0,  # Free public API — does not consume Serper credits
    )


class ArxivProvider:
    """Zero-credit arXiv Atom API client with polite rate-limit cooldown."""

    @property
    def available(self) -> bool:
        return bool(getattr(settings, "SEARCH_ENABLE_NATIVE_ARXIV", True))

    def _check_cooldown(self) -> bool:
        return (time.monotonic() - _last_request_ts) >= _MIN_INTERVAL_SECONDS

    def _build_params(self, query: str, max_results: int, freshness: str | None = None) -> dict[str, str]:
        paper_id = extract_arxiv_id(query)
        if paper_id:
            return {"id_list": paper_id, "max_results": "1"}
        # Build safe keyword search using tokenized terms joined cleanly
        cleaned = re.sub(r"\bsite:arxiv\.org\b", "", query, flags=re.IGNORECASE).strip()
        raw_terms = re.findall(r"[^\W_]{2,}", cleaned)
        terms = [t for t in raw_terms if t.lower() not in _ARXIV_STOP_WORDS]
        if not terms:
            terms = raw_terms
        safe_fallback = re.sub(r"[^\w\s-]", " ", cleaned).strip()
        search_q = " AND ".join(f"all:{t}" for t in terms[:8]) if terms else f"all:{safe_fallback}"
        sort_by = "submittedDate" if freshness in ("day", "week", "month", "year") else "relevance"
        return {
            "search_query": search_q,
            "start": "0",
            "max_results": str(max(1, min(int(max_results), 10))),
            "sortBy": sort_by,
            "sortOrder": "descending",
        }

    async def search(
        self,
        query: str,
        category: str = "arxiv",
        max_results: int | None = None,
        freshness: str | None = None,
    ) -> SearchResponse:
        global _last_request_ts
        if not self.available:
            return SearchResponse(query=query, results=[], category="arxiv", provider="arxiv", error="Native arXiv provider disabled", search_calls=0)
        if not self._check_cooldown():
            return SearchResponse(query=query, results=[], category="arxiv", provider="arxiv", error="arXiv cooldown active", search_calls=0)

        n = max(1, min(int(max_results or settings.WEB_SEARCH_MAX_RESULTS), 10))
        params = self._build_params(query, n, freshness=freshness)
        url = f"{_ARXIV_API_URL}?{urllib.parse.urlencode(params)}"
        _last_request_ts = time.monotonic()

        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=False, headers={"User-Agent": _USER_AGENT}) as client:
                async with client.stream("GET", url) as res:
                    if res.status_code != 200:
                        logger.warning(f"arXiv API returned HTTP {res.status_code}")
                        return SearchResponse(
                            query=query,
                            results=[],
                            category="arxiv",
                            provider="arxiv",
                            error=f"arXiv API returned HTTP {res.status_code}",
                            search_calls=0,
                        )
                    chunks: list[bytes] = []
                    total = 0
                    max_xml_bytes = 1_000_000
                    async for chunk in res.aiter_bytes():
                        remaining = max_xml_bytes - total
                        if remaining <= 0:
                            return SearchResponse(
                                query=query,
                                results=[],
                                category="arxiv",
                                provider="arxiv",
                                error="arXiv response exceeded size limit",
                                search_calls=0,
                            )
                        chunks.append(chunk[:remaining])
                        total += min(len(chunk), remaining)
                    xml_text = b"".join(chunks).decode("utf-8", errors="replace")
                resp = parse_arxiv_atom(xml_text, query=query, max_results=n)
                logger.info(f"arXiv search ok: results={len(resp.results)}")
                return resp
        except Exception as exc:
            logger.warning("arXiv request failed (%s)", type(exc).__name__)
            return SearchResponse(
                query=query,
                results=[],
                category="arxiv",
                provider="arxiv",
                error="arXiv API request failed",
                search_calls=0,
            )

    async def fetch_paper_markdown(self, url_or_id: str) -> str | None:
        """Fetch structured markdown metadata + full abstract for an arXiv paper URL/ID."""
        paper_id = extract_arxiv_id(url_or_id)
        if not paper_id or not self.available:
            return None
        resp = await self.search(paper_id, max_results=1)
        if not resp.results:
            return None
        paper = resp.results[0]
        parts = [f"# {paper.title}"]
        if paper.published_at:
            parts.append(f"**Published:** {paper.published_at}")
        if paper.authors:
            parts.append(f"**Authors:** {', '.join(paper.authors)}")
        if paper.categories:
            parts.append(f"**Categories:** {', '.join(paper.categories)}")
        parts.append(f"**URL:** {paper.url}")
        parts.append(f"\n## Abstract\n{paper.snippet}")
        return "\n".join(parts)


arxiv_provider = ArxivProvider()
