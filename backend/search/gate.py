"""3-tier autonomous internet access gate for Zauq.

Minimizes Serper API consumption by deciding *when* live web access is truly needed:
- Tier 0 (fast-skip, 0 LLM / 0 Serper): explicit disable, greetings, code/math/writing,
  attachment-only questions, and pure URL-inspection prompts (fetch_only).
- Tier 1 (deterministic, 0 LLM): unambiguous explicit search commands or live/real-time phrases
  using word-boundary regexes on code-stripped text.
- Tier 2 (micro-classifier, fail-closed): cheap JSON LLM call only for borderline factual,
  release, or current-status questions. Errors/timeouts default to 'none'.
"""

from __future__ import annotations
import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from backend.config import settings
from backend.search.service import extract_urls, should_deep_search, should_search

logger = logging.getLogger("zauq.search.gate")

SearchAction = Literal["none", "fetch_only", "quick_search", "deep_search"]
_VALID_ACTIONS = frozenset({"none", "fetch_only", "quick_search", "deep_search"})
_VALID_CATEGORIES = frozenset({"all", "github", "arxiv", "docs", "wikipedia", "news"})
_VALID_FRESHNESS = frozenset({"none", "day", "week", "month", "year"})

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

_GREETING_OR_ACK_RE = re.compile(
    r"^\s*(?:hey|hi|hello|yo|salam|assalam\w*|hola|sup|gm|gn|thanks?|thank\s+you|thx|ok(?:ay)?|"
    r"cool|nice|great|awesome|bye|goodbye|how\s+are\s+you(?:\s+doing)?(?:\s+today)?|"
    r"what'?s\s+up|good\s+(?:morning|afternoon|evening|night))"
    r"(?:\s+(?:zauq|bro|dude|buddy|bot|there|friend))?[\s!.,?]*$",
    re.IGNORECASE,
)

_EXPLICIT_WEB_RE = re.compile(
    r"\b(?:search\s+(?:the\s+web|the\s+internet|online|google|for\s+me)|"
    r"look\s+(?:it\s+|this\s+|that\s+)?up(?:\s+(?:online|on\s+the\s+web|on\s+google))?|"
    r"google\s+(?:it|this|that|for)|check\s+online|browse\s+the\s+web|"
    r"find\s+(?:info(?:rmation)?\s+)?online|search\s+online|verify\s+online|"
    r"fetch\s+(?:from\s+)?the\s+web|latest\s+from\s+the\s+web)\b",
    re.IGNORECASE,
)

_UNAMBIGUOUS_LIVE_RE = re.compile(
    r"\b(?:weather\s+(?:in|for|at|today|tomorrow)|forecast\s+for|"
    r"(?:stock|share|crypto|bitcoin|btc|eth|ethereum|gold)\s+price|"
    r"exchange\s+rate|live\s+score|who\s+won\b|breaking\s+news|"
    r"latest\s+news|today'?s\s+news|news\s+(?:about|on|today|from)|"
    r"current\s+(?:ceo|president|prime\s+minister|chancellor|pope|weather|price|version\s+of|release\s+of|head\s+coach)|"
    r"(?:latest|newest)\s+(?:stable\s+)?(?:version|release)\s+of|"
    r"what\s+happened\s+(?:today|yesterday|this\s+week))\b",
    re.IGNORECASE,
)

_NEWS_CUE_RE = re.compile(
    r"\b(?:breaking\s+news|latest\s+news|today'?s\s+news|news\s+(?:about|on|today|from)|what\s+happened\s+(?:today|yesterday|this\s+week))\b",
    re.IGNORECASE,
)

_CODE_OR_GENERAL_TASK_RE = re.compile(
    r"\b(?:write\s+(?:a|an|me)\s+(?:python|js|javascript|ts|typescript|bash|sql|c\+\+|java|go|rust|function|script|class|code|regex|essay|poem|story|email)|"
    r"debug\s+this|fix\s+(?:this|my)\s+(?:code|bug|error|traceback)|refactor|unit\s+test|"
    r"binary\s+search|linear\s+search|depth[- ]first\s+search|breadth[- ]first\s+search|"
    r"time\s+complexity|space\s+complexity|regex\s+match|underscore|dict(?:ionary)?|"
    r"translate\s+this|proofread|rephrase|grammar|summarize\s+this|explain\s+this\s+code|"
    r"pseudocode|calculate\s+the|solve\s+this\s+equation)\b",
    re.IGNORECASE,
)

