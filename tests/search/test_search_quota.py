"""Unit tests for Serper daily quota tracking and explicit-search reserve pool."""

from __future__ import annotations
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.config import settings
from backend.search.quota import SerperQuotaTracker
from backend.search.providers.serper import SerperProvider
from backend.search.service import SearchService
from backend.search.models import SearchResponse, SearchResult


def test_quota_reserve_blocks_auto_before_explicit(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "SERPER_DAILY_CALL_LIMIT", 10)
    monkeypatch.setattr(settings, "SERPER_AUTO_RESERVE_PERCENT", 20)  # 8 auto / 2 explicit reserve
    tracker = SerperQuotaTracker(persist_path=tmp_path / "quota.json", use_default_path=False)

    for _ in range(8):
        ok, _, _ = tracker.check(is_explicit=False)
        assert ok is True
        tracker.record(1)

    # Auto is blocked at 8/8
    ok_auto, rem_auto, reason = tracker.check(is_explicit=False)
    assert ok_auto is False
    assert rem_auto == 0
    assert "reserved" in (reason or "").lower()

    # Explicit /search still gets the remaining 2 calls
    ok_exp, rem_exp, _ = tracker.check(is_explicit=True)
    assert ok_exp is True
    assert rem_exp == 2
    tracker.record(2)

    ok_exp2, _, reason2 = tracker.check(is_explicit=True)
    assert ok_exp2 is False
    assert "limit reached" in (reason2 or "").lower()

    # Persists across reloads
    reloaded = SerperQuotaTracker(persist_path=tmp_path / "quota.json", use_default_path=False)
    snap = reloaded.snapshot()
    assert snap["used"] == 10
    assert snap["remaining_total"] == 0
    assert snap["remaining_auto"] == 0


def test_quota_zero_means_unlimited(monkeypatch):
    monkeypatch.setattr(settings, "SERPER_DAILY_CALL_LIMIT", 0)
    tracker = SerperQuotaTracker(use_default_path=False)
    tracker.record(500)
    ok, rem, reason = tracker.check(is_explicit=False)
    assert ok is True
    assert rem == -1
    assert reason is None


@pytest.mark.asyncio
async def test_serper_provider_respects_quota_and_cache_hits_are_free(monkeypatch):
    monkeypatch.setattr(settings, "SERPER_DAILY_CALL_LIMIT", 1)
    monkeypatch.setattr(settings, "SERPER_AUTO_RESERVE_PERCENT", 0)
    from backend.search import quota as quota_mod
    from backend.search.cache import search_cache
    search_cache.clear()
    quota_mod.serper_quota.reset()

    provider = SerperProvider(api_key="fake_key")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "organic": [{"title": "Example", "link": "https://example.com/a", "snippet": "Text", "date": "2026-01-10"}],
        "answerBox": {"answer": "42"},
    }

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        svc = SearchService(provider=provider)
        r1 = await svc.search("unique quota test query", max_results=5)
        assert len(r1.results) == 1
        assert r1.results[0].published_at == "2026-01-10"
        assert r1.answer_box == {"answer": "42"}

        # Cache hit must succeed without spending another credit
        r2 = await svc.search("unique quota test query", max_results=5)
        assert r2.from_cache is True
        assert r2.search_calls == 0

        # New uncached query hits daily cap cleanly
        r3 = await svc.search("second uncached quota query", max_results=5)
        assert r3.quota_exhausted is True
        assert r3.results == []
        assert r3.search_calls == 0
        assert mock_client.post.await_count == 1
    quota_mod.serper_quota.reset()
