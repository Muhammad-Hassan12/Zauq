"""Resilience tests for DatabaseHelper and durable metrics fallback."""

from unittest.mock import MagicMock
import httpx
import pytest

from backend.memory.db import db_helper
from backend.memory import metrics


@pytest.mark.asyncio
async def test_db_helper_retries_once_on_remote_protocol_error(monkeypatch):
    """Simulated HTTP transport disconnect ('Server disconnected') retries once and succeeds."""
    client = MagicMock()
    ok_res = MagicMock()
    ok_res.data = [{"channel_id": "ch-1", "operating_mode": "dev", "thinking_enabled": True}]

    execute_mock = client.table.return_value.select.return_value.eq.return_value.execute
    execute_mock.side_effect = [
        httpx.RemoteProtocolError("Server disconnected"),
        ok_res,
    ]
    monkeypatch.setattr(db_helper, "supabase", client)

    profile = await db_helper.get_channel_profile("ch-1")
    assert profile is not None
    assert profile["operating_mode"] == "dev"
    assert execute_mock.call_count == 2


@pytest.mark.asyncio
async def test_db_helper_reads_degrade_to_safe_defaults_on_persistent_failure(monkeypatch):
    """Persistent read-path DB errors degrade cleanly instead of raising HTTP 500."""
    client = MagicMock()
    client.table.side_effect = httpx.ConnectError("Supabase unreachable")
    monkeypatch.setattr(db_helper, "supabase", client)

    assert await db_helper.get_channel_profile("ch-1") is None
    assert await db_helper.get_guild_config("guild-1") is None
    assert await db_helper.get_model_selection("ch-1") is None
    assert await db_helper.get_user_memories("user-1") == []


@pytest.mark.asyncio
async def test_metrics_pgrst204_falls_back_to_v3_columns(monkeypatch):
    """When Supabase request_logs lacks v4 columns (PGRST204), metrics falls back to base v3 columns."""
    client = MagicMock()
    insert_calls = []

    def fake_insert(payload):
        insert_calls.append(dict(payload))
        runner = MagicMock()
        if "agent_duration_ms" in payload:
            runner.execute.side_effect = Exception(
                "{'code': 'PGRST204', 'message': \"Could not find the 'agent_duration_ms' column\"}"
            )
        else:
            runner.execute.return_value = MagicMock(data=[payload])
        return runner

    client.table.return_value.insert.side_effect = fake_insert
    monkeypatch.setattr(db_helper, "supabase", client)
    monkeypatch.setattr(metrics, "_LEGACY_SCHEMA_CLIENTS", set())

    await metrics.log_request_metric(
        "guild-1",
        "ch-1",
        "user-1",
        1,
        "gemini",
        "gemini-3.1-flash-lite",
        420,
        tool_steps=2,
        request_id="req_test",
    )

    assert len(insert_calls) == 2
    assert "agent_duration_ms" in insert_calls[0]
    assert "agent_duration_ms" not in insert_calls[1]
    assert insert_calls[1]["model_name"] == "gemini-3.1-flash-lite"

