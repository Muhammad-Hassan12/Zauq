"""Regression tests for P0/P1/P2 search & deep research upgrades."""

from __future__ import annotations
import socket
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks

from backend.chat.context_builder import ChatContext
from backend.chat.orchestrator import ChatOrchestrator
from backend.config import settings
from backend.search import fetcher
from backend.search.cache import fetch_cache, search_cache
from backend.search.citations import canonicalize_url, validate_citations
from backend.search.models import FetchResult, SearchResponse, SearchResult
from backend.search.providers.arxiv import extract_arxiv_id, parse_arxiv_atom, should_prefer_arxiv_api
from backend.search.providers.serper import SerperProvider
from backend.search.service import (
    SearchService,
    decompose_deep_research_queries,
    extract_evidence_excerpt,
    fuse_and_rank_results,
)
from bot.commands.search_slash import _split_markdown_safe


def test_canonicalize_url_and_citation_matching():
    u1 = "https://www.Example.com/docs/page/?utm_source=x&b=2&a=1#section"
    u2 = "http://example.com/docs/page?a=1&b=2"
    assert canonicalize_url(u1) == canonicalize_url(u2)
    assert canonicalize_url("https://arxiv.org/pdf/2401.12345v2.pdf") == "https://arxiv.org/abs/2401.12345"

    ans = "[Docs](http://example.com/docs/page/?utm_source=bot#top) [Fake](https://evil.example/x)"
    checked = validate_citations(ans, {"https://www.example.com/docs/page"})
    assert "[Docs](http://example.com/docs/page/?utm_source=bot#top)" in checked
    assert "Fake (unverified source omitted)" in checked


def test_rrf_fusion_domain_diversity_and_skip_social(monkeypatch):
    monkeypatch.setattr("backend.search.service.is_safe_public_url", lambda url: True)
    r1 = SearchResponse(
        query="q1",
        results=[
            SearchResult("A1", "https://same.com/1", "s1"),
            SearchResult("A2", "https://same.com/2", "s2"),
            SearchResult("A3", "https://same.com/3", "s3"),
            SearchResult("Social", "https://x.com/post/1", "tweet"),
        ],
    )
    r2 = SearchResponse(
        query="q2",
        results=[
            SearchResult("Shared", "https://other.org/shared", "shared"),
            SearchResult("A2 dup", "https://www.same.com/2?utm_source=g", "longer snippet"),
        ],
    )
    ordered, _ = fuse_and_rank_results([r1, r2], max_per_domain=2)
    top3_urls = [u for u, _ in ordered[:3]]
    # Third same.com page and x.com login wall are pushed behind diverse primary hosts
    assert "https://other.org/shared" in top3_urls
    assert "https://same.com/3" not in top3_urls
    assert "https://x.com/post/1" not in top3_urls


def test_domain_neutral_decomposition_has_no_software_bias():
    qs = decompose_deep_research_queries("Mediterranean diet heart health", max_queries=3)
    assert qs[0] == "Mediterranean diet heart health"
    assert not any("architecture" in q.lower() or "benchmarks" in q.lower() for q in qs)


def test_unicode_excerpt_and_tight_boilerplate():
    text = (
        "# OAuth Authentication\n\n"
        "Accept all cookies to continue.\n\n"
        "Users must log in with OAuth 2.0 before subscribing to the event stream.\n\n"
        "موسم گرما میں پانی کا زیادہ استعمال ضروری ہے۔\n"
    )
    excerpt = extract_evidence_excerpt(text, query="OAuth log in پانی", max_chars=2000)
    assert "Accept all cookies" not in excerpt
    assert "Users must log in with OAuth 2.0" in excerpt
    assert "پانی" in excerpt


def test_readable_html_preserves_paragraphs_and_drops_nav():
    html = (
        "<html><head><style>.a{color:red}</style><script>alert(1)</script></head>"
        "<body><nav>Home | Pricing | Login</nav>"
        "<h1>FastAPI &amp; Async</h1>"
        "<p>First paragraph explains concurrency.</p>"
        "<p>Second paragraph covers benchmarks.</p>"
        "<footer>Copyright 2026</footer></body></html>"
    )
    out = fetcher.extract_readable_html(html)
    assert "alert(1)" not in out
    assert "Pricing" not in out
    assert "Copyright 2026" not in out
    assert "# FastAPI & Async" in out
    assert "\n\n" in out
    assert "First paragraph" in out
    assert "Second paragraph" in out