_BORDERLINE_FACTUAL_RE = re.compile(
    r"(?:^(?:who|when|where|which|did|has|have|is|are|was)\b|"
    r"\b(?:released?|release\s+date|changelog|announced|launched|acquired|merger|"
    r"outage|down\s+right\s+now|cve-\d{4}|security\s+advisory|vulnerability|"
    r"pricing|cost\s+per|rate\s+limit|deprecated|still\s+maintained|"
    r"official\s+docs?|documentation\s+for|arxiv\s+paper|research\s+paper|"
    r"github\s+repo|benchmark|ceo\s+of|founder\s+of|winner\s+of|standings|schedule|"
    r"status\s+of|current(?:ly)?|recent(?:ly)?|202[5-9]|203\d)\b)",
    re.IGNORECASE,
)

_CLASSIFIER_SYSTEM_PROMPT = (
    "You decide whether a Discord AI assistant MUST access the live internet to answer accurately. "
    "Serper search credits are limited — default to \"none\" unless live, real-time, post-cutoff, "
    "or verifiable external facts are truly required. "
    "NEVER search for general coding, math, definitions, creative writing, greetings, or questions "
    "answerable from the user's message/attachment alone. "
    "Respond ONLY with valid JSON: "
    "{\"action\":\"none|quick_search|deep_search\",\"query\":\"concise search query\","
    "\"category\":\"all|github|arxiv|docs|wikipedia|news\","
    "\"freshness\":\"none|day|week|month|year\",\"reason\":\"short reason\"}"
)


@dataclass
class SearchDecision:
    action: SearchAction
    query: str = ""
    category: str = "all"
    freshness: str | None = None
    reason: str = ""
    source: str = "tier0"  # "explicit" | "tier0" | "tier1" | "tier2" | "legacy" | "off"

    @property
    def should_search(self) -> bool:
        return self.action in ("quick_search", "deep_search")


def strip_code_segments(text: str) -> str:
    """Remove fenced and inline code blocks before evaluating search triggers."""
    if not text:
        return ""
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def infer_freshness(text: str) -> str | None:
    """Infer an optional Serper tbs freshness filter from temporal language."""
    if not text:
        return None
    low = text.lower()
    if re.search(r"\b(?:today|today'?s|tonight|breaking|right\s+now|live\s+score|yesterday)\b", low):
        return "day"
    if re.search(r"\b(?:this\s+week|past\s+week|last\s+7\s+days)\b", low):
        return "week"
    if re.search(r"\b(?:this\s+month|past\s+month|last\s+30\s+days|recent(?:ly)?)\b", low):
        return "month"
    if re.search(r"\b(?:latest|newest|this\s+year|2026|2027)\b", low):
        return "year"
    return None


