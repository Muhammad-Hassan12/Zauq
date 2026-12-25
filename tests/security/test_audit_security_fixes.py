"""Regression tests for security, auth, rate limiting, MCP, sandbox, parser, sanitizer, and SSRF audit fixes."""

from __future__ import annotations

import io
import zipfile
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.actions.models import PendingAction, RiskLevel
from backend.actions.service import ActionService, generate_action_signature, verify_action_signature
from backend.actions.store import InMemoryActionStore, SupabaseActionStore
from backend.config import settings
from backend.mcp_client.adapter import make_canonical_name, mcp_tool_to_spec
from backend.mcp_client.config import MCPServerConfig, interpolate_env_vars
from backend.middleware.admin_auth import require_admin_token
from backend.middleware.auth_middleware import AuthMiddleware
from backend.middleware.rate_limiter import RateLimitMiddleware
from backend.parsers.file_parser import _sanitize_generated_filename, _validate_zip_archive
from backend.sandbox import code_runner, runner_service
from backend.security.sanitizer import sanitize_object, sanitize_secrets
from backend.security.ssrf import (
    _normalize_tier3_base_url,
    is_safe_ip_address,
    is_safe_public_url,
    validate_mcp_endpoint_url,
)
import ipaddress


@pytest.mark.asyncio
async def test_non_ascii_tokens_never_500_across_verifiers(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request

    monkeypatch.setattr(settings, "DEVELOPMENT_MODE", False)
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "internal-secret")
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "admin-secret")

    def _make_request(path: str, headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "headers": headers,
                "query_string": b"",
                "client": ("127.0.0.1", 1234),
            }
        )

    # Non-ASCII internal header in AuthMiddleware must return 401, not TypeError
    mw = AuthMiddleware(FastAPI())
    req = _make_request("/api/admin/config", [(b"x-zauq-token", "tok\xe9n".encode("latin-1"))])
    resp = await mw.dispatch(req, AsyncMock())
    assert resp.status_code == 401

    # Non-ASCII admin token must raise 403 HTTPException, not TypeError
    req_admin = _make_request(
        "/api/admin/config",
        [
            (b"x-zauq-token", b"internal-secret"),
            (b"x-zauq-admin-token", "adm\xe9n".encode("latin-1")),
        ],
    )
    with pytest.raises(HTTPException) as exc_admin:
        await require_admin_token(req_admin)
    assert exc_admin.value.status_code == 403

    # Non-ASCII runner token must raise 401 HTTPException, not TypeError
    with pytest.raises(HTTPException) as exc_runner:
        runner_service.verify_internal_auth(x_internal_token="bad\xe9", authorization=None)
    assert exc_runner.value.status_code == 401

    # Non-ASCII action signature must return False, not TypeError
    assert verify_action_signature("sig\xe9", "act-1", "u-1", "tool.x", 9999999999.0) is False


def test_rate_limiter_buckets_internal_limits_and_unhashable_body():
    test_app = FastAPI()
    test_app.add_middleware(RateLimitMiddleware, guild_limit=5, user_limit=3, window_seconds=60)

    @test_app.post("/api/xp/award")
    async def xp_award():
        return {"ok": True}

    @test_app.get("/api/admin/config")
    async def admin_cfg():
        return {"ok": True}

    @test_app.post("/api/chat")
    async def chat_ep():
        return {"ok": True}

    client = TestClient(test_app, raise_server_exceptions=False)

    # 20 rapid /api/xp/award requests must not 429 /api/admin/config
    for _ in range(20):
        r = client.post("/api/xp/award", headers={"X-Zauq-User-Id": "u1", "X-Zauq-Guild-Id": "g1"})
        assert r.status_code == 200
    assert client.get("/api/admin/config", headers={"X-Zauq-User-Id": "u1", "X-Zauq-Guild-Id": "g1"}).status_code == 200

    # Unhashable user_id/guild_id JSON body must never 500
    bad_body = client.post("/api/chat", json={"user_id": ["unhashable"], "guild_id": {"nested": True}})
    assert bad_body.status_code == 200

    # Endpoint buckets are isolated and X-Zauq-User-Id keys limits cleanly
    for _ in range(3):
        assert client.post("/api/chat", headers={"X-Zauq-User-Id": "limited-user"}).status_code == 200
    assert client.post("/api/chat", headers={"X-Zauq-User-Id": "limited-user"}).status_code == 429
    # Different user still allowed
    assert client.post("/api/chat", headers={"X-Zauq-User-Id": "other-user"}).status_code == 200


