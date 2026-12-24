"""Tests for dynamic per-channel / per-server Tier-3 tunnel URLs and KaggleClient."""

from __future__ import annotations
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from backend.config import settings
from backend.main import app
from backend.memory.db import db_helper
from backend.models.catalog import validate_provider_credentials
from backend.models.kaggle_client import KaggleClient, clear_probe_cache
from backend.security.ssrf import validate_tier3_endpoint_url


def test_validate_tier3_endpoint_url_enforces_https_ssrf_and_allowlist(monkeypatch):
    monkeypatch.setattr(settings, "TIER3_ALLOWED_HOSTS", "")
    # Rejects plaintext HTTP
    ok, _, err = validate_tier3_endpoint_url("http://abc.trycloudflare.com")
    assert ok is False and "https" in err.lower()
    # Rejects embedded credentials
    ok, _, _ = validate_tier3_endpoint_url("https://user:pass@abc.trycloudflare.com")
    assert ok is False
    # Rejects query/fragment
    ok, _, _ = validate_tier3_endpoint_url("https://abc.trycloudflare.com?foo=bar")
    assert ok is False
    # Rejects private/loopback IP
    with patch("backend.security.ssrf.resolve_and_validate_public_ips", side_effect=ValueError("Restricted")):
        ok, _, err = validate_tier3_endpoint_url("https://internal.local")
        assert ok is False and "public" in err.lower()

    # Normalizes /v1/chat/completions suffix and respects public IP
    with patch("backend.security.ssrf.resolve_and_validate_public_ips", return_value=["93.184.216.34"]):
        ok, norm, _ = validate_tier3_endpoint_url("https://Demo-Tunnel.TryCloudflare.com/v1/chat/completions")
        assert ok is True
        assert norm == "https://demo-tunnel.trycloudflare.com"

        # Enforces optional TIER3_ALLOWED_HOSTS suffix allowlist
        monkeypatch.setattr(settings, "TIER3_ALLOWED_HOSTS", "trycloudflare.com,ngrok-free.app")
        ok_good, _, _ = validate_tier3_endpoint_url("https://abc.trycloudflare.com")
        ok_bad, _, err_bad = validate_tier3_endpoint_url("https://evil.example.com")
        assert ok_good is True
        assert ok_bad is False and "TIER3_ALLOWED_HOSTS" in err_bad


def test_validate_provider_credentials_accepts_scoped_kaggle_url(monkeypatch):
    monkeypatch.setattr(settings, "KAGGLE_TUNNEL_URL", "")
    ok_empty, _ = validate_provider_credentials("kaggle")
    assert ok_empty is False
    ok_scoped, err = validate_provider_credentials("kaggle", endpoint_url="https://abc.trycloudflare.com")
    assert ok_scoped is True and err is None


@pytest.mark.asyncio
async def test_kaggle_client_probe_caches_detects_model_and_forwards_auth(monkeypatch):
    clear_probe_cache()
    monkeypatch.setattr(settings, "KAGGLE_API_KEY", "secret-worker-token")
    monkeypatch.setattr(
        "backend.models.kaggle_client.validate_tier3_endpoint_url_async",
        AsyncMock(return_value=(True, "https://abc.trycloudflare.com", "")),
    )

    models_resp = MagicMock()
    models_resp.status_code = 200
    models_resp.json.return_value = {"data": [{"id": "qwen2.5-14b-instruct"}]}

    chat_resp = MagicMock()
    chat_resp.status_code = 200
    chat_resp.json.return_value = {
        "choices": [{"message": {"content": "Hello from Kaggle GPU"}}],
    }

    with patch("httpx.AsyncClient") as mock_cls:
        mock_http = AsyncMock()
        mock_http.get = AsyncMock(return_value=models_resp)
        mock_http.post = AsyncMock(return_value=chat_resp)
        mock_http.__aenter__ = AsyncMock(return_value=mock_http)
        mock_http.__aexit__ = AsyncMock(return_value=False)
        mock_cls.return_value = mock_http

        client = KaggleClient(tunnel_url="https://abc.trycloudflare.com")
        out1 = await client.generate([{"role": "user", "content": "hi"}], model_name="custom-t4")
        out2 = await client.generate([{"role": "user", "content": "again"}])

        assert out1 == "Hello from Kaggle GPU"
        assert out2 == "Hello from Kaggle GPU"
        # Probe result cached for 30s -> only 1 GET /v1/models across 2 generations
        assert mock_http.get.await_count == 1
        sent_headers = mock_http.post.call_args_list[0].kwargs["headers"]
        assert sent_headers["Authorization"] == "Bearer secret-worker-token"
        assert mock_http.post.call_args_list[0].kwargs["json"]["model"] == "custom-t4"
        # Second call omits model_name -> falls back to auto-detected model
        assert mock_http.post.call_args_list[1].kwargs["json"]["model"] == "qwen2.5-14b-instruct"
    clear_probe_cache()


@pytest.mark.asyncio
async def test_tunnel_api_resolution_hierarchy_and_migration_fallback(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "test_key")
    monkeypatch.setattr(settings, "KAGGLE_TUNNEL_URL", "https://env.trycloudflare.com")
    headers = {"X-Zauq-Token": "test_key"}

    fake_kaggle = MagicMock()
    fake_kaggle.probe = AsyncMock(return_value=(True, "detected-llama", None))

    with (
        patch(
            "backend.routers.model.validate_tier3_endpoint_url_async",
            new_callable=AsyncMock,
            side_effect=lambda u: (True, u.rstrip("/"), ""),
        ),
        patch("backend.routers.model.model_router._get_kaggle_client", return_value=fake_kaggle),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Default falls back to .env
            url_env, scope_env = await db_helper.resolve_tier3_endpoint("c_new", "g_new")
            assert url_env == "https://env.trycloudflare.com" and scope_env == "env"

            # 2. Save server tunnel URL (Supabase is None -> local fallback with persisted=False)
            r_srv = await ac.post(
                "/api/model/tunnel",
                headers=headers,
                json={"channel_id": "c_new", "guild_id": "g_new", "scope": "server", "endpoint_url": "https://srv.trycloudflare.com"},
            )
            assert r_srv.status_code == 200
            d_srv = r_srv.json()
            assert d_srv["endpoint_host"] == "srv.trycloudflare.com"
            assert d_srv["model_name"] == "detected-llama"
            assert d_srv["persisted"] is False

            url_srv, scope_srv = await db_helper.resolve_tier3_endpoint("c_new", "g_new")
            assert url_srv == "https://srv.trycloudflare.com" and scope_srv == "server"

            # 3. Override at channel scope
            r_ch = await ac.post(
                "/api/model/tunnel",
                headers=headers,
                json={"channel_id": "c_new", "guild_id": "g_new", "scope": "channel", "endpoint_url": "https://chan.trycloudflare.com"},
            )
            assert r_ch.status_code == 200
            url_ch, scope_ch = await db_helper.resolve_tier3_endpoint("c_new", "g_new")
            assert url_ch == "https://chan.trycloudflare.com" and scope_ch == "channel"

            # 4. /model reset reverts channel override back to server URL
            r_reset = await ac.post("/api/model/reset", headers=headers, params={"channel_id": "c_new"})
            assert r_reset.status_code == 200
            url_after, scope_after = await db_helper.resolve_tier3_endpoint("c_new", "g_new")
            assert url_after == "https://srv.trycloudflare.com" and scope_after == "server"
