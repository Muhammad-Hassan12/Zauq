"""Tests for on-demand semantic lore RAG, global+guild merge, memory deletion, and auxiliary model."""

from __future__ import annotations
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from backend.config import settings
from backend.main import app
from backend.memory import db as db_mod
from backend.memory import episodic, rag


@pytest.mark.asyncio
async def test_lore_uses_configured_threshold_and_never_dumps_on_empty_vector_hit(monkeypatch):
    monkeypatch.setattr(settings, "LORE_MATCH_THRESHOLD", 0.62)
    sb = MagicMock()
    sb.rpc.return_value.execute.return_value.data = []
    monkeypatch.setattr(db_mod.db_helper, "supabase", sb)

    with patch.object(rag.embedding_client, "get_embedding", new_callable=AsyncMock, return_value=[0.1] * 768):
        results = await rag.search_server_lore("guild_1", "who made you?")

    assert results == []
    # Must pass LORE_MATCH_THRESHOLD and NEVER fall through to raw table scan
    rpc_args = sb.rpc.call_args.args
    assert rpc_args[0] == "match_server_lore"
    assert rpc_args[1]["match_threshold"] == 0.62
    sb.table.assert_not_called()


@pytest.mark.asyncio
async def test_lore_lexical_fallback_only_matches_relevant_rows(monkeypatch):
    sb = MagicMock()
    sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
        {"lore_id": "1", "guild_id": "global", "source_type": "doc", "content": "Zauq was created by Syed Muhammad Hassan (AgenticEra Systems)."},
        {"lore_id": "2", "guild_id": "global", "source_type": "inside_joke", "content": "Always bring biryani to Friday standup."},
    ]
    monkeypatch.setattr(db_mod.db_helper, "supabase", sb)

    with patch.object(rag.embedding_client, "get_embedding", new_callable=AsyncMock, return_value=[0.0] * 768):
        miss = await rag.search_server_lore("global", "how to sort a Python list?")
        hit = await rag.search_server_lore("global", "tell me about AgenticEra Systems")

    assert miss == []
    assert len(hit) == 1
    assert hit[0]["lore_id"] == "1"


@pytest.mark.asyncio
async def test_get_lore_context_prompt_merges_guild_and_global():
    async def fake_search(scope, query, top_k=3):
        if scope == "g_1":
            return [{"lore_id": "shared", "source_type": "repo", "content": "Company API uses FastAPI.", "similarity": 0.85}]
        if scope == "global":
            return [
                {"lore_id": "shared", "source_type": "repo", "content": "Company API uses FastAPI.", "similarity": 0.85},
                {"lore_id": "glob1", "source_type": "doc", "content": "Creator note.", "similarity": 0.75},
            ]
        return []

    with patch.object(rag, "search_server_lore", side_effect=fake_search):
        prompt = await rag.get_lore_context_prompt("g_1", "tell me about the API and creator")

    assert "use ONLY if relevant" in prompt
    assert prompt.count("Company API uses FastAPI.") == 1
    assert "Creator note." in prompt


@pytest.mark.asyncio
async def test_user_memories_empty_vector_does_not_dump_recent(monkeypatch):
    sb = MagicMock()
    sb.rpc.return_value.execute.return_value.data = []
    monkeypatch.setattr(db_mod.db_helper, "supabase", sb)

    res = await db_mod.db_helper.search_user_memories_by_vector("u1", [0.2] * 768, threshold=0.55)
    assert res == []
    sb.table.assert_not_called()


@pytest.mark.asyncio
async def test_memory_list_and_delete_endpoints_enforce_user_ownership(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "test_key")
    sb = MagicMock()
    sample_rows = [
        {"memory_id": "abcdef12-3456-7890-abcd-ef1234567890", "user_id": "u1", "category": "technical", "fact_content": "Uses Rust", "importance_score": 0.9, "created_at": "2026-01-01"},
        {"memory_id": "abcdef99-0000-0000-0000-000000000000", "user_id": "u1", "category": "personal", "fact_content": "Lives in Lahore", "importance_score": 0.8, "created_at": "2026-01-02"},
    ]
    sb.table.return_value.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value.data = sample_rows
    sb.table.return_value.delete.return_value.eq.return_value.eq.return_value.execute.return_value.data = [sample_rows[0]]
    monkeypatch.setattr(db_mod.db_helper, "supabase", sb)

    headers = {"X-Zauq-Token": "test_key"}
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r_list = await ac.get("/api/memory/list", headers=headers, params={"user_id": "u1"})
        assert r_list.status_code == 200
        assert r_list.json()["count"] == 2

        # Too-short prefix rejected
        r_short = await ac.delete("/api/memory/abc", headers=headers, params={"user_id": "u1"})
        assert r_short.status_code == 400

        # Ambiguous prefix rejected
        r_amb = await ac.delete("/api/memory/abcdef", headers=headers, params={"user_id": "u1"})
        assert r_amb.status_code == 400

        # Unambiguous prefix deletes exact memory
        r_del = await ac.delete("/api/memory/abcdef12", headers=headers, params={"user_id": "u1"})
        assert r_del.status_code == 200
        assert r_del.json()["deleted_memory_id"] == "abcdef12-3456-7890-abcd-ef1234567890"


@pytest.mark.asyncio
async def test_episodic_skips_short_messages_and_uses_auxiliary_model(monkeypatch):
    monkeypatch.setattr(settings, "MEMORY_EXTRACTION_MIN_CHARS", 25)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "fake_gem_key")
    monkeypatch.setattr(settings, "AUXILIARY_MODEL", "gemini-3.1-flash-lite")
    monkeypatch.setattr(db_mod.db_helper, "supabase", MagicMock())

    with patch.object(episodic.model_router, "generate", new_callable=AsyncMock, return_value='{"facts": []}') as mock_gen:
        await episodic.extract_and_store_user_memories(
            "u1",
            [{"role": "user", "content": "ok thanks"}],
            provider="anthropic",
            model_name="claude-sonnet-4-5",
        )
        mock_gen.assert_not_awaited()

        await episodic.extract_and_store_user_memories(
            "u1",
            [{"role": "user", "content": "I am building a distributed FastAPI backend in Python."}],
            provider="anthropic",
            model_name="claude-sonnet-4-5",
        )
        mock_gen.assert_awaited_once()
        assert mock_gen.call_args.kwargs["provider"] == "gemini"
        assert mock_gen.call_args.kwargs["model_name"] == "gemini-3.1-flash-lite"