def test_dual_key_admin_separation_and_self_service_purge(monkeypatch):
    monkeypatch.setattr(settings, "DEVELOPMENT_MODE", False)
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "internal-only-key")
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "separate-admin-key")

    from backend.main import app

    client = TestClient(app, raise_server_exceptions=False)

    # Admin route rejects INTERNAL_API_KEY alone with 403
    r_denied = client.get("/api/admin/config", params={"guild_id": "g1"}, headers={"X-Zauq-Token": "internal-only-key"})
    assert r_denied.status_code == 403

    # Admin route accepts valid X-Zauq-Admin-Token
    r_ok = client.get(
        "/api/admin/config",
        params={"guild_id": "g1"},
        headers={"X-Zauq-Token": "internal-only-key", "X-Zauq-Admin-Token": "separate-admin-key"},
    )
    assert r_ok.status_code == 200

    # Self-service /api/memory/purge works with INTERNAL_API_KEY alone
    r_purge = client.delete(
        "/api/memory/purge",
        params={"user_id": "user-123"},
        headers={"X-Zauq-Token": "internal-only-key"},
    )
    assert r_purge.status_code == 200


@pytest.mark.asyncio
async def test_actions_router_hides_signature_and_enforces_admin_and_expiry(monkeypatch):
    monkeypatch.setattr(settings, "DEVELOPMENT_MODE", False)
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "int-k")
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "adm-k")

    from backend.main import app
    from backend.routers import actions as actions_router

    store = InMemoryActionStore()
    svc = ActionService(store=store)
    monkeypatch.setattr(actions_router, "action_service", svc)

    created = await svc.create_action(
        user_id="user-1",
        guild_id="g-1",
        channel_id="c-1",
        tool_name="sample.write",
        arguments={"a": 1},
        risk="write",
    )
    client = TestClient(app, raise_server_exceptions=False)
    headers = {"X-Zauq-Token": "int-k"}

    # GET omits signature
    get_res = client.get(f"/api/actions/{created.action_id}", headers=headers)
    assert get_res.status_code == 200
    assert "signature" not in get_res.json()

    # Approve rejects missing signature
    miss_sig = client.post(
        f"/api/actions/{created.action_id}/approve",
        json={"user_id": "user-1", "is_admin": False},
        headers=headers,
    )
    assert miss_sig.status_code in (400, 403, 422)

    # Approve rejects is_admin=True without admin token
    valid_sig = created.signature
    no_adm = client.post(
        f"/api/actions/{created.action_id}/approve",
        json={"user_id": "other-user", "is_admin": True, "signature": valid_sig},
        headers=headers,
    )
    assert no_adm.status_code == 403

    # "unknown" initiator is blocked for non-admin
    unknown_act = PendingAction(
        action_id="00000000-0000-0000-0000-000000000001",
        user_id="unknown",
        guild_id="g-1",
        channel_id="c-1",
        tool_name="sample.write",
        arguments={},
        risk="write",
        expires_at=9999999999.0,
    )
    unknown_act.signature = generate_action_signature(
        unknown_act.action_id,
        unknown_act.user_id,
        unknown_act.tool_name,
        unknown_act.expires_at,
        arguments=unknown_act.arguments,
        guild_id=unknown_act.guild_id,
        channel_id=unknown_act.channel_id,
        risk=unknown_act.risk,
    )
    await store.create(unknown_act)
    with pytest.raises(PermissionError):
        await svc.approve_action(
            unknown_act.action_id, "unknown", is_admin=False, signature=unknown_act.signature
        )

    # Already-expired action does not try invalid status transition on re-approval
    exp_act = PendingAction(
        action_id="00000000-0000-0000-0000-000000000002",
        user_id="user-1",
        guild_id="g-1",
        channel_id="c-1",
        tool_name="sample.write",
        arguments={},
        risk="write",
        status="expired",
        expires_at=1.0,
    )
    exp_act.signature = generate_action_signature(
        exp_act.action_id,
        exp_act.user_id,
        exp_act.tool_name,
        exp_act.expires_at,
        arguments=exp_act.arguments,
        guild_id=exp_act.guild_id,
        channel_id=exp_act.channel_id,
        risk=exp_act.risk,
    )
    await store.create(exp_act)
    with pytest.raises(ValueError, match="expired"):
        await svc.approve_action(exp_act.action_id, "user-1", signature=exp_act.signature)

    # SupabaseActionStore.get returns None on Postgres 22P02 invalid UUID error
    sb_client = MagicMock()
    sb_client.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.side_effect = Exception(
        "22P02: invalid input syntax for type uuid: \"not-a-uuid\""
    )
    monkeypatch.setattr("backend.actions.store.is_supabase_connected", lambda: True)
    monkeypatch.setattr("backend.actions.store.get_supabase_client", lambda: sb_client)
    sb_store = SupabaseActionStore(fallback_store=store)
    assert await sb_store.get("not-a-uuid") is None