def _parse_classifier_json(raw: str, fallback_query: str) -> SearchDecision | None:
    if not raw:
        return None
    text = raw.strip()
    # Strip optional markdown code fences
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    brace = re.search(r"\{[\s\S]*\}", text)
    if not brace:
        return None
    try:
        obj = json.loads(brace.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    action = str(obj.get("action", "none")).lower().strip()
    if action not in _VALID_ACTIONS:
        return None
    category = str(obj.get("category", "all")).lower().strip()
    if category not in _VALID_CATEGORIES:
        category = "all"
    freshness = str(obj.get("freshness", "none")).lower().strip()
    if freshness not in _VALID_FRESHNESS or freshness == "none":
        freshness = None
    query = str(obj.get("query") or fallback_query).strip()[:200]
    reason = str(obj.get("reason") or "classifier").strip()[:120]
    return SearchDecision(
        action=action,  # type: ignore[arg-type]
        query=query if action in ("quick_search", "deep_search") else "",
        category=category,
        freshness=freshness,
        reason=reason,
        source="tier2",
    )


async def _default_classifier_call(user_text: str) -> str:
    """Cheap single-shot classifier call using Gemini fallback model when available."""
    if not settings.GEMINI_API_KEY:
        return ""
    from backend.models.gemini_client import GeminiClient
    client = GeminiClient()
    model = (getattr(settings, "GEMINI_FALLBACK_MODEL", "") or settings.GEMINI_DEFAULT_MODEL).strip()
    return await client.generate(
        messages=[{"role": "user", "content": user_text[:1000]}],
        model_name=model,
        system_prompt=_CLASSIFIER_SYSTEM_PROMPT,
        temperature=0.0,
        enable_search=False,
        thinking_enabled=False,
    )


async def decide_search(
    raw_user_text: str,
    *,
    enable_web_search: bool | None = None,
    deep_search: bool = False,
    search_query: str | None = None,
    search_category: str | None = "all",
    has_attachments: bool = False,
    allow_classifier: bool = True,
    classifier_fn: Callable[[str], Awaitable[str]] | None = None,
) -> SearchDecision:
    """Decide whether and how to access the internet for a request."""
    cat = (search_category or "all").lower().strip()
    if cat not in _VALID_CATEGORIES:
        cat = "all"

    # Explicit disable always wins
    if enable_web_search is False:
        return SearchDecision(action="none", reason="explicitly_disabled", source="explicit")

    # Explicit user request (/search, deep_search=True, search_query, or non-all category)
    if enable_web_search is True or deep_search or (search_query and search_query.strip()) or cat != "all":
        effective_q = (search_query or raw_user_text or "").strip()
        is_deep = bool(deep_search) or should_deep_search(effective_q)
        return SearchDecision(
            action="deep_search" if is_deep else "quick_search",
            query=effective_q,
            category=cat,
            freshness=infer_freshness(effective_q),
            reason="explicit_request",
            source="explicit",
        )

    mode = (getattr(settings, "AUTO_SEARCH_MODE", "smart") or "smart").lower().strip()
    if mode == "off":
        return SearchDecision(action="none", reason="auto_search_off", source="off")

    raw = (raw_user_text or "").strip()
    if len(raw) < 3:
        return SearchDecision(action="none", reason="too_short", source="tier0")

    cleaned = strip_code_segments(raw)
    if len(cleaned) < 3:
        return SearchDecision(action="none", reason="code_only", source="tier0")

    if mode == "legacy":
        if should_deep_search(cleaned):
            return SearchDecision(
                action="deep_search", query=cleaned, category=cat,
                freshness=infer_freshness(cleaned), reason="legacy_deep", source="legacy",
            )
        if should_search(cleaned):
            return SearchDecision(
                action="quick_search", query=cleaned, category=cat,
                freshness=infer_freshness(cleaned), reason="legacy_heuristic", source="legacy",
            )
        return SearchDecision(action="none", reason="legacy_skip", source="legacy")

    # ── Tier 0: Fast Skip ─────────────────────────────────────────────────────
    if _GREETING_OR_ACK_RE.match(cleaned):
        return SearchDecision(action="none", reason="greeting_or_ack", source="tier0")

    # ── Tier 1: High-Confidence Deterministic Triggers ────────────────────────
    if should_deep_search(cleaned):
        return SearchDecision(
            action="deep_search",
            query=cleaned,
            category="arxiv" if re.search(r"\barxiv\b", cleaned, re.I) else cat,
            freshness=infer_freshness(cleaned),
            reason="explicit_deep_trigger",
            source="tier1",
        )

    if _EXPLICIT_WEB_RE.search(cleaned):
        inferred_cat = "news" if _NEWS_CUE_RE.search(cleaned) else ("arxiv" if re.search(r"\barxiv\b", cleaned, re.I) else cat)
        return SearchDecision(
            action="quick_search",
            query=cleaned,
            category=inferred_cat,
            freshness=infer_freshness(cleaned),
            reason="explicit_web_trigger",
            source="tier1",
        )

    if _UNAMBIGUOUS_LIVE_RE.search(cleaned):
        inferred_cat = "news" if _NEWS_CUE_RE.search(cleaned) else cat
        return SearchDecision(
            action="quick_search",
            query=cleaned,
            category=inferred_cat,
            freshness=infer_freshness(cleaned) or ("day" if inferred_cat == "news" else None),
            reason="unambiguous_live_cue",
            source="tier1",
        )

    # Pure URL inspection skips Serper credits entirely (direct fetch only)
    if extract_urls(cleaned):
        return SearchDecision(action="fetch_only", query=cleaned, reason="url_inspection_only", source="tier0")

    if mode == "strict":
        return SearchDecision(action="none", reason="strict_mode_skip", source="tier0")

    # Skip code/math/writing tasks and attachment-only questions unless Tier 1 matched
    if _CODE_OR_GENERAL_TASK_RE.search(cleaned):
        return SearchDecision(action="none", reason="general_code_or_writing_task", source="tier0")

    if has_attachments:
        return SearchDecision(action="none", reason="attachment_only_question", source="tier0")

    # ── Tier 2: Fail-Closed Micro-Classifier for Borderline Factual Queries ──
    if (
        allow_classifier
        and getattr(settings, "AUTO_SEARCH_CLASSIFIER_ENABLED", True)
        and _BORDERLINE_FACTUAL_RE.search(cleaned)
    ):
        fn = classifier_fn or _default_classifier_call
        if classifier_fn is None and not settings.GEMINI_API_KEY:
            return SearchDecision(action="none", reason="classifier_no_key", source="tier2")
        timeout = max(0.5, float(getattr(settings, "AUTO_SEARCH_CLASSIFIER_TIMEOUT_SECONDS", 4.0) or 4.0))
        try:
            raw_decision = await asyncio.wait_for(fn(cleaned), timeout=timeout)
            parsed = _parse_classifier_json(raw_decision, fallback_query=cleaned)
            if parsed is not None:
                return parsed
        except Exception as exc:
            logger.debug(f"Auto-search classifier failed closed ({type(exc).__name__}): {exc}")
        return SearchDecision(action="none", reason="classifier_fail_closed", source="tier2")

    return SearchDecision(action="none", reason="no_live_need", source="tier0")
