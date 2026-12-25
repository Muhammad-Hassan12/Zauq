from __future__ import annotations
import asyncio
import json
import logging
import math
import re
import urllib.parse
from collections import Counter
from dataclasses import replace
from typing import Any

from backend.config import settings
from backend.search.cache import search_cache
from backend.search.citations import canonicalize_url
from backend.search.fetcher import fetch_url, fetch_urls_parallel, is_safe_public_url
from backend.search.models import (
    EvidenceItem,
    FetchResult,
    ResearchResult,
    SearchResponse,
    SearchResult,
)
from backend.search.providers.arxiv import arxiv_provider, should_prefer_arxiv_api
from backend.search.providers.serper import SerperProvider, serper

logger = logging.getLogger("zauq.search.service")

# Query optimizer

_FILLER_PATTERNS = [
    re.compile(
        r"^(?:hey\s+|hi\s+|hello\s+|yo\s+|ok(?:ay)?\s+)?(?:@?zauq[\s,.:;!\-…]*)+",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:please\s+)?(?:can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
        r"(?:do\s+|perform\s+|run\s+|conduct\s+|make\s+)?(?:a\s+|an\s+)?"
        r"(?:deep[\s-]+|thorough\s+|comprehensive\s+|detailed\s+|in[\s-]+depth\s+|full\s+)?"
        r"(?:search\s+(?:for|about|on|the\s+web\s+for)?|research\s+(?:about|on|into|for)?|look\s+up"
        r"|find\s+information\s+on|tell\s+me\s+about|what\s+do\s+you\s+know\s+about|investigate|explore)"
        r"\s*[:\-–—]?\s*",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:,\s*)?(?:research\s+about\s+it\s+and\s+tell\s+me|tell\s+me\s+more"
        r"|give\s+me\s+details|explain\s+in\s+detail|and\s+give\s+citations)[.!?]*$",
        re.IGNORECASE,
    ),
]

_INLINE_META_GLUE = re.compile(
    r"\b(?:the\s+(?:challenge|topic|question|subject|project)\s+(?:will\s+be|is)|specifically|namely)\s*:\s*",
    re.IGNORECASE,
)

_STOP_WORDS = frozenset({
    "a", "an", "the", "in", "on", "at", "of", "for", "to",
    "and", "or", "is", "are", "where", "it", "not", "allowed",
    "does", "has", "have", "had", "will", "be", "been", "from", "with", "that", "this",
})


def _strip_conversational_wrappers(raw_query: str) -> str:
    """Strip bot greetings, deep-research instructions, and normalize whitespace."""
    cleaned = raw_query.strip()
    for _ in range(2):
        for pat in _FILLER_PATTERNS:
            cleaned = pat.sub("", cleaned).strip()
    cleaned = _INLINE_META_GLUE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or re.sub(r"\s+", " ", raw_query).strip()


def _distill_keywords(text: str, max_words: int = 14) -> str:
    """Distill a verbose paragraph into high-signal Unicode search terms."""
    tokens = re.findall(r"[^\W_]+(?:['_-][^\W_]+)*", text)
    seen_lower: set[str] = set()
    kept: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in _STOP_WORDS:
            continue
        if len(tok) <= 2 and not tok.isupper() and not tok.isdigit():
            continue
        if low in seen_lower:
            continue
        seen_lower.add(low)
        kept.append(tok)
        if len(kept) >= max_words:
            break
    return " ".join(kept)


def optimize_queries(raw_query: str, max_queries: int = 3) -> list[str]:
    """
    Remove conversational filler and optionally generate a keyword variant.
    Returns 1-3 search queries, always starting with the cleaned version.
    """
    if not raw_query or not raw_query.strip():
        return []
    cleaned = _strip_conversational_wrappers(raw_query)

    if len(cleaned) > 130:
        distilled = _distill_keywords(cleaned, max_words=14)
        primary = distilled if distilled else cleaned[:130].strip()
    else:
        primary = cleaned

    queries = [primary]

    words = cleaned.split()
    if len(words) > 6:
        keywords = [
            w.strip(".,;:!?\"'()")
            for w in words
            if w.strip(".,;:!?\"'()").lower() not in _STOP_WORDS and len(w.strip(".,;:!?\"'()")) > 2
        ]
        if len(keywords) >= 3:
            kw_query = " ".join(keywords[:7])
            if kw_query and kw_query != primary:
                queries.append(kw_query)

    return queries[:max_queries]


# Search / deep-search heuristics (word-boundary safe to stop false positives)

_DEEP_RESEARCH_TRIGGERS = (
    "deep research",
    "deep-research",
    "deep search",
    "deep-search",
    "in-depth research",
    "in depth research",
    "thorough research",
    "comprehensive research",
    "detailed research",
    "research in depth",
    "research thoroughly",
)


