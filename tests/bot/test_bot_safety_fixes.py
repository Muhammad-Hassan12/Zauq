"""Tests for bot safety fixes, /admin health diagnostics, and /search follow-up view."""

from __future__ import annotations
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from backend.config import settings
from backend.main import app
from backend.memory import db as db_mod
from bot.client import (
    is_thread_eligible,
    parse_chat_tunnel_command,
    replace_discord_mentions_for_llm,
    sync_slash_commands,
)
from bot.commands.search_slash import SearchFollowUpView


def test_thread_eligibility_blocks_unrelated_threads():
    unrelated = SimpleNamespace(owner_id=999, name="random-team-chat")
    bot_owned = SimpleNamespace(owner_id=123, name="discussion")
    zauq_named = SimpleNamespace(owner_id=999, name="Zauq Chat - Hassan")

    assert is_thread_eligible(unrelated, 123, is_mentioned=False, is_reply_to_bot=False) is False
    assert is_thread_eligible(unrelated, 123, is_mentioned=True, is_reply_to_bot=False) is True
    assert is_thread_eligible(unrelated, 123, is_mentioned=False, is_reply_to_bot=True) is True
    assert is_thread_eligible(bot_owned, 123, is_mentioned=False, is_reply_to_bot=False) is True
    assert is_thread_eligible(zauq_named, 123, is_mentioned=False, is_reply_to_bot=False) is True


def test_parse_chat_tunnel_command():
    assert parse_chat_tunnel_command("set tunnel https://abc-xyz.trycloudflare.com") == (
        "https://abc-xyz.trycloudflare.com",
        "channel",
    )
    assert parse_chat_tunnel_command("connect tier 3 tunnel https://gpu.trycloudflare.com/ for server") == (
        "https://gpu.trycloudflare.com/",
        "server",
    )
    assert parse_chat_tunnel_command("how do I set up a tunnel in Python?") is None


def test_replace_discord_mentions_for_llm():
    user_map = {"111": ("alice", "Alice W"), "222": ("bob", "bob")}
    out = replace_discord_mentions_for_llm("Ask <@111> and <@!222> about <@999>", user_map)
    assert "@alice (Alice W)" in out
    assert "@bob" in out
    assert "<@999>" in out


@pytest.mark.asyncio
async def test_sync_command_denies_non_owner_non_admin():
    ctx = MagicMock()
    ctx.guild = SimpleNamespace(name="TestGuild")
    ctx.author = SimpleNamespace(guild_permissions=SimpleNamespace(administrator=False))
    ctx.send = AsyncMock()
    with patch("bot.client.bot.is_owner", new_callable=AsyncMock, return_value=False):
        await sync_slash_commands.callback(ctx)
    ctx.send.assert_awaited_once()
    assert "owner or a server administrator" in ctx.send.call_args.args[0].lower()


@pytest.mark.asyncio
async def test_moderation_settings_preserve_existing_guild_config(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "test_key")
    monkeypatch.setattr(db_mod.db_helper, "supabase", MagicMock())
    upsert_mock = AsyncMock(return_value={"guild_id": "g1", "guild_name": "AgenticEra", "moderation_enabled": True})
    monkeypatch.setattr(db_mod.db_helper, "upsert_guild_config", upsert_mock)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.post(
            "/api/moderation/settings",
            headers={"X-Zauq-Token": "test_key"},
            json={"guild_id": "g1", "enabled": True, "sensitivity": "high"},
        )
    assert res.status_code == 200
    upsert_mock.assert_awaited_once_with(guild_id="g1", moderation_enabled=True, moderation_sensitivity="high")


@pytest.mark.asyncio
async def test_admin_health_reports_booleans_quota_and_no_secrets(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "test_key")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "SUPER_SECRET_GEMINI_KEY")
    monkeypatch.setattr(settings, "SERPER_API_KEY", "SUPER_SECRET_SERPER_KEY")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/api/admin/health", headers={"X-Zauq-Token": "test_key"})

    assert res.status_code == 200
    raw = res.text
    assert "SUPER_SECRET_GEMINI_KEY" not in raw
    assert "SUPER_SECRET_SERPER_KEY" not in raw
    data = res.json()
    assert data["providers_configured"]["gemini"] is True
    assert data["providers_configured"]["anthropic"] is False
    assert data["search"]["serper_configured"] is True
    assert "serper_quota" in data["search"]
    assert "pending_migrations" in data["database"]


@pytest.mark.asyncio
async def test_search_followup_view_auth_and_buttons():
    view = SearchFollowUpView(
        initiator_id="111",
        query="Python 3.13",
        category="docs",
        deep=False,
        sources=[{"title": "Python Docs", "url": "https://docs.python.org", "published_at": "2026-01-01", "fetched": True}],
    )
    intruder = SimpleNamespace(user=SimpleNamespace(id=222), guild=None, response=SimpleNamespace(send_message=AsyncMock()))
    owner = SimpleNamespace(user=SimpleNamespace(id=111), guild=None, response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
    assert await view.interaction_check(intruder) is False
    intruder.response.send_message.assert_awaited_once()
    assert await view.interaction_check(owner) is True

    # Refresh button sends bypass_cache=True
    owner.channel_id = 555
    owner.guild_id = None
    owner.user.display_name = "Alice"
    followup_msg = SimpleNamespace(edit=AsyncMock())
    owner.followup = SimpleNamespace(send=AsyncMock(return_value=followup_msg))

    fake_payload = {
        "response": "Fresh result",
        "provider": "gemini",
        "model": "gemini-2.5-flash",
        "research_meta": {"sources": []},
    }
    with patch("bot.commands.search_slash._run_search_request", new_callable=AsyncMock, return_value=(200, fake_payload)) as mock_run:
        await view.refresh_button.callback(owner)
    assert mock_run.call_args.kwargs["bypass_cache"] is True
    assert view.refresh_button.disabled is True