def test_mcp_security_boundaries(monkeypatch):
    # Tool listed only in tool_risks (not allowed_tools) must stay disabled
    cfg = MCPServerConfig(
        id="srv1",
        enabled=True,
        transport="stdio",
        command="echo",
        allowed_tools=[],
        tool_risks={"danger": "write"},
    )
    spec = mcp_tool_to_spec({"name": "danger", "description": "test", "inputSchema": {}}, cfg, AsyncMock())
    assert spec.enabled is False

    # Reserved namespace_prefix rejected
    for reserved in ("web", "code", "native", "system"):
        with pytest.raises(ValueError):
            make_canonical_name("srv2", "search", namespace_prefix=reserved)

    # Empty env var uses :-default
    monkeypatch.setenv("AUDIT_EMPTY_VAR", "")
    assert interpolate_env_vars("${AUDIT_EMPTY_VAR:-fallback_val}") == "fallback_val"

    # Core backend secrets are blocked from interpolation (returns empty string)
    for secret_name in ("INTERNAL_API_KEY", "ADMIN_API_KEY", "SUPABASE_KEY", "DISCORD_BOT_TOKEN"):
        monkeypatch.setenv(secret_name, "super-secret-value")
        assert interpolate_env_vars(f"${{{secret_name}}}") == ""


