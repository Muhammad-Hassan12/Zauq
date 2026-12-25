"""Regression tests for runtime, tools, models, search, memory, and API router audit fixes."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from backend.agent.runtime import AgentRuntime
from backend.agent.types import AgentModelTurn, ToolCall
from backend.config import settings
from backend.integrations.github_client import GitHubClient, validate_github_segment
from backend.memory import episodic
from backend.models.anthropic_client import AnthropicClient
from backend.models.router import ModelRouter
from backend.search import fetcher
from backend.search.citations import validate_citations
from backend.tools.base import RiskLevel, ToolResult, ToolSpec
from backend.tools.executor import ToolExecutor
from backend.tools.policy import ToolPolicy
from backend.tools.registry import ToolRegistry


@pytest.mark.asyncio
async def test_agent_runtime_includes_stderr_json_on_failed_tool_observation():
    registry = ToolRegistry()

    async def failing_code_exec(arguments):
        return ToolResult(
            tool_name="code.execute",
            success=False,
            content={"stdout": "", "stderr": "NameError: x is not defined", "exit_code": 1},
            error="Exited with code 1",
        )

    registry.register(
        ToolSpec(
            name="code.execute",
            description="Run code",
            input_schema={"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
            risk="privileged",
            enabled=True,
        ),
        failing_code_exec,
    )
    executor = ToolExecutor(registry, ToolPolicy(privileged_allowlist={"code.execute"}))

    seen_observations: list[str] = []

    class RepairRouter:
        async def generate_agent_turn(self, **kwargs):
            msgs = kwargs["messages"]
            for m in msgs:
                if isinstance(m, dict) and m.get("role") == "tool":
                    seen_observations.append(str(m.get("content", "")))
                elif hasattr(m, "role") and getattr(m, "role", None) == "tool":
                    seen_observations.append(str(getattr(m, "content", "")))
            if not seen_observations:
                return AgentModelTurn(
                    text="",
                    tool_calls=[ToolCall(id="call-1", name="code.execute", arguments={"code": "print(x)"})],
                )
            return AgentModelTurn(text="Fixed NameError!", tool_calls=[])

    runtime = AgentRuntime(router=RepairRouter(), executor=executor)
    res = await runtime.run(
        messages=[{"role": "user", "content": "run print(x)"}],
        provider="gemini",
        model_name="gemini-2.5-flash",
        system_prompt="You are helpful.",
        tools=[registry.get("code.execute")],
        allow_code_exec=True,
        auto_code_test_mode="always",
        max_steps=3,
    )
    assert res.final_response == "Fixed NameError!"
    assert seen_observations
    assert "NameError: x is not defined" in seen_observations[0]
    assert "exit_code" in seen_observations[0]


@pytest.mark.asyncio
async def test_tool_executor_preserves_dict_structure_on_large_output():
    registry = ToolRegistry()

    async def big_tool(arguments):
        return ToolResult(
            tool_name="sample.big",
            success=True,
            content={"stdout": "x" * 20000, "exit_code": 0, "summary": "done"},
        )

    registry.register(
        ToolSpec(
            name="sample.big",
            description="Big output",
            input_schema={"type": "object", "properties": {}},
            risk="read",
            enabled=True,
        ),
        big_tool,
    )
    executor = ToolExecutor(registry, ToolPolicy())
    res = await executor.execute("sample.big", {})
    assert res.success is True
    assert isinstance(res.content, dict)
    assert res.content["exit_code"] == 0
    assert res.content["summary"] == "done"
    assert len(res.content["stdout"]) < 20000


@pytest.mark.asyncio
async def test_model_router_preprocess_caches_media_and_does_not_mutate_messages(monkeypatch):
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "ds-test")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "gem-test")
    router = ModelRouter()
    original_messages = [{"role": "user", "content": "Describe this image"}]
    snapshot = json.dumps(original_messages)

    seen_prompts: list[str] = []

    async def fake_deepseek_gen(messages, *args, **kwargs):
        seen_prompts.append(messages[-1]["content"])
        return "ok"

    gem_mock = AsyncMock(return_value="A red square on white background")
    monkeypatch.setattr(router.deepseek_client, "generate", fake_deepseek_gen)
    monkeypatch.setattr(router.gemini_client, "generate", gem_mock)

    images = [{"type": "image", "mime_type": "image/png", "bytes_b64": "iVBORw0KGgo="}]
    await router.generate(
        messages=original_messages,
        provider="deepseek",
        model_name="deepseek-chat",
        media_parts=images,
    )
    await router.generate(
        messages=original_messages,
        provider="deepseek",
        model_name="deepseek-chat",
        media_parts=images,
    )
    assert json.dumps(original_messages) == snapshot
    assert gem_mock.await_count == 1
    assert len(seen_prompts) == 2
    assert "red square" in seen_prompts[0]
    assert "red square" in seen_prompts[1]


def test_anthropic_flattens_tool_history_when_has_tools_false():
    client = AnthropicClient(api_key="test-key")
    messages = [
        {"role": "user", "content": "Check status"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "t1", "name": "web.search", "arguments": {"query": "x"}}],
            "_provider_continuation": {"provider": "anthropic", "content": [{"type": "tool_use", "id": "t1", "name": "web_search", "input": {}}]},
        },
        {"role": "tool", "tool_call_id": "t1", "tool_name": "web.search", "content": "result body", "is_error": False},
    ]
    _, formatted = client._format_messages_and_system(messages, has_tools=False)
    for m in formatted:
        if isinstance(m["content"], list):
            for block in m["content"]:
                assert block.get("type") not in ("tool_use", "tool_result")
        else:
            assert isinstance(m["content"], str)


def test_citations_preserves_wikipedia_parenthesized_urls():
    wiki_url = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    answer = f"See [Python]({wiki_url}) for details."
    validated = validate_citations(answer, {wiki_url})
    assert wiki_url in validated


@pytest.mark.asyncio
async def test_fetcher_does_not_trigger_arxiv_fast_path_on_query_param(monkeypatch):
    arxiv_called = {"flag": False}
    monkeypatch.setattr(fetcher, "is_safe_public_url_async", AsyncMock(return_value=True))
    monkeypatch.setattr(fetcher, "_fetch_via_jina", AsyncMock(return_value=("Direct page text content here", None)))

    from backend.search.providers import arxiv as arxiv_mod

    async def fake_arxiv(url):
        arxiv_called["flag"] = True
        return "arxiv markdown"

    monkeypatch.setattr(arxiv_mod.arxiv_provider, "fetch_paper_markdown", fake_arxiv)
    res = await fetcher.fetch_url("https://example.com/?ref=https://arxiv.org/abs/2401.12345")
    assert res.success is True
    assert arxiv_called["flag"] is False
    assert res.method != "arxiv"


@pytest.mark.asyncio
async def test_episodic_empty_vector_search_returns_empty_list(monkeypatch):
    monkeypatch.setattr(episodic.db_helper, "supabase", MagicMock())
    monkeypatch.setattr(episodic.embedding_client, "get_embedding", AsyncMock(return_value=[0.1, 0.2]))
    monkeypatch.setattr(episodic.db_helper, "search_user_memories_by_vector", AsyncMock(return_value=[]))
    fallback_spy = AsyncMock(return_value=[{"fact_content": "unrelated"}])
    monkeypatch.setattr(episodic.db_helper, "get_user_memories", fallback_spy)

    memories = await episodic.get_relevant_user_memories("u-1", "query")
    assert memories == []
    fallback_spy.assert_not_awaited()


def test_admin_set_role_none_passes_clear_admin_role(monkeypatch):
    monkeypatch.setattr(settings, "DEVELOPMENT_MODE", True)
    from backend.main import app
    from backend.routers import admin as admin_router

    upsert_mock = AsyncMock(return_value={"guild_id": "g1", "admin_role_id": None})
    monkeypatch.setattr(admin_router.db_helper, "upsert_guild_config", upsert_mock)
    client = TestClient(app)
    resp = client.post("/api/admin/set_role", json={"guild_id": "g1", "role_id": None})
    assert resp.status_code == 200
    assert upsert_mock.call_args.kwargs.get("clear_admin_role") is True


def test_games_trivia_forwards_difficulty(monkeypatch):
    monkeypatch.setattr(settings, "DEVELOPMENT_MODE", True)
    from backend.main import app
    from backend.routers import games as games_router

    gen_mock = AsyncMock(
        return_value={"question": "Q?", "options": ["A", "B", "C", "D"], "correct_index": 0, "explanation": "E"}
    )
    monkeypatch.setattr(games_router, "generate_trivia_question", gen_mock)
    client = TestClient(app)
    resp = client.get("/api/games/trivia", params={"guild_id": "g1", "difficulty": "hard"})
    assert resp.status_code == 200
    assert gen_mock.call_args.kwargs.get("difficulty") == "hard"


@pytest.mark.asyncio
async def test_github_client_handles_null_body_and_blocks_traversal(monkeypatch):
    with pytest.raises(ValueError):
        validate_github_segment("../secret", "owner")

    client = GitHubClient()
    from backend.integrations import github_client as gh_mod

    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {"title": "Bug", "body": None, "user": None, "state": "open"}
    fake_http = AsyncMock()
    fake_http.__aenter__.return_value = fake_http
    fake_http.get.return_value = fake_resp
    monkeypatch.setattr(gh_mod.httpx, "AsyncClient", lambda **kwargs: fake_http)

    issue = await client.get_issue("fastapi", "fastapi", 1)
    assert issue["title"] == "Bug"
    assert issue["body"] == "No description provided."
    assert issue["author"] == "unknown"


def test_round2_evidence_urls_survive_validate_citations():
    round2_url = "https://docs.python.org/3/library/asyncio.html"
    text = f"According to [asyncio docs]({round2_url}), tasks run concurrently."
    # Mirrors chat orchestrator merging run_res.evidence_urls before validate_citations
    merged_sources = {round2_url}
    result = validate_citations(text, merged_sources)
    assert round2_url in result
