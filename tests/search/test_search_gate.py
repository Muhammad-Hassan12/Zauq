"""Unit tests for the 3-tier autonomous internet access gate."""

from __future__ import annotations
import asyncio
import pytest
from unittest.mock import AsyncMock

from backend.config import settings
from backend.search.gate import decide_search, infer_freshness, strip_code_segments


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt",
    [
        "hi",
        "Hey Zauq!",
        "how are you doing today?",
        "Write a Python function for binary search",
        "How do I update a dict in Python?",
        "Fix this underscore bug in my regex match",
        "Calculate the total price of items in a cart",
        "Compare list vs tuple time complexity analysis",
        "```python\ndef search():\n    return 'latest news today'\n```",
    ],
)
async def test_tier0_skips_non_live_prompts(monkeypatch, prompt):
    monkeypatch.setattr(settings, "AUTO_SEARCH_MODE", "smart")
    classifier = AsyncMock(return_value='{"action":"quick_search","query":"should not run"}')
    decision = await decide_search(prompt, classifier_fn=classifier)
    assert decision.action == "none"
    assert not decision.should_search
    classifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_url_only_prompt_fetches_without_serper(monkeypatch):
    monkeypatch.setattr(settings, "AUTO_SEARCH_MODE", "smart")
    classifier = AsyncMock()
    decision = await decide_search("Please summarize https://example.com/article", classifier_fn=classifier)
    assert decision.action == "fetch_only"
    assert not decision.should_search
    classifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_tier1_explicit_and_live_triggers(monkeypatch):
    monkeypatch.setattr(settings, "AUTO_SEARCH_MODE", "smart")
    d1 = await decide_search("Please search the web for FastAPI lifespan hooks")
    assert d1.action == "quick_search"
    assert d1.source == "tier1"

    d2 = await decide_search("What is the weather in Lahore today?")
    assert d2.action == "quick_search"
    assert d2.freshness == "day"

    d3 = await decide_search("Give me today's breaking news on AI")
    assert d3.action == "quick_search"
    assert d3.category == "news"
    assert d3.freshness == "day"

    d4 = await decide_search("Do a deep research on microgravity combustion")
    assert d4.action == "deep_search"
    assert d4.source == "tier1"


@pytest.mark.asyncio
async def test_tier2_classifier_decisions_and_fail_closed(monkeypatch):
    monkeypatch.setattr(settings, "AUTO_SEARCH_MODE", "smart")
    monkeypatch.setattr(settings, "AUTO_SEARCH_CLASSIFIER_ENABLED", True)

    d_yes = await decide_search(
        "Did Anthropic release a new Claude model this month?",
        classifier_fn=AsyncMock(return_value='{"action":"quick_search","query":"Anthropic new Claude model","category":"news","freshness":"month","reason":"post-cutoff"}'),
    )
    assert d_yes.action == "quick_search"
    assert d_yes.query == "Anthropic new Claude model"
    assert d_yes.category == "news"
    assert d_yes.freshness == "month"
    assert d_yes.source == "tier2"

    d_no = await decide_search(
        "Who invented the HTTP protocol?",
        classifier_fn=AsyncMock(return_value='{"action":"none","query":"","category":"all","freshness":"none","reason":"stable fact"}'),
    )
    assert d_no.action == "none"

    # Malformed JSON fails closed
    d_bad = await decide_search(
        "Is Pydantic v3 released yet?",
        classifier_fn=AsyncMock(return_value="not json at all"),
    )
    assert d_bad.action == "none"
    assert d_bad.reason == "classifier_fail_closed"

    # Timeout fails closed
    monkeypatch.setattr(settings, "AUTO_SEARCH_CLASSIFIER_TIMEOUT_SECONDS", 0.5)

    async def slow(_):
        await asyncio.sleep(2.0)
        return '{"action":"quick_search"}'

    d_timeout = await decide_search("Is FastAPI v2 out yet?", classifier_fn=slow)
    assert d_timeout.action == "none"
    assert d_timeout.reason == "classifier_fail_closed"


@pytest.mark.asyncio
async def test_explicit_disable_and_modes(monkeypatch):
    d_off = await decide_search("breaking news today", enable_web_search=False)
    assert d_off.action == "none"
    assert d_off.source == "explicit"

    monkeypatch.setattr(settings, "AUTO_SEARCH_MODE", "off")
    d_mode_off = await decide_search("breaking news today")
    assert d_mode_off.action == "none"
    assert d_mode_off.source == "off"

    # Explicit /search bypasses AUTO_SEARCH_MODE=off
    d_explicit = await decide_search("quantum computing", enable_web_search=True, deep_search=True)
    assert d_explicit.action == "deep_search"
    assert d_explicit.source == "explicit"

    monkeypatch.setattr(settings, "AUTO_SEARCH_MODE", "strict")
    classifier = AsyncMock()
    d_strict = await decide_search("Who is the current CTO of OpenAI?", classifier_fn=classifier)
    # Tier 1 matches 'current cto'?: not in list, so strict skips without calling Tier 2
    assert d_strict.action == "none"
    classifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_attachment_only_question_skips_auto_search(monkeypatch):
    monkeypatch.setattr(settings, "AUTO_SEARCH_MODE", "smart")
    classifier = AsyncMock()
    d = await decide_search(
        "What is the pricing listed in this PDF?",
        has_attachments=True,
        classifier_fn=classifier,
    )
    assert d.action == "none"
    assert d.reason == "attachment_only_question"
    classifier.assert_not_awaited()


def test_strip_code_and_infer_freshness():
    assert "latest" not in strip_code_segments("Fix `latest` in ```py\nlatest news\n``` code")
    assert infer_freshness("news today") == "day"
    assert infer_freshness("releases this week") == "week"
    assert infer_freshness("recent updates this month") == "month"
    assert infer_freshness("latest release 2026") == "year"
    assert infer_freshness("what is photosynthesis") is None