def test_soft_error_detection():
    assert fetcher.is_soft_error_page("Just a moment... Checking your browser before accessing") is True
    assert fetcher.is_soft_error_page("403 Forbidden - Access Denied") is True
    assert fetcher.is_soft_error_page("FastAPI is a modern Python web framework. " * 20) is False


@pytest.mark.asyncio
async def test_multi_ip_connect_fallback_and_jina_circuit_breaker(monkeypatch):
    # First public IP fails to connect; second public IP succeeds
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a: [
            (10, 1, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0)),
            (2, 1, 6, "", ("93.184.216.34", 443)),
        ],
    )
    attempts = []

    class Resp:
        status_code = 200
        headers = {"content-type": "text/plain"}

        async def aiter_raw(self, **kwargs):
            yield b"Hello public web"

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            attempts.append(url.host)
            if url.host.startswith("2606:"):
                raise httpx.ConnectError("IPv6 unreachable")
            yield Resp()

    monkeypatch.setattr(fetcher.httpx, "AsyncClient", lambda **kw: Client())
    status, _, body = await fetcher._bounded_get("https://example.com/ok", 2.0)
    assert status == 200
    assert body == "Hello public web"
    assert attempts == ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"]

    # Circuit breaker opens after threshold failures
    fetcher.reset_jina_circuit_breaker()
    monkeypatch.setattr(settings, "JINA_CIRCUIT_BREAKER_THRESHOLD", 2)
    monkeypatch.setattr(settings, "JINA_CIRCUIT_BREAKER_COOLDOWN_SECONDS", 120)
    monkeypatch.setattr(fetcher, "_bounded_get_bytes", AsyncMock(return_value=(429, {}, b"")))
    _, err1 = await fetcher._fetch_via_jina("https://example.com/1", 1000)
    _, err2 = await fetcher._fetch_via_jina("https://example.com/2", 1000)
    _, err3 = await fetcher._fetch_via_jina("https://example.com/3", 1000)
    assert err1 == "jina_http_429"
    assert err2 == "jina_http_429"
    assert err3 == "jina_circuit_open"
    fetcher.reset_jina_circuit_breaker()


@pytest.mark.asyncio
async def test_fetch_cache_reuses_successful_page(monkeypatch):
    fetch_cache.clear()
    fetcher.reset_jina_circuit_breaker()
    monkeypatch.setattr(fetcher, "is_safe_public_url_async", AsyncMock(return_value=True))
    jina_mock = AsyncMock(return_value=("Cached readable article content " * 5, None))
    monkeypatch.setattr(fetcher, "_fetch_via_jina", jina_mock)

    r1 = await fetcher.fetch_url("https://example.com/cached-article", max_chars=2000)
    r2 = await fetcher.fetch_url("https://example.com/cached-article", max_chars=2000)
    assert r1.success is True and r1.from_cache is False
    assert r2.success is True and r2.from_cache is True
    assert jina_mock.await_count == 1
    fetch_cache.clear()


@pytest.mark.asyncio
async def test_deep_research_backfills_failed_fetches(monkeypatch):
    monkeypatch.setattr("backend.search.service.is_safe_public_url", lambda url: True)
    serper_mock = AsyncMock(spec=SerperProvider)
    serper_mock.available = True
    serper_mock.search.return_value = SearchResponse(
        query="q",
        results=[
            SearchResult(f"Page {i}", f"https://host{i}.example/p", f"Snippet {i}")
            for i in range(6)
        ],
    )
    svc = SearchService(provider=serper_mock)

    async def fake_fetch_many(urls, **kwargs):
        out = []
        for u in urls:
            if "host0.example" in u:
                out.append(FetchResult(u, False, error="403"))
            else:
                out.append(FetchResult(u, True, content=f"# Good content from {u}\nDetailed findings."))
        return out

    with patch.object(svc, "fetch_many", new_callable=AsyncMock, side_effect=fake_fetch_many):
        res = await svc.deep_research("topic", max_pages=3, max_fetch_attempts=5)
    assert res.pages_fetched == 3
    assert res.attempted_fetches == 4
    assert all(ev.fetched for ev in res.evidence)
    assert "https://host0.example/p" in res.all_urls
    assert "https://host0.example/p" not in res.fetched_urls