def should_deep_search(query: str) -> bool:
    """Return True when the user explicitly asks for deep / thorough multi-source research."""
    if not query or len(query.strip()) < 5:
        return False
    q = re.sub(r"\s+", " ", query.lower())
    return any(trigger in q for trigger in _DEEP_RESEARCH_TRIGGERS)


_SHOULD_SEARCH_RE = re.compile(
    r"\b(?:"
    r"search\s+(?:for|the\s+web|online|up)|look\s+up|find\s+info(?:rmation)?|find\s+out|"
    r"browse\s+the\s+web|check\s+online|google\s+(?:it|for)|look\s+on\s+the\s+web|look\s+online|"
    r"research\s+(?:about|on|into)|"
    r"latest|news|today|yesterday|tonight|this\s+week|this\s+month|"
    r"current\s+(?:version|release|ceo|president|price|weather|status|state)|"
    r"who\s+is\s+the\s+(?:current|new)|what\s+is\s+the\s+(?:current|latest)|"
    r"weather|stock\s+price|exchange\s+rate|what\s+happened|who\s+won|upcoming|changelog|"
    r"released|newest|recent(?:ly)?|"
    r"who\s+created|when\s+did|github\s+repo|arxiv\s+paper|is\s+it\s+true\s+that|status\s+of"
    r")\b",
    re.IGNORECASE,
)


def should_search(query: str) -> bool:
    """Word-boundary heuristic: does this query likely require a live web search?

    Avoids false substring hits such as 'underscore' ('score'), 'how are you today?',
    'binary search', 'regex match', or 'update a dict'.
    """
    if not query or len(query.strip()) < 3:
        return False
    stripped = re.sub(r"```[\s\S]*?```|`[^`\n]+`", " ", query).strip()
    if len(stripped) < 3:
        return False
    if re.search(r"\bhow\s+are\s+you(?:\s+doing)?\s+today\b", stripped, re.I):
        return False
    return bool(_SHOULD_SEARCH_RE.search(stripped))


def extract_urls(text: str) -> list[str]:
    """Extract all http/https URLs from free text."""
    if not text:
        return []
    return [u.rstrip(".,;:!?") for u in re.findall(r"https?://[^\s<>\[\]()\"'`]+", text)]


# Evidence Extraction & Domain-Neutral Query Decomposition

# Tight boilerplate patterns: only full cookie/banner/legal/comment-wall phrases
_BOILERPLATE_PATTERNS = [
    re.compile(r"accept\s+all\s+cookies|manage\s+cookie\s+preferences|we\s+use\s+cookies", re.I),
    re.compile(r"privacy\s+policy\s+(?:and|&)\s+terms\s+of\s+(?:service|use)", re.I),
    re.compile(r"all\s+rights\s+reserved\s*[©.]?", re.I),
    re.compile(r"sign\s+in\s+to\s+(?:leave\s+a\s+comment|continue|read\s+more|post)", re.I),
    re.compile(r"javascript\s+is\s+disabled|enable\s+javascript|browser\s+not\s+supported", re.I),
    re.compile(r"subscribe\s+to\s+our\s+newsletter", re.I),
]

# Unfetchable or login-walled hosts/extensions deprioritized during page-fetch selection
_SKIP_FETCH_HOSTS = frozenset({
    "x.com", "twitter.com", "linkedin.com", "instagram.com", "facebook.com", "tiktok.com",
})
_SKIP_FETCH_EXTS = (".zip", ".tar", ".gz", ".tar.gz", ".7z", ".mp4", ".mov", ".mp3", ".wav", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".exe", ".dmg")


