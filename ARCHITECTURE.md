# Zauq v4.5.0 architecture

```mermaid
flowchart TD
    D[Discord] --> B[Bot: commands, context delivery, approval UI]
    B --> O[Backend: authenticated chat orchestration]
    O --> C[Context builder: profile, persona, memory, attachments]
    O --> R[Search service: Serper, cache, safe fetching, evidence]
    O --> A[Bounded agent runtime]
    O --> P[Model router and direct provider adapters]
    A --> P
    A --> E[Tool executor: selection, schema, policy, timeout]
    E --> M[Scoped MCP client]
    E --> S[Separate sandbox runner]
    E --> H[Signed pending actions]
    H --> B
    S --> K[Docker execution containers]
    C --> DB[Supabase / pgvector]
    H --> DB
    O --> DB
```

## Ownership

`bot/client.py` subclasses `commands.Bot` (`ZauqBot`) so cog loading, plugins, and `reminder_polling_loop()` start strictly once in `setup_hook()` (with background tasks held in a strong set and the reminder task cancelled on `close()`). It defaults to `discord.AllowedMentions.none()` bot-wide, runs pre-mention content moderation on raw messages via a 60s guild config cache, enforces owner/admin authorization on `!sync` and requires `is_owner` for DM admin commands, restricts thread responses to mentioned/replied/bot-owned threads, claims reminders atomically (`delivering_at` with 5-minute stale-claim recovery), fires XP awards non-blockingly with encoded query parameters, builds a deduplicated participant directory (speaker + replied author + mentions + last 8 channel speakers), annotates group history with `[username / DisplayName]:`, expands incoming `<@id>` mentions, handles admin in-chat `set tunnel` shortcuts, and replaces the `"Thinking..."` placeholder with a fresh reply when intentionally pinging allowed users. Slash command cogs use the shared authenticated API-client factory (`admin=True` forwards `X-Zauq-Admin-Token` for privileged mutations). The backend is the authority for available tools and execution policy; the bot does not maintain a separate MCP registry.

`backend/chat/context_builder.py` uses neutral open-source Dev/Hangout seeds (no hardcoded creator/company text), loads optional per-channel `system_persona_prompt` overrides while always appending `PROMPT_INJECTION_DIRECTIVE`, injects `[DISCORD CONVERSATION CONTEXT]` even with zero saved memories, resolves Tier-3 endpoint inheritance (`channel → server → .env`), and retrieves thresholded semantic memory/lore (`LORE_MATCH_THRESHOLD`, merging active guild + `"global"` lore without blind table dumps, using a 30s bounded embedding cache in `backend/memory/embeddings.py`). `backend/chat/mentions.py` validates outgoing mentions against the participant allowlist (max `DISCORD_MAX_MENTIONS_PER_REPLY`, stripping unknown IDs/roles and neutralizing `@everyone`/`@here` outside code blocks). `backend/chat/orchestrator.py` owns the 3-tier autonomous search gate, explicit/category/deep retrieval (always extracting queries from raw `req.messages`, never from `ctx.working_messages` with appended attachment text, supporting `bypass_cache`), dispatch, transparent fallback, file extraction, redaction and request accounting. Both normal chat and buffered HTTP streaming use this path.

Backend security middleware enforces dual-key separation: `INTERNAL_API_KEY` (`X-Zauq-Token`) authenticates internal callers, while `require_admin_token` (`ADMIN_API_KEY` / `X-Zauq-Admin-Token`, falling back to `INTERNAL_API_KEY` when unset) gates admin and privileged configuration/mutation endpoints as well as global lore and GitHub ingestion. Self-service user memory deletion uses `DELETE /api/memory/purge` under `INTERNAL_API_KEY`. Constant-time comparisons encode to UTF-8 bytes to reject non-ASCII headers safely. `RateLimitMiddleware` isolates endpoint-namespaced buckets with higher internal limits for XP awards, reminder state transitions, and admin config checks, while local fallback caches in `db.py` and model/SSRF modules are strictly bounded.

`backend/models/router.py` dispatches direct generation, native streaming and native agent turns. Provider adapters translate tool declarations and preserve their own native continuation state: Gemini thought signatures and function IDs, Claude signed thinking blocks (flattening tool blocks on tool-free final synthesis and prepending a leading user turn only at HTTP payload assembly), and compatible reasoning/tool messages. `KaggleClient` validates dynamic HTTPS Tier-3 endpoints via SSRF public-IP checks (and optional `TIER3_ALLOWED_HOSTS`) at both save time and request time, pins validated public IPs with `Host`/TLS SNI, probes `/v1/models` (auto-detecting the hosted model) with a bounded 30s cache, forwards `model_name`, and scopes global `KAGGLE_API_KEY` forwarding (`TIER3_ALLOWED_HOSTS` → matching `KAGGLE_TUNNEL_URL` origin → owner-only HTTPS dynamic tunnels). Background memory extraction and moderation use `AUXILIARY_MODEL` (defaulting to `GEMINI_FALLBACK_MODEL`) when Gemini is configured. Media preprocessing is cached per digest and tracked per provider/model without mutating caller messages.

