"""Tests for ChatOrchestrator in Zauq.

Verifies:
1. Legacy v3 path when AGENT_RUNTIME_ENABLED=False
2. v4 Bounded Agent path when AGENT_RUNTIME_ENABLED=True
3. Graceful fallback to Gemini if secondary provider fails
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import BackgroundTasks

from backend.chat.orchestrator import ChatOrchestrator
from backend.chat.context_builder import ChatContext
from backend.agent.runtime import AgentRunResult
from backend.search.service import search_service
from backend.config import settings


@pytest.fixture
def mock_req():
    req = MagicMock()
    req.channel_id = "test-channel"
    req.guild_id = "test-guild"
    req.user_id = "user-123"
    req.user_name = "Hassan"
    req.mode_override = None
    req.attachments = None
    req.enable_web_search = None
    req.deep_search = False
    req.search_category = "all"
    req.search_query = None
    req.messages = [{"role": "user", "content": "What is Python?"}]
    return req


@pytest.fixture
def mock_context():
    return ChatContext(
        persona="You are Zauq Dev",
        mode="dev",
        temperature=0.2,
        provider="gemini",
        model_name="gemini-2.5-flash",
        enable_search=False,
        thinking_enabled=False,
        allow_code_exec=True,
        media_parts=[],
        working_messages=[{"role": "user", "content": "What is Python?"}],
    )


@pytest.mark.asyncio
async def test_orchestrator_legacy_path(mock_req, mock_context, monkeypatch):
    """When AGENT_RUNTIME_ENABLED is False, orchestrator runs legacy generate path."""
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ENABLED", False)

    mock_cb = MagicMock()
    mock_cb.build = AsyncMock(return_value=mock_context)

    mock_router = MagicMock()
    mock_router.generate = AsyncMock(return_value="Python is a programming language.")

    orchestrator = ChatOrchestrator(context_builder_inst=mock_cb, router=mock_router)

    bg_tasks = MagicMock(spec=BackgroundTasks)
    res = await orchestrator.run(mock_req, bg_tasks)

    assert res["response"] == "Python is a programming language."
    assert res["provider"] == "gemini"
    assert res["mode"] == "dev"
    assert "tool_steps" not in res  # v3 legacy does not output tool_steps
    mock_router.generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_orchestrator_agent_runtime_path(mock_req, mock_context, monkeypatch):
    """When AGENT_RUNTIME_ENABLED is True, orchestrator executes agent_runtime.run."""
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ENABLED", True)

    mock_cb = MagicMock()
    mock_cb.build = AsyncMock(return_value=mock_context)

    mock_cap = MagicMock()
    mock_cap.select_tools = MagicMock(return_value=[])

    mock_runtime = MagicMock()
    mock_run_result = AgentRunResult(
        final_response="Python is versatile.",
        tool_trace=[{"tool": "web.search", "success": True, "duration_ms": 20}],
        tool_steps=1,
        model_turns=2,
    )
    mock_runtime.run = AsyncMock(return_value=mock_run_result)

    orchestrator = ChatOrchestrator(
        context_builder_inst=mock_cb,
        runtime=mock_runtime,
        cap_router=mock_cap,
    )

    bg_tasks = MagicMock(spec=BackgroundTasks)
    res = await orchestrator.run(mock_req, bg_tasks)

    assert res["response"] == "Python is versatile."
    assert res["tool_steps"] == 1
    assert len(res["tool_trace"]) == 1
    assert res["tool_trace"][0]["tool"] == "web.search"
    mock_runtime.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_orchestrator_fallback_to_gemini(mock_req, monkeypatch):
    """If secondary provider fails in agent mode, automatically falls back to Gemini 3.1 Flash Lite."""
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ENABLED", True)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "mock-gemini-key")
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite")
    monkeypatch.setattr(settings, "GEMINI_SECONDARY_FALLBACK_MODEL", "gemini-2.5-flash")

    context_anthropic = ChatContext(
        persona="You are Zauq",
        mode="hangout",
        temperature=0.7,
        provider="anthropic",
        model_name="claude-sonnet-4-5",
        enable_search=False,
        thinking_enabled=False,
        allow_code_exec=False,
        media_parts=[],
        working_messages=[{"role": "user", "content": "Help me"}],
    )

    mock_cb = MagicMock()
    mock_cb.build = AsyncMock(return_value=context_anthropic)

    mock_cap = MagicMock()
    mock_cap.select_tools = MagicMock(return_value=[])

    mock_runtime = MagicMock()
    mock_run_fallback = AgentRunResult(
        final_response="Fallback response from Gemini 3.1 Flash Lite.",
        tool_trace=[],
        tool_steps=0,
        model_turns=1,
    )
    mock_runtime.run = AsyncMock(
        side_effect=[
            RuntimeError("Anthropic API credit limit reached"),
            mock_run_fallback,
        ]
    )

    orchestrator = ChatOrchestrator(
        context_builder_inst=mock_cb,
        runtime=mock_runtime,
        cap_router=mock_cap,
    )

    bg_tasks = MagicMock(spec=BackgroundTasks)
    res = await orchestrator.run(mock_req, bg_tasks)

    assert res["fallback_triggered"] is True
    assert res["original_provider"] == "anthropic"
    assert res["provider"] == "gemini"
    assert res["model"] == "gemini-3.1-flash-lite"
    assert res["response"] == "Fallback response from Gemini 3.1 Flash Lite."
    assert mock_runtime.run.await_count == 2


@pytest.mark.asyncio
async def test_orchestrator_intra_gemini_and_cascading_fallback(mock_req, monkeypatch):
    """Intra-Gemini failure cascades to gemini-3.1-flash-lite and then gemini-2.5-flash on 503."""
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ENABLED", False)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "mock-gemini-key")
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite")
    monkeypatch.setattr(settings, "GEMINI_SECONDARY_FALLBACK_MODEL", "gemini-2.5-flash")

    ctx_pro = ChatContext(
        persona="You are Zauq",
        mode="dev",
        temperature=0.2,
        provider="gemini",
        model_name="gemini-2.5-pro",
        enable_search=False,
        thinking_enabled=True,
        allow_code_exec=True,
        media_parts=[],
        working_messages=[{"role": "user", "content": "Explain consensus"}],
    )

    mock_cb = MagicMock()
    mock_cb.build = AsyncMock(return_value=ctx_pro)

    mock_router = MagicMock()
    mock_router.generate = AsyncMock(
        side_effect=[
            RuntimeError("Gemini 2.5 Pro quota exceeded (429)"),
            RuntimeError("Gemini 3.1 Flash Lite 503 UNAVAILABLE"),
            "Recovered via secondary safety net Gemini 2.5 Flash.",
        ]
    )

    orchestrator = ChatOrchestrator(context_builder_inst=mock_cb, router=mock_router)
    res = await orchestrator.run(mock_req, BackgroundTasks())

    assert res["fallback_triggered"] is True
    assert res["original_provider"] == "gemini"
    assert res["original_model"] == "gemini-2.5-pro"
    assert res["provider"] == "gemini"
    assert res["model"] == "gemini-2.5-flash"
    assert "Recovered via secondary safety net" in res["response"]
    assert mock_router.generate.await_count == 3


@pytest.mark.asyncio
async def test_orchestrator_primary_timeout_triggers_fallback_before_504(mock_req, monkeypatch):
    """A hung primary model times out at the per-attempt cap and completes via gemini-3.1-flash-lite."""
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ENABLED", False)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "mock-gemini-key")
    monkeypatch.setattr(settings, "AGENT_TOTAL_TIMEOUT_SECONDS", 1.5)
    monkeypatch.setattr(settings, "PROVIDER_CALL_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite")

    ctx_qwen = ChatContext(
        persona="You are Zauq",
        mode="dev",
        temperature=0.2,
        provider="qwen",
        model_name="qwen-plus",
        enable_search=False,
        thinking_enabled=False,
        allow_code_exec=False,
        media_parts=[],
        working_messages=[{"role": "user", "content": "Quick check"}],
    )
    mock_cb = MagicMock(build=AsyncMock(return_value=ctx_qwen))

    async def fake_generate(**kwargs):
        if kwargs.get("provider") == "qwen":
            await asyncio.sleep(5.0)
        return "Fast answer from gemini-3.1-flash-lite"

    mock_router = MagicMock(generate=AsyncMock(side_effect=fake_generate))
    orchestrator = ChatOrchestrator(context_builder_inst=mock_cb, router=mock_router)
    res = await orchestrator.run(mock_req, BackgroundTasks())

    assert res["fallback_triggered"] is True
    assert res["provider"] == "gemini"
    assert res["model"] == "gemini-3.1-flash-lite"
    assert res["response"] == "Fast answer from gemini-3.1-flash-lite"


@pytest.mark.asyncio
async def test_orchestrator_auto_detects_deep_research_in_normal_chat(mock_req, monkeypatch):
    """Conversational 'do a deep research on:' in normal chat activates fetch_top_n=5."""
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ENABLED", False)
    prompt = (
        "Zauq... do a deep research on:\n"
        "Does NASA has released the data for the NASA Build an App challenge. "
        "the challenge will be: Flame in Freefall: AI-Powered Fire Safety Insights from Microgravity Combustion Data."
    )
    mock_req.deep_search = False
    mock_req.enable_web_search = None
    mock_req.messages = [{"role": "user", "content": prompt}]

    ctx = ChatContext(
        persona="You are Zauq",
        mode="dev",
        temperature=0.2,
        provider="gemini",
        model_name="gemini-3.1-flash-lite",
        enable_search=True,
        thinking_enabled=True,
        allow_code_exec=True,
        media_parts=[],
        working_messages=[{"role": "user", "content": prompt}],
    )
    mock_cb = MagicMock(build=AsyncMock(return_value=ctx))
    mock_router = MagicMock(generate=AsyncMock(return_value="NASA Space Apps data summary."))
    mock_search_data = {
        "context_text": "### Multi-Source Web Research Evidence:\nFlame in Freefall details.",
        "results": [{"title": "Flame in Freefall", "url": "https://www.spaceappschallenge.org/2026/challenges/flame-in-freefall/", "snippet": "NASA data"}],
        "search_calls": 3,
        "pages_fetched": 1,
    }

    orchestrator = ChatOrchestrator(context_builder_inst=mock_cb, router=mock_router)
    with patch.object(search_service, "search_and_fetch", new_callable=AsyncMock, return_value=mock_search_data) as mock_saf:
        res = await orchestrator.run(mock_req, BackgroundTasks())
        assert res["response"] == "NASA Space Apps data summary."
        assert mock_saf.call_args.kwargs["fetch_top_n"] == 5