def test_arxiv_parser_and_hybrid_routing():
    assert extract_arxiv_id("https://arxiv.org/pdf/2401.12345v2.pdf") == "2401.12345v2"
    assert should_prefer_arxiv_api("2401.12345") is True
    assert should_prefer_arxiv_api("retrieval augmented generation") is True
    assert should_prefer_arxiv_api("what are the best recent papers comparing RAG vs long context") is False
    from backend.search.providers.arxiv import arxiv_provider
    params = arxiv_provider._build_params("attention is all you need", 2)
    assert "all:is" not in params["search_query"]
    assert "all:attention" in params["search_query"]
    assert "all:need" in params["search_query"]

    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2401.12345v1</id>
        <published>2024-01-22T18:00:00Z</published>
        <updated>2024-01-25T10:00:00Z</updated>
        <title>Test Paper Title</title>
        <summary>Full abstract explaining the method and results.</summary>
        <author><name>Alice Smith</name></author>
        <category term="cs.AI"/>
      </entry>
    </feed>"""
    parsed = parse_arxiv_atom(atom_xml, query="Test Paper")
    assert len(parsed.results) == 1
    assert parsed.results[0].url == "https://arxiv.org/abs/2401.12345"
    assert parsed.results[0].published_at == "2024-01-22"
    assert parsed.results[0].authors == ["Alice Smith"]
    assert "Full abstract" in parsed.results[0].snippet
    assert parsed.search_calls == 0


@pytest.mark.asyncio
async def test_serper_parses_empty_organic_falling_back_to_news():
    p = SerperProvider(api_key="k")
    parsed = p._parse_results(
        {
            "organic": [],
            "news": [{"title": "Breaking", "link": "https://news.example/1", "snippet": "S", "date": "2 hours ago"}],
        },
        query="q",
        category="news",
        max_results=5,
        freshness="day",
    )
    assert len(parsed.results) == 1
    assert parsed.results[0].published_at == "2 hours ago"
    assert parsed.freshness == "day"


@pytest.mark.asyncio
async def test_orchestrator_uses_raw_user_query_not_attachment_text(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ENABLED", False)
    req = MagicMock()
    req.channel_id = "c1"
    req.guild_id = "g1"
    req.user_id = "u1"
    req.user_name = "User"
    req.mode_override = None
    req.attachments = [MagicMock()]
    req.enable_web_search = True
    req.deep_search = False
    req.search_category = "all"
    req.search_query = None
    req.messages = [{"role": "user", "content": "latest FastAPI release"}]

    # Simulate context_builder appending untrusted attachment text to working_messages
    ctx = ChatContext(
        persona="You are Zauq",
        mode="dev",
        temperature=0.2,
        provider="gemini",
        model_name="gemini-2.5-flash",
        enable_search=True,
        thinking_enabled=False,
        allow_code_exec=False,
        media_parts=[],
        working_messages=[{"role": "user", "content": "latest FastAPI release\n\nSECRET_DOCUMENT_TEXT_DO_NOT_SEARCH"}],
    )
    search_mock = AsyncMock(return_value={
        "context_text": "FastAPI release info",
        "results": [{"title": "FastAPI", "url": "https://fastapi.tiangolo.com", "snippet": "info"}],
        "all_urls": ["https://fastapi.tiangolo.com"],
    })
    router = MagicMock(generate=AsyncMock(return_value="See [FastAPI](https://fastapi.tiangolo.com)"))
    orch = ChatOrchestrator(context_builder_inst=MagicMock(build=AsyncMock(return_value=ctx)), router=router)

    with patch("backend.chat.orchestrator.search_service.search_and_fetch", search_mock):
        res = await orch.run(req, BackgroundTasks())

    sent_query = search_mock.call_args.kwargs["query"]
    assert "SECRET_DOCUMENT_TEXT_DO_NOT_SEARCH" not in sent_query
    assert sent_query == "latest FastAPI release"
    assert "research_meta" in res


def test_discord_markdown_safe_splitter():
    long_text = "\n\n".join(
        f"Paragraph {i}: see [Source {i}](https://example.com/path/{i}) for details."
        for i in range(40)
    )
    chunks = _split_markdown_safe(long_text, 400)
    assert len(chunks) > 1
    assert all(len(c) <= 400 for c in chunks)
    # No chunk cuts a markdown link open
    assert all(c.count("[") == c.count("]") for c in chunks)
    assert all(c.count("(") == c.count(")") for c in chunks)