`backend/agent/capability_router.py` chooses a small relevant tool set from the original request. Retrieved content cannot grant tools. Non-tool models use direct generation with deterministic retrieval. `backend/agent/runtime.py` manages budgets, calls, observations, duplicate detection, one optional code repair and final synthesis. A failure after tools returns an incomplete result instead of restarting tool execution under a fallback model.

`backend/tools/` owns specs, aliases, registration, JSON Schema validation and policy. Execution independently enforces the selected set, risk, guild scope, automatic mode and channel permission. Tool output is sanitized, capped and fenced before returning to a model.

`backend/search/` owns:
- `gate.py`: 3-tier low-credit internet access gate (`Tier 0` fast skip/URL-only, `Tier 1` word-boundary live triggers, `Tier 2` fail-closed micro-classifier). In native-tool agent mode, Tier 2 is skipped so the model chooses tool calls itself under conservative instructions.
- `quota.py`: daily UTC counter for uncached Serper HTTP calls (persisted locally to `logs/serper_quota.json`), with a reserve share for explicit `/search`.
- `providers/`: `SearchProvider` protocol, Serper (`num=10`, `tbs` freshness, `answerBox`/`knowledgeGraph`/`peopleAlsoAsk`, `published_at`), and the free public arXiv Atom API used in hybrid mode for `category:arxiv`.
- `fetcher.py`: non-blocking SSRF validation (`is_safe_public_url_async`), multi-IP connect fallback keeping resolved public IP pinned with `Host` and TLS SNI, redirect revalidation, byte caps and gzip bomb guards, URL fetch caching, optional `JINA_API_KEY`, Jina circuit breaker, soft-error/bot-wall detection, block-aware stdlib HTML extraction, `application/pdf` parsing via `pypdf`, and native arXiv paper fast-path.
- `service.py` & `citations.py`: optional LLM query planner with domain-neutral fallback, canonical URL deduplication, RRF fusion, domain diversity, bounded fetch backfill, 30k pre-excerpt fetch window reduced via Unicode BM25 section ranking, numbered `[S1]` evidence tags with dates, and canonicalized citation validation. Standard chat does not use native Gemini grounding.

In agent mode with `deep_search=True`, the orchestrator may keep a small bounded follow-up allowance (`AGENT_DEEP_FOLLOWUP_SEARCHES=1`, `AGENT_DEEP_FOLLOWUP_FETCHES=2`) after Round 1 when quota permits. Standard pre-enriched requests still suppress duplicate `web.*` calls.

`backend/mcp_client/` owns trusted operator configuration, connections, discovery, heartbeat and bounded reconnect attempts. Each connection has one owner task, keeping SDK/AnyIO scope creation and teardown in the same task. Configured HTTP headers are supplied to the actual transport. Core backend secrets are blocked from `${VAR}` interpolation, reserved `namespace_prefix` values are rejected, and newly discovered tools stay disabled unless explicitly listed in `allowed_tools` (`tool_risks` sets risk only).

`backend/actions/` owns signed immutable previews, expiry, authorization and conditional lifecycle transitions. `GET /api/actions/{id}` returns `PendingActionPublic` without HMAC signatures, `approve`/`deny` reject non-admin actions on `"unknown"` initiators and verify admin tokens when `is_admin=True`, Supabase errors block durable action execution (mapping Postgres `22P02` invalid UUIDs to `None`), and offline-created actions use a bounded local store. The execution claim precedes dispatch, providing at-most-once attempts rather than transactional exactly-once guarantees for remote side effects.

`backend/sandbox/` owns the bounded execution semaphore, subprocess pipes and Docker cleanup. Only the runner has Docker access in Compose, isolated on an internal `sandbox_net` network unreachable directly from `bot`. Code moves through an explicit shared daemon-host spool (`0775`), is mounted read-only, and runs under a non-root UID with networking/capabilities disabled, `--ipc none`, `--memory-swap 256m`, `--ulimit nofile=64:64`, `noexec`/`nosuid`/`nodev` tmpfs mounts (`/tmp`, `/dev/shm`), `--label zauq.sandbox=true`, and CPU/memory/PID/time/output limits. The runner itself remains a trusted privileged component.

## Resolution and rollout

Model priority is channel override → guild default → Gemini system default. Tier-3 endpoint priority is channel `model_selection.endpoint_url` → guild `guild_configs.default_endpoint_url` → `.env KAGGLE_TUNNEL_URL` (with safe in-memory fallback if migration `007` is pending). Mode priority is request override → channel override → guild default → Hangout. A request persona override does not grant code execution. Explicit `allow_code_exec=false` wins; auto mode is a separate saved preference.

Agent/MCP access requires the master flag and operator allowlists. A nullable channel preference overrides a nullable guild preference; absent preferences inherit the enabled master state. MCP server guild scope is an additional execution barrier. Configured step caps are bounded by eight regardless of model output.

## Observability and persistence

Request metrics contain IDs, provider/model, tier, latency, tool counters, known tokens, per-provider physical usage and optional estimated model cost. Durable SQL aggregation reads all retained database logs; fallback aggregation explicitly covers the last 1,000 process-local requests. Missing usage/pricing is represented as unknown. Background memory extraction, embeddings and non-model services are separate costs.

[DEPLOYMENT.md](DEPLOYMENT.md) defines release checks. See [PRIVACY.md](PRIVACY.md) for data flows and deletion scope.