def _host_of(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _is_fetch_candidate(url: str) -> bool:
    """Return True if URL is likely readable HTML/PDF/arXiv content (not binary/social login wall)."""
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host in _SKIP_FETCH_HOSTS:
            return False
        path_low = (parsed.path or "").lower()
        if path_low.endswith(_SKIP_FETCH_EXTS):
            return False
        return True
    except Exception:
        return False


def _tokenize_unicode(text: str) -> list[str]:
    return [t for t in re.findall(r"[^\W_]{2,}", (text or "").lower()) if t not in _STOP_WORDS]


def extract_evidence_excerpt(text: str, query: str, max_chars: int = 5000) -> str:
    """Distills high-value evidence excerpts using Unicode BM25-like section ranking.

    Filters standalone boilerplate banners, weights rare query terms higher than common ones,
    and preserves reading order.
    """
    if not text or len(text.strip()) < 20:
        return ""

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if not paragraphs:
        paragraphs = [text.strip()]

    clean_paras = [
        p for p in paragraphs
        if not (len(p) < 260 and any(bp.search(p) for bp in _BOILERPLATE_PATTERNS))
    ]
    if not clean_paras:
        clean_paras = paragraphs

    joined_clean = "\n\n".join(clean_paras)
    if len(joined_clean) <= max_chars:
        return joined_clean

    q_tokens = _tokenize_unicode(query)
    q_set = set(q_tokens)
    phrase_candidates = [
        " ".join(q_tokens[i:i + 2]) for i in range(max(0, len(q_tokens) - 1))
    ][:6]

    # Document frequency across paragraphs for IDF-style weighting
    para_tokens = [_tokenize_unicode(p) for p in clean_paras]
    n_docs = len(clean_paras)
    df: Counter[str] = Counter()
    for toks in para_tokens:
        for t in set(toks):
            if t in q_set:
                df[t] += 1

    scored: list[tuple[float, int, str]] = []
    avg_len = max(1.0, sum(len(t) for t in para_tokens) / max(1, n_docs))
    for idx, (p, toks) in enumerate(zip(clean_paras, para_tokens)):
        tf = Counter(toks)
        doc_len = len(toks) or 1
        score = 0.0
        for term in q_set:
            freq = tf.get(term, 0)
            if freq > 0:
                idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
                bm25 = (freq * 2.2) / (freq + 1.2 * (0.25 + 0.75 * doc_len / avg_len))
                score += idf * bm25
        p_low = p.lower()
        # Exact bigram phrase match bonus
        score += sum(1.5 for ph in phrase_candidates if ph and ph in p_low)
        # Mild bonus for headings, numbers/dates (facts), and intro sections
        if p.startswith("#"):
            score += 1.5
        if re.search(r"\b(?:20\d{2}|\d+(?:\.\d+)?%|\$\d+)", p):
            score += 0.5
        if idx < 2:
            score += 0.5
        scored.append((score, idx, p))

    top_picks = sorted(scored, key=lambda x: x[0], reverse=True)

    selected_indices: set[int] = set()
    accumulated_len = 0
    for score, idx, p in top_picks:
        if score > 0 or len(selected_indices) < 2:
            sep = 2 if selected_indices else 0
            if accumulated_len + sep + len(p) <= max_chars:
                selected_indices.add(idx)
                accumulated_len += sep + len(p)
            else:
                if accumulated_len < min(1000, max_chars // 2):
                    selected_indices.add(idx)
                    accumulated_len += sep + len(p)
                if max_chars - accumulated_len < 200:
                    break
                continue

    if not selected_indices:
        selected_indices = set(range(min(3, len(clean_paras))))

    ordered_paras = [clean_paras[i] for i in sorted(selected_indices)]
    excerpt = "\n\n".join(ordered_paras)
    if len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars] + "\n...[Excerpt truncated]"
    return excerpt


def decompose_deep_research_queries(topic: str, max_queries: int = 3) -> list[str]:
    """Decompose a research topic into up to 3 domain-neutral, complementary queries."""
    stripped = _strip_conversational_wrappers(topic)
    cleaned = optimize_queries(topic, max_queries=1)
    base_q = cleaned[0] if cleaned else stripped

    if len(stripped) > 100:
        short_core = _distill_keywords(stripped, max_words=8) or base_q
        quoted_match = re.search(r'"([^"]{6,100})"', stripped)
        colon_parts = [p.strip(" .") for p in stripped.split(":") if len(p.strip()) >= 6]
        if quoted_match:
            entity_q = f'"{quoted_match.group(1)}" official details'
        elif len(colon_parts) >= 2:
            title_head = colon_parts[-2].split(".")[-1].strip()
            title_sub = _distill_keywords(colon_parts[-1], max_words=6)
            focused = f"{title_head} {title_sub}".strip()
            entity_q = f"{focused} official data resources".strip()
        else:
            entity_q = f"{short_core} official details"

        candidates = [
            base_q,
            entity_q if entity_q != base_q else f"{short_core} primary sources",
            f"{short_core} latest updates summary",
        ]
        return list(dict.fromkeys(candidates))[:max_queries]

    # Domain-neutral complementary angles (no software-only 'architecture/benchmarks' bias)
    candidates = [
        base_q,
        f"{base_q} official details",
        f"{base_q} latest updates analysis",
    ]
    return list(dict.fromkeys(candidates))[:max_queries]


async def plan_research_queries(
    topic: str,
    max_queries: int = 3,
    category: str = "all",
) -> list[str]:
    """Optional lightweight LLM query planner; falls back to neutral decomposition."""
    max_queries = max(1, min(int(max_queries), 3))
    if not getattr(settings, "RESEARCH_PLANNER_ENABLED", True) or not settings.GEMINI_API_KEY:
        return decompose_deep_research_queries(topic, max_queries=max_queries)

    try:
        from backend.models.gemini_client import GeminiClient
        client = GeminiClient()
        model = (getattr(settings, "GEMINI_FALLBACK_MODEL", "") or settings.GEMINI_DEFAULT_MODEL).strip()
        prompt = (
            f"Break this research topic into {max_queries} distinct, concise web search queries "
            f"(category={category}) covering complementary factual angles. "
            "Respond ONLY with a JSON array of strings, e.g. [\"q1\", \"q2\", \"q3\"].\n\n"
            f"Topic: {topic[:600]}"
        )
        raw = await asyncio.wait_for(
            client.generate(
                messages=[{"role": "user", "content": prompt}],
                model_name=model,
                system_prompt="You are a concise search query planner. Return ONLY a JSON array of strings.",
                temperature=0.0,
                enable_search=False,
                thinking_enabled=False,
            ),
            timeout=5.0,
        )
        arr_match = re.search(r"\[[\s\S]*\]", raw or "")
        if arr_match:
            items = json.loads(arr_match.group(0))
            if isinstance(items, list):
                cleaned = [str(x).strip() for x in items if isinstance(x, str) and len(str(x).strip()) >= 3]
                deduped = list(dict.fromkeys(cleaned))[:max_queries]
                if deduped:
                    return deduped
    except Exception as exc:
        logger.debug(f"Research planner fallback triggered ({type(exc).__name__}): {exc}")

    return decompose_deep_research_queries(topic, max_queries=max_queries)


def fuse_and_rank_results(
    responses: list[SearchResponse],
    *,
    max_per_domain: int = 2,
) -> tuple[list[tuple[str, SearchResult]], dict[str, SearchResult]]:
    """Canonicalize URLs, rank via Reciprocal Rank Fusion (RRF), and enforce domain diversity.

    Returns (ordered_candidates, lookup_by_original_url).
    """
    rrf_scores: dict[str, float] = {}
    freq: Counter[str] = Counter()
    first_seen_order: dict[str, int] = {}
    best_result: dict[str, SearchResult] = {}
    order_counter = 0

    for resp in responses:
        if not isinstance(resp, SearchResponse):
            continue
        seen_in_resp: set[str] = set()
        for rank_idx, r in enumerate(resp.results):
            if not r.url or not is_safe_public_url(r.url):
                continue
            ckey = canonicalize_url(r.url)
            if ckey not in first_seen_order:
                first_seen_order[ckey] = order_counter
                order_counter += 1
            if ckey not in best_result or (not best_result[ckey].published_at and r.published_at) or len(r.snippet) > len(best_result[ckey].snippet):
                best_result[ckey] = r
            if ckey not in seen_in_resp:
                seen_in_resp.add(ckey)
                freq[ckey] += 1
                rrf_scores[ckey] = rrf_scores.get(ckey, 0.0) + 1.0 / (60.0 + rank_idx + 1)

    # Small bonus for results corroborated across multiple queries
    for ckey in rrf_scores:
        if freq[ckey] > 1:
            rrf_scores[ckey] += 0.005 * (freq[ckey] - 1)

    ranked_keys = sorted(
        rrf_scores.keys(),
        key=lambda k: (-rrf_scores[k], first_seen_order[k]),
    )

    # Partition: fetchable candidates respecting domain diversity first, then overflow/non-fetchable
    primary: list[tuple[str, SearchResult]] = []
    overflow: list[tuple[str, SearchResult]] = []
    host_counts: Counter[str] = Counter()

    for ckey in ranked_keys:
        res = best_result[ckey]
        host = _host_of(res.url)
        if _is_fetch_candidate(res.url) and host_counts[host] < max_per_domain:
            host_counts[host] += 1
            primary.append((res.url, res))
        else:
            overflow.append((res.url, res))

    ordered = primary + overflow
    by_url = {url: res for url, res in ordered}
    return ordered, by_url


def _format_serp_extras(responses: list[SearchResponse]) -> list[str]:
    """Extract free structured SERP answerBox / knowledgeGraph context clearly labeled as snippet-only."""
    lines: list[str] = []
    seen_kg: set[str] = set()
    for resp in responses:
        if not isinstance(resp, SearchResponse):
            continue
        if resp.knowledge_graph:
            title = str(resp.knowledge_graph.get("title") or "").strip()
            desc = str(resp.knowledge_graph.get("description") or "").strip()
            key = f"{title}|{desc}"
            if (title or desc) and key not in seen_kg:
                seen_kg.add(key)
                lines.append(f"• Knowledge summary (snippet only): {title} — {desc}".strip(" —"))
        if resp.answer_box:
            ab = str(resp.answer_box.get("answer") or resp.answer_box.get("snippet") or "").strip()
            if ab and ab not in seen_kg:
                seen_kg.add(ab)
                lines.append(f"• Search answer box (snippet only): {ab[:400]}")
    return lines[:3]


# SearchService

class SearchService:
    """
    High-level search service consumed by:
    - backend/tools/native/web_tools.py
    - backend/chat/orchestrator.py

    Routing:
    - Serper is the configured web search provider (no hidden web fallback).
    - When category='arxiv' and SEARCH_ENABLE_NATIVE_ARXIV=true, hybrid routing pairs
      the free arXiv Atom API with Serper (exact IDs & focused academic queries hit arXiv first;
      fuzzy/conversational queries, cooldowns, or errors fall back to Serper).
    """

    def __init__(self, provider: SerperProvider | None = None) -> None:
        self._serper = provider or serper

    # Core: search

    async def search(
        self,
        query: str,
        category: str = "all",
        max_results: int | None = None,
        freshness: str | None = None,
        is_explicit: bool = True,
        bypass_cache: bool = False,
    ) -> SearchResponse:
        """Execute a web search with TTL caching and hybrid arXiv routing."""
        n = max(1, min(int(max_results or settings.WEB_SEARCH_MAX_RESULTS), 10))
        cat = (category or "all").lower().strip()
        norm_freshness = (freshness or "").lower().strip() or None
        if norm_freshness == "none":
            norm_freshness = None

        if settings.WEB_SEARCH_PROVIDER != "serper":
            return SearchResponse(
                query=query,
                category=cat,
                error="Unsupported configured search provider; use serper",
                search_calls=0,
            )

        # Hybrid free arXiv Atom API fast-path for academic queries
        if cat == "arxiv" and getattr(settings, "SEARCH_ENABLE_NATIVE_ARXIV", True) and should_prefer_arxiv_api(query):
            arxiv_key = search_cache.make_key("arxiv", query, "arxiv", n, freshness=norm_freshness)
            arxiv_ttl = search_cache.ttl_for_category("arxiv")
            if not bypass_cache:
                cached_ax = search_cache.get(arxiv_key, ttl=arxiv_ttl)
                if cached_ax is not None:
                    return replace(cached_ax, from_cache=True, search_calls=0)
            ax_resp = await arxiv_provider.search(query, category="arxiv", max_results=n, freshness=norm_freshness)
            if ax_resp.results and not ax_resp.error:
                search_cache.set(arxiv_key, ax_resp)
                return ax_resp
            if not self._serper.available:
                return ax_resp
            logger.debug(f"arXiv fast-path yielded no results ({ax_resp.error}); falling back to Serper site:arxiv.org.")

        provider_name = "serper"
        cache_key = search_cache.make_key(provider_name, query, cat, n, freshness=norm_freshness)
        ttl = search_cache.ttl_for_category(cat)
        if not bypass_cache:
            cached = search_cache.get(cache_key, ttl=ttl)
            if cached is not None:
                logger.debug("Search cache hit category=%s", cat)
                return replace(cached, from_cache=True, search_calls=0)

        if self._serper.available:
            result = await self._serper.search(
                query,
                category=cat,
                max_results=n,
                freshness=norm_freshness,
                is_explicit=is_explicit,
            )
        else:
            logger.warning("SERPER_API_KEY not configured. Web search unavailable.")
            result = SearchResponse(
                query=query,
                results=[],
                category=cat,
                provider="serper",
                error="Search unavailable: SERPER_API_KEY is not configured",
                search_calls=0,
                freshness=norm_freshness,
            )

        if result.results and not result.error:
            search_cache.set(cache_key, result)
        return result

    # Core: fetch

    async def fetch(self, url: str, max_chars: int = 8000) -> FetchResult:
        """Fetch readable content from a single URL."""
        return await fetch_url(url, max_chars=max_chars)

    async def fetch_many(
        self,
        urls: list[str],
        max_chars_per_page: int = 4000,
        max_pages: int | None = None,
    ) -> list[FetchResult]:
        """Fetch multiple URLs concurrently (SSRF checked asynchronously per URL in fetch_url)."""
        return await fetch_urls_parallel(
            list(urls),
            max_chars_per_page=max_chars_per_page,
            max_pages=max_pages,
        )

    # Research Mode v2 (Bounded Deep Research Engine)

    async def deep_research(
        self,
        topic: str,
        category: str = "all",
        max_queries: int = 3,
        max_pages: int = 5,
        total_char_limit: int = 40000,
        freshness: str | None = None,
        is_explicit: bool = True,
        use_planner: bool = False,
        max_fetch_attempts: int | None = None,
        candidate_num_results: int | None = None,
        bypass_cache: bool = False,
    ) -> ResearchResult:
        """Bounded Deep Research Engine with RRF fusion, domain diversity, and optional backfill.

        1. Plans up to 3 focused, domain-neutral queries.
        2. Executes searches in parallel (plus hybrid arXiv Atom API when category='arxiv').
        3. Canonicalizes URLs, fuses via RRF, applies domain diversity, skips unfetchable targets.
        4. Fetches up to max_pages (30k pre-excerpt cap), optionally backfilling failed fetches.
        5. Extracts Unicode BM25 evidence excerpts with published_at and [S1] tags.
        6. Enforces hard total character budget (<= 50k chars).
        """
        max_queries = max(1, min(int(max_queries), 3))
        max_pages = max(0, min(int(max_pages), 5))
        total_char_limit = max(0, min(int(total_char_limit), 50000))
        effective_attempts = max_pages if max_fetch_attempts is None else max(max_pages, min(int(max_fetch_attempts), 8))
        per_query_num = max(1, min(int(candidate_num_results or 5), 10))
        cat = (category or "all").lower().strip()

        if use_planner:
            queries = await plan_research_queries(topic, max_queries=max_queries, category=cat)
        else:
            queries = decompose_deep_research_queries(topic, max_queries=max_queries)

        search_coros = []
        for q in queries:
            try:
                kwargs: dict[str, Any] = {
                    "category": cat,
                    "max_results": per_query_num,
                    "freshness": freshness,
                    "is_explicit": is_explicit,
                }
                if bypass_cache:
                    kwargs["bypass_cache"] = True
                search_coros.append(self.search(q, **kwargs))
            except TypeError:
                search_coros.append(self.search(q, category=cat, max_results=per_query_num))

        responses_raw = await asyncio.gather(*search_coros, return_exceptions=True)
        # Hybrid deep arXiv: only pull structured Atom abstracts if none of the parallel searches already hit arXiv
        providers_used: list[str] = []
        valid_responses: list[SearchResponse] = []
        already_queried_arxiv = any(
            isinstance(r, SearchResponse) and r.provider == "arxiv" and r.results
            for r in responses_raw
        )
        if cat == "arxiv" and use_planner and not already_queried_arxiv and getattr(settings, "SEARCH_ENABLE_NATIVE_ARXIV", True):
            try:
                ax_extra = await arxiv_provider.search(queries[0], category="arxiv", max_results=per_query_num, freshness=freshness)
                if ax_extra.results:
                    valid_responses.append(ax_extra)
                    providers_used.append("arxiv")
            except Exception as exc:
                logger.debug(f"Hybrid deep arXiv supplement skipped: {exc}")

        search_calls = sum(1 if isinstance(r, Exception) else r.search_calls for r in responses_raw)
        errors = [r.error for r in responses_raw if isinstance(r, SearchResponse) and r.error]
        quota_exhausted = any(isinstance(r, SearchResponse) and getattr(r, "quota_exhausted", False) for r in responses_raw)
        if any(isinstance(r, Exception) for r in responses_raw):
            errors.append("A research search request failed.")
        for r in responses_raw:
            if isinstance(r, SearchResponse):
                valid_responses.append(r)
                if r.provider and r.provider not in providers_used:
                    providers_used.append(r.provider)

        ordered_candidates, by_url = await asyncio.to_thread(fuse_and_rank_results, valid_responses, max_per_domain=2)
        all_urls = [url for url, _ in ordered_candidates]

        # Retry an empty result set once; authentication/outage/quota failures are not retried.
        if not ordered_candidates and not errors:
            seed_q = queries[0] if queries else _strip_conversational_wrappers(topic)
            fallback_q = f"{seed_q} overview"
            if fallback_q in queries:
                fallback_q = f"{seed_q} info"
            retry_kwargs: dict[str, Any] = {
                "category": cat,
                "max_results": per_query_num,
                "freshness": freshness,
                "is_explicit": is_explicit,
            }
            if bypass_cache:
                retry_kwargs["bypass_cache"] = True
            try:
                response = await self.search(fallback_q, **retry_kwargs)
            except TypeError:
                response = await self.search(fallback_q, category=cat, max_results=per_query_num)
            search_calls += response.search_calls
            queries.append(fallback_q)
            if response.error:
                errors.append(response.error)
                if getattr(response, "quota_exhausted", False):
                    quota_exhausted = True
            valid_responses.append(response)
            ordered_candidates, by_url = await asyncio.to_thread(fuse_and_rank_results, valid_responses, max_per_domain=2)
            all_urls = [url for url, _ in ordered_candidates]

        all_from_cache = bool(valid_responses) and all(r.from_cache for r in valid_responses if r.results or not r.error) and search_calls == 0

        # Fetch primary batch (fetch larger 30k pre-excerpt so late sections aren't truncated before ranking)
        fetch_pre_cap = 30000
        initial_urls = all_urls[:max_pages]
        fetched_by_url: dict[str, FetchResult] = {}
        attempted_fetches = 0

        if initial_urls and max_pages > 0:
            fetched = await self.fetch_many(initial_urls, max_chars_per_page=fetch_pre_cap, max_pages=max_pages)
            attempted_fetches += len(initial_urls)
            for fr in fetched:
                fetched_by_url[fr.url] = fr

            # Backfill failed fetches from spare ranked candidates (when explicitly permitted by effective_attempts)
            success_count = sum(1 for fr in fetched_by_url.values() if fr.success and fr.content.strip())
            spare_budget = min(effective_attempts - attempted_fetches, max_pages - success_count)
            if spare_budget > 0:
                spare_urls = [u for u in all_urls[max_pages:] if _is_fetch_candidate(u)][:spare_budget]
                if spare_urls:
                    extra = await self.fetch_many(spare_urls, max_chars_per_page=fetch_pre_cap, max_pages=spare_budget)
                    attempted_fetches += len(spare_urls)
                    for fr in extra:
                        fetched_by_url[fr.url] = fr

        # Build evidence items: prioritize successfully fetched pages, then fill remaining slots with snippets
        chosen_urls: list[str] = []
        for u in all_urls:
            fr = fetched_by_url.get(u)
            if fr and fr.success and fr.content.strip() and len(chosen_urls) < max_pages:
                chosen_urls.append(u)
        for u in initial_urls:
            if u not in chosen_urls and len(chosen_urls) < max_pages:
                chosen_urls.append(u)

        evidence: list[EvidenceItem] = []
        citations: list[str] = []
        blocks: list[str] = []
        fetched_urls: list[str] = []
        accumulated = 0
        degraded = False

        serp_extras = _format_serp_extras(valid_responses)
        if serp_extras:
            blocks.extend(serp_extras)

        for idx, url in enumerate(chosen_urls, start=1):
            result = by_url[url]
            page = fetched_by_url.get(url)
            excerpt = extract_evidence_excerpt(page.content, topic, max_chars=5000) if page and page.success else ""
            verified = bool(excerpt)
            if verified:
                fetched_urls.append(url)
            else:
                degraded = True
                excerpt = result.snippet or ""
            excerpt = excerpt[:max(0, total_char_limit - accumulated)]
            if not excerpt:
                continue
            title = result.title[:200]
            date_tag = f" | Published: {result.published_at}" if result.published_at else ""
            evidence.append(EvidenceItem(
                claim=title,
                source_url=url,
                source_title=title,
                excerpt=excerpt,
                fetched=verified,
                published_at=result.published_at,
            ))
            citations.append(f"• [{title[:60]}]({url})" + (f" ({result.published_at})" if result.published_at else "") + (" (search snippet only)" if not verified else ""))
            label = "FETCHED PAGE" if verified else "SEARCH SNIPPET ONLY"
            blocks.append(f"--- [S{idx}] {label}: {title}{date_tag} ({url}) ---\n{excerpt}")
            accumulated += len(excerpt)

        context = ("### 📑 Multi-Source Web Research Evidence:\n" + "\n\n".join(blocks))[:total_char_limit] if blocks else ""
        return ResearchResult(
            topic=topic,
            queries=queries,
            evidence=evidence,
            citations=citations,
            context_text=context,
            total_chars=accumulated,
            degraded=degraded,
            from_cache=all_from_cache,
            error="; ".join(dict.fromkeys(errors)) if errors and not evidence else None,
            search_calls=search_calls,
            pages_fetched=len(fetched_urls),
            all_urls=all_urls,
            fetched_urls=fetched_urls,
            attempted_fetches=attempted_fetches,
            freshness=freshness,
            quota_exhausted=quota_exhausted,
            providers_used=providers_used,
        )

    # Composite: search + fetch (Quick or Deep research)

    async def search_and_fetch(
        self,
        query: str,
        category: str = "all",
        max_results: int | None = None,
        fetch_top_n: int = 2,
        max_chars_per_page: int = 3500,
        freshness: str | None = None,
        is_explicit: bool = True,
        use_planner: bool = False,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Combined search + parallel page fetch.

        If fetch_top_n > 2, delegates to deep_research (with backfill & 10-result fusion).
        If fetch_top_n <= 2, executes Quick Research (1 query, top 2 pages).
        """
        cat = (category or "all").lower().strip()
        if fetch_top_n > 2:
            target_pages = min(fetch_top_n, 5)
            max_q = max(1, min(int(getattr(settings, "AUTO_SEARCH_MAX_CALLS_DEEP", 3)), 3))
            num_per_q = max(1, min(int(getattr(settings, "SERPER_QUERY_NUM_RESULTS", 10)), 10))
            res = await self.deep_research(
                topic=query,
                category=cat,
                max_queries=max_q,
                max_pages=target_pages,
                freshness=freshness,
                is_explicit=is_explicit,
                use_planner=use_planner,
                max_fetch_attempts=min(target_pages + 3, 8),
                candidate_num_results=num_per_q,
                bypass_cache=bypass_cache,
            )
            return {
                "query": query,
                "optimized_query": res.queries[0] if res.queries else query,
                "queries": res.queries,
                "category": cat,
                "results": [
                    {
                        "title": ev.source_title,
                        "url": ev.source_url,
                        "snippet": ev.excerpt[:200],
                        "published_at": ev.published_at,
                    }
                    for ev in res.evidence
                ],
                "sources": [
                    {
                        "title": ev.source_title,
                        "url": ev.source_url,
                        "published_at": ev.published_at,
                        "fetched": ev.fetched,
                    }
                    for ev in res.evidence
                ],
                "all_urls": res.all_urls,
                "fetched_urls": res.fetched_urls,
                "roamed_pages": [
                    {
                        "title": ev.source_title,
                        "url": ev.source_url,
                        "content": ev.excerpt,
                        "fetched": ev.fetched,
                        "published_at": ev.published_at,
                    }
                    for ev in res.evidence
                ],
                "context_text": res.context_text,
                "citations": res.citations,
                "provider": "+".join(res.providers_used) if res.providers_used else "serper",
                "from_cache": res.from_cache,
                "degraded": res.degraded,
                "error": res.error,
                "quota_exhausted": res.quota_exhausted,
                "search_calls": res.search_calls,
                "pages_fetched": res.pages_fetched,
                "attempted_fetches": res.attempted_fetches,
                "freshness": res.freshness,
            }

        # Quick Research: 1 query (requesting up to 10 candidates for better filtering), top 2 pages
        n = max(1, min(int(max_results or getattr(settings, "SERPER_QUERY_NUM_RESULTS", 10)), 10))
        cleaned_queries = optimize_queries(query, max_queries=1)
        primary_q = cleaned_queries[0] if cleaned_queries else query

        search_resp = await self.search(
            primary_q,
            category=cat,
            max_results=n,
            freshness=freshness,
            is_explicit=is_explicit,
            bypass_cache=bypass_cache,
        )

        citations = []
        for r in search_resp.results[:5]:
            label = (r.title[:60] + "...") if len(r.title) > 60 else r.title
            date_suffix = f" ({r.published_at})" if r.published_at else ""
            citations.append(f"• [{label}]({r.url}){date_suffix}")

        fetched_pages = []
        fetch_top_n = max(0, min(fetch_top_n, 2))
        fetch_candidates = [r.url for r in search_resp.results if r.url and _is_fetch_candidate(r.url)][:fetch_top_n]
        if fetch_candidates:
            fetch_results = await self.fetch_many(
                fetch_candidates,
                max_chars_per_page=max(max_chars_per_page, 16000),
            )
            results_by_url = {r.url: r for r in search_resp.results}
            for fr in fetch_results:
                sr = results_by_url.get(fr.url)
                title = sr.title if sr else fr.url
                pub_at = sr.published_at if sr else None
                if fr.success and len(fr.content.strip()) >= 20:
                    excerpt = extract_evidence_excerpt(fr.content, query, max_chars=max_chars_per_page)
                    fetched_pages.append({
                        "title": title,
                        "url": fr.url,
                        "content": excerpt,
                        "fetched": True,
                        "published_at": pub_at,
                    })
                elif sr and sr.snippet:
                    fetched_pages.append({
                        "title": title,
                        "url": fr.url,
                        "content": sr.snippet,
                        "fetched": False,
                        "published_at": pub_at,
                    })

        context_blocks = []
        serp_extras = _format_serp_extras([search_resp])
        if fetched_pages:
            context_blocks.append("### 📑 Full-Page Web Research Context:")
            context_blocks.extend(serp_extras)
            for idx, p in enumerate(fetched_pages, start=1):
                date_tag = f" | Published: {p['published_at']}" if p.get("published_at") else ""
                label = "FETCHED PAGE" if p["fetched"] else "SEARCH SNIPPET ONLY"
                context_blocks.append(f"--- [S{idx}] {label}: {p['title']}{date_tag} ({p['url']}) ---\n{p['content']}\n")
        elif search_resp.results or serp_extras:
            context_blocks.append("### 🌐 Live Web Search Snippets:")
            context_blocks.extend(serp_extras)
            for idx, r in enumerate(search_resp.results[:5], start=1):
                date_tag = f" [{r.published_at}]" if r.published_at else ""
                context_blocks.append(f"• [S{idx}] **{r.title}**{date_tag} ({r.url}):\n  {r.snippet}")

        return {
            "query": query,
            "optimized_query": primary_q,
            "queries": [primary_q],
            "category": cat,
            "results": [
                {
                    "title": r.title,
                    "url": r.url,
                    "snippet": r.snippet,
                    "published_at": r.published_at,
                }
                for r in search_resp.results
            ],
            "sources": [
                {
                    "title": r.title,
                    "url": r.url,
                    "published_at": r.published_at,
                    "fetched": any(p["url"] == r.url and p["fetched"] for p in fetched_pages),
                }
                for r in search_resp.results[:10]
                if r.url
            ],
            "all_urls": [r.url for r in search_resp.results if r.url],
            "fetched_urls": [p["url"] for p in fetched_pages if p["fetched"]],
            "roamed_pages": fetched_pages,
            "context_text": "\n".join(context_blocks),
            "citations": citations,
            "provider": search_resp.provider,
            "from_cache": search_resp.from_cache,
            "degraded": any(not p["fetched"] for p in fetched_pages),
            "quota_exhausted": search_resp.quota_exhausted,
            "search_calls": search_resp.search_calls,
            "pages_fetched": sum(p["fetched"] for p in fetched_pages),
            "attempted_fetches": len(fetch_candidates),
            "freshness": search_resp.freshness,
            "error": search_resp.error,
        }


# Module-level singleton
search_service = SearchService()