@pytest.mark.asyncio
async def test_sandbox_runner_no_recursion_error_handling_and_docker_flags(monkeypatch):
    monkeypatch.setattr(settings, "SANDBOX_RUNNER_URL", "http://sandbox-runner:8001")
    monkeypatch.setattr(settings, "DEVELOPMENT_MODE", True)

    called_local = {"count": 0}

    async def fake_local_status():
        called_local["count"] += 1
        return {"docker_available": True, "source": "local"}

    monkeypatch.setattr(runner_service, "get_local_sandbox_status", fake_local_status)
    runner_client = TestClient(runner_service.app)
    resp = runner_client.get("/status")
    assert resp.status_code == 200
    assert called_local["count"] == 1
    assert resp.json()["source"] == "local"

    # Non-200 from runner returns runner_error instead of falling through
    fake_resp = MagicMock(status_code=503)
    fake_async_client = AsyncMock()
    fake_async_client.__aenter__.return_value = fake_async_client
    fake_async_client.get.return_value = fake_resp
    monkeypatch.setattr(code_runner.httpx, "AsyncClient", lambda **kwargs: fake_async_client)
    st = await code_runner.get_sandbox_status()
    assert st["status"] == "runner_error"
    assert st["docker_available"] is False

    # Docker flags include hardening options
    captured_cmd: list[str] = []

    class FakeStream:
        def __init__(self, data: bytes):
            self._data = data
            self._sent = False

        async def read(self, n: int = -1) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._data

    class FakeProc:
        def __init__(self):
            self.returncode = 0
            self.stdout = FakeStream(b"ok")
            self.stderr = FakeStream(b"")

        async def communicate(self):
            return b"ok", b""

        def kill(self):
            pass

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        captured_cmd.extend(args)
        return FakeProc()

    monkeypatch.setattr(code_runner, "_find_docker_binary", lambda: "/usr/bin/docker")
    monkeypatch.setattr(code_runner.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(code_runner, "_cleanup_container", AsyncMock())
    monkeypatch.setattr(settings, "SANDBOX_SPOOL_DIR", "")
    monkeypatch.setattr(settings, "SANDBOX_HOST_SPOOL_DIR", "")

    res = await code_runner.execute_code_docker("print('hi')", timeout=5.0)
    assert res["success"] is True
    assert "--memory-swap" in captured_cmd and "256m" in captured_cmd
    assert "--ipc" in captured_cmd and "none" in captured_cmd
    assert "--ulimit" in captured_cmd and "nofile=64:64" in captured_cmd
    assert "--label" in captured_cmd and "zauq.sandbox=true" in captured_cmd
    assert "/dev/shm:rw,noexec,nosuid,nodev,size=4m" in captured_cmd


def test_file_parser_zip_bomb_and_zip_slip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("huge.txt", b"A" * 500_000)
    with pytest.raises(ValueError):
        _validate_zip_archive(buf.getvalue(), max_uncompressed=100_000, max_ratio=10.0)

    safe_name = _sanitize_generated_filename("../../etc/passwd")
    assert ".." not in safe_name
    assert not safe_name.startswith("/")
    assert not safe_name.startswith("\\")


def test_sanitizer_preserves_benign_keys_and_scrubs_secrets(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "adm-secret-xyz123")
    monkeypatch.setattr(settings, "KAGGLE_API_KEY", "kag-secret-xyz123")
    monkeypatch.setattr(settings, "JINA_API_KEY", "jin-secret-xyz123")

    data = {
        "author": "Alice",
        "authors": ["Vaswani", "Shazeer"],
        "max_tokens": 512,
        "leak_admin": "adm-secret-xyz123",
        "leak_kaggle": "kag-secret-xyz123",
        "leak_jina": "jin-secret-xyz123",
        "url": "https://api.example.com/v1?key=supersecret999&foo=bar",
    }
    cleaned = sanitize_object(data)
    assert cleaned["author"] == "Alice"
    assert cleaned["authors"] == ["Vaswani", "Shazeer"]
    assert cleaned["max_tokens"] == 512
    assert "adm-secret-xyz123" not in cleaned["leak_admin"]
    assert "kag-secret-xyz123" not in cleaned["leak_kaggle"]
    assert "jin-secret-xyz123" not in cleaned["leak_jina"]
    assert "supersecret999" not in cleaned["url"]
    assert "supersecret999" not in sanitize_secrets("GET https://x.test/?api_key=supersecret999")


def test_ssrf_site_local_trailing_dot_userinfo_bad_port_ipv6_and_metadata():
    assert is_safe_ip_address(ipaddress.ip_address("fec0::1")) is False
    assert is_safe_public_url("http://localhost./secret") is False
    assert is_safe_public_url("https://user:pass@example.com/path") is False

    ok_bad_port, _, err_bad_port = _normalize_tier3_base_url("https://example.com:99999")
    assert ok_bad_port is False and err_bad_port

    ok_v6, norm_v6, _ = _normalize_tier3_base_url("https://[2606:4700:4700::1111]/v1")
    assert ok_v6 is True
    assert "[2606:4700:4700::1111]" in norm_v6

    ok_meta, _ = validate_mcp_endpoint_url("http://169.254.169.254/latest/meta-data/", allow_operator_private=True)
    assert ok_meta is False
