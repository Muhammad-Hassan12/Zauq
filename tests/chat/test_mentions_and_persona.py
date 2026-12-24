"""Tests for neutral open-source personas, participant context, mention safety, and /persona."""

from __future__ import annotations
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from backend.chat.context_builder import (
    DEV_PERSONA_SEED,
    HANGOUT_PERSONA_SEED,
    context_builder,
)
from backend.chat.mentions import sanitize_discord_mentions
from backend.config import settings
from backend.main import app
from backend.routers.chat import ChatRequest, ParticipantItem
from backend.security.prompt_guard import PROMPT_INJECTION_DIRECTIVE


def test_persona_seeds_are_neutral_and_keep_security_directive():
    for seed in (DEV_PERSONA_SEED, HANGOUT_PERSONA_SEED):
        assert PROMPT_INJECTION_DIRECTIVE in seed
        assert "Syed Muhammad Hassan" not in seed
        assert "AgenticEra Systems" not in seed


def test_sanitize_discord_mentions_enforces_allowlist_cap_and_code_blocks():
    participants = [
        {"user_id": "111", "username": "alice", "display_name": "Alice"},
        {"user_id": "222", "username": "bob", "display_name": "Bob"},
        {"user_id": "333", "username": "carol", "display_name": "Carol"},
        {"user_id": "444", "username": "dave", "display_name": "Dave"},
    ]
    text = (
        "Hey @everyone and @here and <@&99999>! "
        "CC @alice, <@222>, <@!333>, <@444>, and unknown <@777777777>. "
        "Email test@alice.com should stay intact. "
        "`@everyone <@777777777>` and ```\n@here @bob <@777777777>\n``` stay intact."
    )
    cleaned, allowed = sanitize_discord_mentions(text, participants, max_mentions=3)
    assert "@\u200beveryone" in cleaned
    assert "@\u200bhere" in cleaned
    assert "<@&99999>" not in cleaned
    assert "@role" in cleaned
    assert "<@111>" in cleaned
    assert "<@222>" in cleaned
    assert "<@333>" in cleaned
    # 4th user exceeds max_mentions=3 -> downgraded to plain @dave
    assert "<@444>" not in cleaned
    assert "@dave" in cleaned
    # Unknown user ID stripped to @user
    assert "<@777777777>" not in cleaned.split("`")[0]
    assert "@user" in cleaned
    # Email untouched
    assert "test@alice.com" in cleaned
    # Inline & fenced code untouched
    assert "`@everyone <@777777777>`" in cleaned
    assert "```\n@here @bob <@777777777>\n```" in cleaned
    assert allowed == ["111", "222", "333"]


@pytest.mark.asyncio
async def test_context_builder_injects_participants_without_memories():
    req = ChatRequest(
        channel_id="ch_part",
        guild_id="g_part",
        user_id="111",
        user_name="alice_dev",
        user_display_name="Alice",
        participants=[
            ParticipantItem(user_id="111", username="alice_dev", display_name="Alice"),
            ParticipantItem(user_id="222", username="bob_ops", display_name="Bob"),
        ],
        messages=[{"role": "user", "content": "Hello"}],
    )
    with patch("backend.memory.rag.get_lore_context_prompt", new_callable=AsyncMock, return_value=""):
        ctx = await context_builder.build(req)
    assert "[DISCORD CONVERSATION CONTEXT]" in ctx.persona
    assert "@alice_dev" in ctx.persona
    assert "<@111>" in ctx.persona
    assert "@bob_ops" in ctx.persona
    assert "<@222>" in ctx.persona


@pytest.mark.asyncio
async def test_channel_persona_endpoints_and_security_directive(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "test_key")
    headers = {"X-Zauq-Token": "test_key"}
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r_set = await ac.post(
            "/api/chat/persona",
            headers=headers,
            json={"channel_id": "ch_pers", "guild_id": "g_pers", "prompt": "Be a strict code reviewer."},
        )
        assert r_set.status_code == 200
        assert r_set.json()["is_custom"] is True

        r_get = await ac.get("/api/chat/persona", headers=headers, params={"channel_id": "ch_pers"})
        assert r_get.status_code == 200
        assert r_get.json()["custom_persona"] == "Be a strict code reviewer."

    # Context builder preserves PROMPT_INJECTION_DIRECTIVE on custom personas
    req = ChatRequest(channel_id="ch_pers", guild_id="g_pers", messages=[{"role": "user", "content": "hi"}])
    with patch("backend.memory.rag.get_lore_context_prompt", new_callable=AsyncMock, return_value=""):
        ctx = await context_builder.build(req)
    assert "Be a strict code reviewer." in ctx.persona
    assert PROMPT_INJECTION_DIRECTIVE in ctx.persona

    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r_reset = await ac.post(
            "/api/chat/persona",
            headers=headers,
            json={"channel_id": "ch_pers", "guild_id": "g_pers", "prompt": None},
        )
        assert r_reset.status_code == 200
        assert r_reset.json()["is_custom"] is False
