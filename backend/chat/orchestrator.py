from __future__ import annotations
import re
import time
import uuid
import asyncio
import logging
from typing import Any, Dict, Optional
from fastapi import BackgroundTasks, HTTPException

from backend.config import settings
from backend.models.router import model_router
from backend.agent.runtime import agent_runtime, AgentRunResult, AgentRuntime
from backend.agent.capability_router import capability_router, CapabilityRouter
from backend.chat.context_builder import context_builder, ChatContext, ChatContextBuilder
from backend.parsers.file_parser import extract_generated_files
from backend.integrations.web_search import web_search_engine
from backend.search.service import search_service, should_deep_search
from backend.search.gate import decide_search, SearchDecision
from backend.search.quota import serper_quota
from backend.chat.mentions import sanitize_discord_mentions
from backend.memory.metrics import log_request_metric
from backend.memory.episodic import extract_and_store_user_memories
from backend.security.sanitizer import sanitize_secrets
from backend.agent.rollout import feature_enabled
from backend.models.capabilities import supports_native_tools
from backend.security.prompt_guard import fence_tool_data

logger = logging.getLogger("zauq.chat.orchestrator")


class ChatOrchestrator:
    """Orchestrates chat requests across context building, agent runtime, and model fallbacks."""

    def __init__(
        self,
        context_builder_inst: Optional[ChatContextBuilder] = None,
        router: Optional[Any] = None,
        runtime: Optional[AgentRuntime] = None,
        cap_router: Optional[CapabilityRouter] = None,
    ) -> None:
        self.context_builder = context_builder_inst or context_builder
        self.model_router = router or model_router
        self.agent_runtime = runtime or agent_runtime
        self.capability_router = cap_router or capability_router

    @staticmethod
    def _extract_last_user_text(req: Any) -> str:
        sq = getattr(req, "search_query", None)
        if isinstance(sq, str) and sq.strip():
            return sq
        msgs = getattr(req, "messages", None)
        if isinstance(msgs, list):
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") == "user":
                    content = m.get("content", "")
                    if isinstance(content, str):
                        return content
        return ""

    @classmethod
    def _is_deep_research_request(cls, req: Any) -> bool:
        if bool(getattr(req, "deep_search", False)) is True:
            return True
        if getattr(req, "enable_web_search", None) is False:
            return False
        return should_deep_search(cls._extract_last_user_text(req))

    @staticmethod
    def _get_fallback_candidates(provider: str, model_name: str) -> list[tuple[str, str]]:
        """Build ordered Gemini fallback candidates, avoiding repeating the failed model."""
        if not settings.GEMINI_API_KEY:
            return []
        curr = ((provider or "").lower().strip(), (model_name or "").strip())
        primary_fb = (getattr(settings, "GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite") or "gemini-3.1-flash-lite").strip()
        secondary_fb = (getattr(settings, "GEMINI_SECONDARY_FALLBACK_MODEL", "gemini-2.5-flash") or "").strip()

        candidates: list[tuple[str, str]] = []
        if primary_fb and ("gemini", primary_fb) != curr:
            candidates.append(("gemini", primary_fb))
        if secondary_fb and ("gemini", secondary_fb) != curr and ("gemini", secondary_fb) not in candidates:
            candidates.append(("gemini", secondary_fb))
        return candidates

    @staticmethod
    def _compute_primary_attempt_timeout(
        deep: bool,
        file_generation: bool,
        has_fallbacks: bool,
        deadline: Optional[float],
    ) -> Optional[float]:
        """Cap primary provider wait time so hung upstreams trigger fallback before the 504 deadline."""
        if file_generation or not has_fallbacks:
            return None
        cap = settings.PROVIDER_DEEP_CALL_TIMEOUT_SECONDS if deep else settings.PROVIDER_CALL_TIMEOUT_SECONDS
        if deadline is not None:
            remaining = max(0.05, deadline - time.monotonic())
            reserve = min(40.0 if deep else 25.0, remaining * 0.4)
            return max(0.05, min(cap, remaining - reserve))
        return max(0.05, cap)

    async def run(self, req: Any, background_tasks: BackgroundTasks) -> Dict[str, Any]:
        from backend.memory.usage import usage_records
        records = []
        request_id = f"req_{uuid.uuid4().hex[:10]}"
        started = time.monotonic()
        token = usage_records.set(records)
        deep = self._is_deep_research_request(req)
        file_generation = getattr(req, 'file_generation', False) is True
        limit = settings.FILE_GENERATION_TIMEOUT_SECONDS if file_generation else (settings.AGENT_DEEP_RESEARCH_TIMEOUT_SECONDS if deep else settings.AGENT_TOTAL_TIMEOUT_SECONDS)
        effective_timeout = max(.01, min(limit, 600 if file_generation else (180 if deep else 90)))
        deadline = started + effective_timeout
        try:
            async with asyncio.timeout(effective_timeout):
                return await self._run(req, background_tasks, request_id, deep=deep, deadline=deadline)
        except TimeoutError:
            await self._record_failure(req, records, request_id, started, 'timeout')
            raise HTTPException(status_code=504, detail='Request deadline exceeded. Any completed external actions will not be replayed.')
        except Exception:
            await self._record_failure(req, records, request_id, started, 'error')
            raise
        finally:
            usage_records.reset(token)

    async def _record_failure(self, req, records, request_id, started, status):
        last = records[-1] if records else {}
        try:
            async with asyncio.timeout(2):
                await log_request_metric(req.guild_id, req.channel_id, req.user_id,
                    {"ollama":2,"kaggle":3}.get(last.get('provider'),1),
                    last.get('provider','unknown'),last.get('model','unknown'),
                    int((time.monotonic()-started)*1000),request_id=request_id,
                    provider_usage=records,status=status)
        except Exception:
            logger.warning('Failure metric unavailable request_id=%s status=%s',request_id,status)

    async def _run(
        self,
        req: Any,
        background_tasks: BackgroundTasks,
        request_id: str,
        *,
        deep: Optional[bool] = None,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Execute chat completion request."""
        start_time = time.time()
        effective_deep = self._is_deep_research_request(req) if deep is None else deep
        file_generation = getattr(req, "file_generation", False) is True
        ctx: ChatContext = await self.context_builder.build(req)

        provider = ctx.provider
        model_name = ctx.model_name
        original_provider = provider
        original_model = model_name
        was_fallback = False

        tool_trace = []
        tool_steps = 0
        search_calls = 0
        pages_fetched = 0
        sandbox_calls = 0
        mcp_calls = 0
        tool_failures = 0
        input_tokens: Optional[int] = None
        output_tokens: Optional[int] = None
        agent_run_id: Optional[str] = None
        agent_duration_ms: Optional[int] = None

        # Route Path: Bounded Agent Runtime (v4)
        runtime_enabled = ctx.agent_runtime_enabled if ctx.agent_runtime_enabled is not None else feature_enabled('agent',req.channel_id,req.guild_id)
        runtime_enabled = runtime_enabled and supports_native_tools(provider, model_name) and not file_generation
        evidence_urls = set()
        search_error = None
        research_meta: Optional[Dict[str, Any]] = None
        incomplete = False
        followup_allowed = False
        configured_steps = settings.AGENT_DEEP_MAX_TOOL_STEPS if effective_deep else settings.AGENT_MAX_TOOL_STEPS
        step_limit = max(0, min(configured_steps, 8))

        # Extract query strictly from raw req.messages / req.search_query — NEVER from
        # ctx.working_messages where untrusted attachment text has been appended.
        raw_user_text = self._extract_last_user_text(req)
        has_attachments = bool(getattr(req, "attachments", None))
        explicit_retrieval = (
            req.enable_web_search is True
            or bool(getattr(req, "deep_search", False))
            or bool(getattr(req, "search_query", None))
            or bool(req.search_category and req.search_category != "all")
            or bool(ctx.enable_search and req.enable_web_search is not False)
        )
        decision = await decide_search(
            raw_user_text,
            enable_web_search=True if (explicit_retrieval and req.enable_web_search is not False) else req.enable_web_search,
            deep_search=effective_deep,
            search_query=req.search_query,
            search_category=req.search_category or "all",
            has_attachments=has_attachments,
            # In native-tool agent mode, let the model itself decide borderline calls (no redundant classifier call)
            allow_classifier=not runtime_enabled,
        )
        if decision.action == "deep_search":
            effective_deep = True

        # Retrieval has one owner for every provider and both HTTP response modes.
        retrieval_requested = req.enable_web_search is not False and decision.should_search
        url_fetch_requested = req.enable_web_search is not False and decision.action == "fetch_only"

        if retrieval_requested and step_limit == 0:
            search_error = "Request tool budget disables retrieval."
        if ctx.working_messages and retrieval_requested and step_limit > 0:
            target = next((m for m in reversed(ctx.working_messages) if m.get("role") == "user"), None)
            if target:
                query = decision.query or raw_user_text
                match = re.search(r"following query:\s*[\"']([^\"']+)", query)
                if match:
                    query = match.group(1)
                is_explicit = decision.source == "explicit"
                fetch_n = 5 if effective_deep else min(max(1, settings.WEB_FETCH_MAX_PAGES), 2)
                max_res = max(1, min(int(getattr(settings, "SERPER_QUERY_NUM_RESULTS", 10)), 10))
                data = await search_service.search_and_fetch(
                    query=query,
                    max_results=max_res,
                    fetch_top_n=fetch_n,
                    category=decision.category or req.search_category or "all",
                    freshness=decision.freshness,
                    is_explicit=is_explicit,
                    use_planner=effective_deep,
                    bypass_cache=bool(getattr(req, "bypass_cache", False)),
                )
                search_calls += data.get("search_calls", 1)
                pages_fetched += data.get("pages_fetched", sum(bool(p.get("fetched", False)) for p in data.get("roamed_pages", [])))
                all_urls = set(data.get("all_urls") or [])
                all_urls.update(r["url"] for r in data.get("results", []) if r.get("url"))
                evidence_urls = all_urls
                search_error = data.get("error")
                success = bool(data.get("context_text")) and not search_error
                tool_failures += int(not success)
                target["content"] += "\n\n" + fence_tool_data(
                    "web.research",
                    data.get("context_text") or search_error or "No live evidence was found.",
                )
                ctx.persona += (
                    "\n[WEB RESEARCH SYNTHESIS RULES]: Cite claims inline using [Title](url) from the supplied evidence ONLY. "
                    "Sources are tagged [S1], [S2], ... with publication dates when known. "
                    "Prefer newer primary sources over older secondary summaries, flag contradictions between sources, "
                    "and explicitly note when a claim relies on a 'SEARCH SNIPPET ONLY' entry rather than a fetched page. "
                    "If retrieval failed or quota was reached, state clearly that live sources could not be verified."
                )
                tool_trace.append({"tool": "web.search", "success": success, "duration_ms": int((time.time() - start_time) * 1000)})
                tool_steps += 1
                sources_list = data.get("sources")
                if sources_list is None:
                    roamed_by_url = {p.get("url"): p for p in (data.get("roamed_pages") or []) if p.get("url")}
                    sources_list = [
                        {
                            "title": r.get("title") or r.get("url"),
                            "url": r.get("url"),
                            "published_at": r.get("published_at"),
                            "fetched": bool((roamed_by_url.get(r.get("url")) or {}).get("fetched", False)),
                        }
                        for r in (data.get("results") or [])
                        if r.get("url")
                    ][:10]
                research_meta = {
                    "queries_run": len(data.get("queries") or [query]),
                    "pages_fetched": data.get("pages_fetched", 0),
                    "attempted_fetches": data.get("attempted_fetches", 0),
                    "degraded": bool(data.get("degraded", False)),
                    "from_cache": bool(data.get("from_cache", False)),
                    "quota_exhausted": bool(data.get("quota_exhausted", False)),
                    "provider": data.get("provider", "serper"),
                    "freshness": data.get("freshness"),
                    "gate_action": decision.action,
                    "gate_reason": decision.reason,
                    "sources": sources_list,
                }
                # Bounded 2-hop iterative follow-up allowed in deep agent mode when quota permits
                if (
                    runtime_enabled
                    and effective_deep
                    and not data.get("quota_exhausted", False)
                    and (getattr(settings, "AGENT_DEEP_FOLLOWUP_SEARCHES", 0) > 0 or getattr(settings, "AGENT_DEEP_FOLLOWUP_FETCHES", 0) > 0)
                ):
                    followup_allowed = True
        elif ctx.working_messages and not retrieval_requested and req.enable_web_search is not False and (
            url_fetch_requested or not runtime_enabled
        ):
            target = next((m for m in reversed(ctx.working_messages) if m.get("role") == "user"), None)
            if target and (url_fetch_requested or (decision.source == "legacy" and decision.action != "none")):
                for url in web_search_engine.extract_urls(raw_user_text)[:min(2, step_limit)]:
                    t0 = time.monotonic()
                    result = await search_service.fetch(url, max_chars=5000)
                    dur_ms = int((time.monotonic() - t0) * 1000)
                    pages_fetched += int(result.success)
                    tool_steps += 1
                    tool_failures += int(not result.success)
                    target["content"] += "\n\n" + fence_tool_data("web.fetch", result.content if result.success else "Page retrieval failed.")
                    tool_trace.append({"tool": "web.fetch", "success": result.success, "duration_ms": dur_ms})
        remaining_steps = max(0, step_limit - tool_steps)
        fallback_candidates = self._get_fallback_candidates(provider, model_name)
        primary_timeout = self._compute_primary_attempt_timeout(
            effective_deep, file_generation, bool(fallback_candidates), deadline
        )

        if runtime_enabled:
            logger.debug("Executing request via v4 Bounded Agent Runtime.")
            selected_tools = self.capability_router.select_tools(
                messages=req.messages,
                provider=provider,
                model_name=model_name,
                enable_web_search=req.enable_web_search,
                deep_search=effective_deep,
                search_query=req.search_query,
                allow_code_exec=ctx.allow_code_exec,
                auto_code_test_mode=ctx.auto_code_test_mode,
                guild_id=req.guild_id,
            )
            mcp_enabled = ctx.mcp_enabled if ctx.mcp_enabled is not None else feature_enabled('mcp',req.channel_id,req.guild_id)
            selected_tools = [
                t for t in selected_tools
                if (t.source != 'mcp' or mcp_enabled)
                and (not (retrieval_requested and t.name.startswith('web.')) or followup_allowed)
            ]
            if any(t.name.startswith("web.") for t in selected_tools):
                if followup_allowed:
                    ctx.persona += (
                        "\n[FOLLOW-UP RESEARCH BUDGET]: Round-1 evidence is attached. Call web.search or web.fetch "
                        "ONLY if a critical claim is contradicted, missing a primary source, or needs date verification."
                    )
                elif not retrieval_requested:
                    ctx.persona += (
                        "\n[CONSERVATIVE WEB ACCESS]: Default to answering from knowledge and provided context. "
                        "Call web.search ONLY when live, post-cutoff, or verifiable external facts are strictly required. "
                        "Prefer 1 focused query; do not search for greetings, general coding, math, or attached documents."
                    )

            followup_search_cap = int(getattr(settings, "AGENT_DEEP_FOLLOWUP_SEARCHES", 1)) if followup_allowed else None
            followup_fetch_cap = int(getattr(settings, "AGENT_DEEP_FOLLOWUP_FETCHES", 2)) if followup_allowed else None

            try:
                if primary_timeout is not None:
                    async with asyncio.timeout(primary_timeout):
                        run_res: AgentRunResult = await self.agent_runtime.run(
                            messages=ctx.working_messages,
                            provider=provider,
                            model_name=model_name,
                            system_prompt=ctx.persona,
                            temperature=ctx.temperature,
                            media_parts=ctx.media_parts,
                            tools=selected_tools,
                            channel_id=req.channel_id,
                            user_id=req.user_id,
                            guild_id=req.guild_id,
                            operating_mode=ctx.mode,
                            allow_code_exec=ctx.allow_code_exec,
                            auto_code_test_mode=ctx.auto_code_test_mode,
                            thinking_enabled=ctx.thinking_enabled,
                            deep_search=effective_deep,
                            max_steps=remaining_steps,
                            max_search_calls=followup_search_cap,
                            max_pages_fetched=followup_fetch_cap,
                        )
                else:
                    run_res = await self.agent_runtime.run(
                        messages=ctx.working_messages,
                        provider=provider,
                        model_name=model_name,
                        system_prompt=ctx.persona,
                        temperature=ctx.temperature,
                        media_parts=ctx.media_parts,
                        tools=selected_tools,
                        channel_id=req.channel_id,
                        user_id=req.user_id,
                        guild_id=req.guild_id,
                        operating_mode=ctx.mode,
                        allow_code_exec=ctx.allow_code_exec,
                        auto_code_test_mode=ctx.auto_code_test_mode,
                        thinking_enabled=ctx.thinking_enabled,
                        deep_search=effective_deep,
                        max_steps=remaining_steps,
                        max_search_calls=followup_search_cap,
                        max_pages_fetched=followup_fetch_cap,
                    )
            except Exception as runtime_err:
                if not fallback_candidates:
                    raise runtime_err

                last_err: Exception = runtime_err
                run_res = None  # type: ignore[assignment]
                for fb_provider, fb_model in fallback_candidates:
                    logger.warning(
                        f"Agent runtime failed with {provider}/{model_name} ({last_err}). "
                        f"Falling back to {fb_provider}/{fb_model}."
                    )
                    gemini_tools = self.capability_router.select_tools(
                        messages=req.messages,
                        provider=fb_provider,
                        model_name=fb_model,
                        enable_web_search=req.enable_web_search,
                        deep_search=effective_deep,
                        search_query=req.search_query,
                        allow_code_exec=ctx.allow_code_exec,
                        auto_code_test_mode=ctx.auto_code_test_mode,
                        guild_id=req.guild_id,
                    )
                    gemini_tools = [
                        t for t in gemini_tools
                        if t.risk == 'read'
                        and (t.source != 'mcp' or mcp_enabled)
                        and (not (retrieval_requested and t.name.startswith('web.')) or followup_allowed)
                    ]
                    try:
                        run_res = await self.agent_runtime.run(
                            messages=ctx.working_messages,
                            provider=fb_provider,
                            model_name=fb_model,
                            system_prompt=ctx.persona,
                            temperature=ctx.temperature,
                            media_parts=ctx.media_parts,
                            tools=gemini_tools,
                            channel_id=req.channel_id,
                            user_id=req.user_id,
                            guild_id=req.guild_id,
                            operating_mode=ctx.mode,
                            allow_code_exec=ctx.allow_code_exec,
                            auto_code_test_mode=ctx.auto_code_test_mode,
                            thinking_enabled=ctx.thinking_enabled,
                            deep_search=effective_deep,
                            max_steps=remaining_steps,
                            max_search_calls=followup_search_cap,
                            max_pages_fetched=followup_fetch_cap,
                        )
                        provider = fb_provider
                        model_name = fb_model
                        was_fallback = True
                        break
                    except Exception as fb_err:
                        last_err = fb_err
                        provider = fb_provider
                        model_name = fb_model

                if run_res is None:
                    raise last_err

            incomplete = run_res.incomplete
            raw_response_text = run_res.final_response
            tool_trace += run_res.tool_trace
            tool_steps += run_res.tool_steps
            search_calls += run_res.search_calls
            pages_fetched += run_res.pages_fetched
            sandbox_calls = run_res.sandbox_calls
            mcp_calls = run_res.mcp_calls
            tool_failures += run_res.tool_failures
            input_tokens = run_res.input_tokens
            output_tokens = run_res.output_tokens
            agent_run_id = run_res.agent_run_id
            agent_duration_ms = run_res.duration_ms

        # Route Path: Legacy v3 Generation (Backward Compatibility)
        else:
            logger.debug("Executing request via v3 Direct Generation path.")
            pass_enable_search = False

            gen_kwargs: Dict[str, Any] = {
                "messages": ctx.working_messages,
                "provider": provider,
                "model_name": model_name,
                "system_prompt": ctx.persona,
                "temperature": ctx.temperature,
                "media_parts": ctx.media_parts,
                "enable_search": pass_enable_search,
                "thinking_enabled": ctx.thinking_enabled,
            }
            if getattr(ctx, "endpoint_url", ""):
                gen_kwargs["endpoint_url"] = ctx.endpoint_url

            try:
                if primary_timeout is not None:
                    async with asyncio.timeout(primary_timeout):
                        raw_response_text = await self.model_router.generate(**gen_kwargs)
                else:
                    raw_response_text = await self.model_router.generate(**gen_kwargs)
            except Exception as prov_err:
                if not fallback_candidates:
                    raise prov_err

                last_err = prov_err
                raw_response_text = None  # type: ignore[assignment]
                for fb_provider, fb_model in fallback_candidates:
                    logger.warning(
                        f"Provider '{provider}' ('{model_name}') failed ({last_err}). "
                        f"Gracefully falling back to {fb_provider}/{fb_model}."
                    )
                    try:
                        raw_response_text = await self.model_router.generate(
                            messages=ctx.working_messages,
                            provider=fb_provider,
                            model_name=fb_model,
                            system_prompt=ctx.persona,
                            temperature=ctx.temperature,
                            media_parts=ctx.media_parts,
                            enable_search=pass_enable_search,
                            thinking_enabled=ctx.thinking_enabled,
                        )
                        provider = fb_provider
                        model_name = fb_model
                        was_fallback = True
                        break
                    except Exception as fb_err:
                        last_err = fb_err
                        provider = fb_provider
                        model_name = fb_model

                if raw_response_text is None:
                    raise last_err

        if search_error:
            if research_meta and research_meta.get("quota_exhausted"):
                raw_response_text += f"\n\nLive research skipped: {search_error}"
            else:
                raw_response_text += "\n\nLive research unavailable; current sources could not be verified."

        if retrieval_requested:
            from backend.search.citations import validate_citations
            raw_response_text = validate_citations(raw_response_text, evidence_urls)

        # Extract generated files from response
        clean_response_text, extracted_files = extract_generated_files(raw_response_text)
        clean_response_text = sanitize_secrets(clean_response_text)
        clean_response_text, allowed_mention_ids = sanitize_discord_mentions(
            clean_response_text,
            getattr(req, "participants", None),
        )
        for f in extracted_files:
            if isinstance(f, dict) and "content" in f and isinstance(f["content"], str):
                f["content"] = sanitize_secrets(f["content"])

        from backend.memory.usage import usage_records
        records = usage_records.get() or []
        if records:
            input_tokens = sum(r['input_tokens'] or 0 for r in records) if all(r['input_tokens'] is not None for r in records) else None
            output_tokens = sum(r['output_tokens'] or 0 for r in records) if all(r['output_tokens'] is not None for r in records) else None
        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(
            f"request_id={request_id} provider={provider} model={model_name} status=ok duration={duration_ms}ms"
        )
        background_tasks.add_task(
            log_request_metric,
            guild_id=req.guild_id,
            channel_id=req.channel_id,
            user_id=req.user_id,
            tier={"ollama": 2, "kaggle": 3}.get(provider, 1),
            provider=provider,
            model_name=model_name,
            response_time_ms=duration_ms,
            tool_steps=tool_steps,
            search_calls=search_calls,
            pages_fetched=pages_fetched,
            sandbox_calls=sandbox_calls,
            mcp_calls=mcp_calls,
            tool_failures=tool_failures,
            agent_duration_ms=agent_duration_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_id=request_id,
            agent_run_id=agent_run_id,
            provider_usage=records,
            status="partial" if incomplete else "ok",
        )

        if req.user_id:
            background_tasks.add_task(
                extract_and_store_user_memories,
                user_id=req.user_id,
                messages=req.messages + [{"role": "assistant", "content": clean_response_text}],
                provider=provider,
                model_name=model_name,
            )

        resp_payload: Dict[str, Any] = {
            "mode": ctx.mode,
            "provider": provider,
            "model": model_name,
            "response": clean_response_text,
            "files": extracted_files,
            "thinking_enabled": ctx.thinking_enabled,
            "fallback_triggered": was_fallback,
            "original_provider": original_provider if was_fallback else None,
            "original_model": original_model if was_fallback else None,
            "request_id": request_id,
            "incomplete": incomplete,
            "research_error": search_error,
            "allowed_mention_user_ids": allowed_mention_ids,
        }

        # Include tool metadata when running in agent mode
        if runtime_enabled or tool_steps > 0:
            resp_payload["tool_trace"] = tool_trace
            resp_payload["tool_steps"] = tool_steps
        if research_meta is not None:
            research_meta["serper_quota"] = serper_quota.snapshot()
            resp_payload["research_meta"] = research_meta

        return resp_payload


chat_orchestrator = ChatOrchestrator()
