# Using Zauq v4.5.0

Mention Zauq, reply directly to its message, send it a DM or talk inside a thread where Zauq is mentioned, replied to, or owns the thread (unrelated human threads are ignored). Ordinary conversation does not require slash commands. In group channels, Zauq recognizes active speakers by username and display name, resolves incoming `<@user_id>` mentions, and can safely ping known participants (up to `3` per reply; `@everyone`, `@here`, role pings, and unknown IDs are always blocked). Attach a supported document, image or voice note to ask about it. Availability, stored settings and remote services depend on the operator's deployment.

## Model, tunnel, persona and mode controls

`/model status` reports the selected provider/model, scope (channel/server/system), and active Tier-3 tunnel host when configured. `/model set` takes a tier, provider, optional model ID, optional Tier-3 `tunnel_url`, and channel/server scope; `/model reset` removes the channel override (and its channel-scoped tunnel URL). Model resolution is channel → server → system default. A valid custom model ID is accepted, but account availability is checked by the provider when used, not by autocomplete.

For rotating Tier-3 GPU endpoints (e.g., Cloudflare quick tunnels, ngrok, vLLM, or Ollama tunnels), administrators can connect them **without editing `.env` or restarting**:
- Slash command: `/model tunnel url:https://xxx.trycloudflare.com scope:Channel|Server [model_name] [activate:true]`
- Admin chat shortcut: `@Zauq set tunnel https://xxx.trycloudflare.com` (append `for server` for server-wide default)

Tier-3 URLs must use `https://`, pass SSRF public-IP checks (and optional `TIER3_ALLOWED_HOSTS`), and pass a live `/v1/models` or `/health` probe. In DMs, admin commands require the **bot owner**; connecting dynamic Tier-3 tunnels (`/model tunnel` or `/model set tunnel_url`) also requires the bot owner whenever `KAGGLE_API_KEY` is configured without `TIER3_ALLOWED_HOSTS`. Hosted models are auto-detected from `/v1/models` when omitted. Resolution follows **channel override → server default → `.env KAGGLE_TUNNEL_URL`**.

`/persona set`, `/persona preset` (`Company Dev`, `Study Tutor`, `Strict Concise`, `Bilingual Hangout`), `/persona view`, and `/persona reset` manage a channel's custom system prompt while keeping all security policies active. Default Dev and Hangout personas are neutral open-source prompts; store any creator or organization facts on your instance via `/remember` (e.g., `scope:Global` or `scope:Server`).

| Tier | Providers |
| --- | --- |
| 1 | Gemini, DigitalOcean, Anthropic, Qwen, DeepSeek |
| 2 | Ollama |
| 3 | Kaggle worker |

`/mode` chooses Dev or Hangout for a channel or server. `/mode_reset` clears a channel override. A mode update preserves explicit execution denial and saved auto-test policy. Dev Mode's technical persona alone does not authorize a request to run code.

`/thinking` saves a native-reasoning preference. Its response distinguishes requested and effective support. The implementation enables only verified native controls; unsupported models do not receive a hidden reasoning instruction. Provider-native private thoughts/signatures are preserved internally for continuation and excluded from the visible answer.

Provider fallback may change the answering model when a provider fails before tool execution. The response discloses it. If tools already ran and the model fails, the runtime returns an incomplete result instead of replaying the loop. Images/audio on a non-native model may require external preprocessing; see [PRIVACY.md](PRIVACY.md).

Model IDs and lifecycle change. Gemini 2.5 API access is restricted to existing users in the current [Google model guide](https://ai.google.dev/gemini-api/docs/models). Claude Sonnet 4.5 is currently scheduled for retirement on 30 November 2026 in [Anthropic's deprecation guide](https://platform.claude.com/docs/en/about-claude/model-deprecations). Existing defaults are preserved for compatibility; operators should validate their account and choose an appropriate supported model before rollout. DeepSeek defaults use `deepseek-flash`; retired chat/reasoner aliases are no longer suggested. [DeepSeek lifecycle notice](https://api-docs.deepseek.com/news/news260424/).

## Web research

Use `/search query:your question deep:false` for a quick lookup, or `deep:true` for deeper research. Categories are `all`, `github`, `arxiv`, `docs`, `wikipedia` and `news`. The command defaults to deep research; choose false when speed is preferable. Each `/search` response also attaches interactive buttons (restricted to the initiator or an admin): **Sources** (0 extra credits), **Dig Deeper** (on quick searches), and **Refresh** (bypasses cache while obeying Serper quota).

Quick research performs one query (requesting up to 10 ranked candidates for better filtering) and visits at most two pages. Deep research plans up to three complementary, domain-neutral queries (with one fallback for an empty result set), fuses results across queries with URL canonicalization, Reciprocal Rank Fusion and domain diversity, and fetches up to five unique pages with bounded backfill when a page fails or hits a bot wall. PDFs and arXiv links are extracted cleanly, dates and structured SERP summaries are preserved, and sources are labeled `[S1]`, `[S2]`, … as either fetched pages or search snippets only. `/search` splits long answers on paragraph/line boundaries so links are never cut mid-URL, and shows query count, fetched pages, provider, cache status, degraded-snippet notices and daily Serper quota in the footer.

For `category:arxiv`, Zauq runs in **hybrid mode** when `SEARCH_ENABLE_NATIVE_ARXIV=true`: exact arXiv IDs and focused keyword, title or author queries hit the free public **arXiv Atom API** first (no key, zero Serper credits, full abstract + authors + dates), while fuzzy/comparative queries, empty responses, errors or cooldowns transparently use Serper (`site:arxiv.org ...`). Deep arXiv research can fuse both sources when Serper quota permits.

Serper credentials are required for general web search; unavailable search or exhausted daily quota is disclosed explicitly instead of presented as live evidence. Citations are normalized and restricted to retrieved sources; retrieval does not itself prove every generated claim.

### Smart automatic internet access

In normal chat (`AUTO_SEARCH_MODE=smart`), Zauq chooses *when* live web access is actually required to conserve Serper credits:
- **Fast skip (0 LLM, 0 Serper):** greetings, general coding/math/writing tasks, fenced/inline code blocks, and questions about uploaded attachments.
- **Direct fetch (0 Serper):** messages that only ask about a pasted URL fetch that URL directly without searching.
- **Immediate live triggers:** explicit web requests (`"search online"`, `"look up"`, `"deep research"`) and unambiguous real-time phrases (`"weather in…"`, `"stock price"`, `"breaking news"`, `"latest release of…"`).
- **Fail-closed micro-classifier:** borderline factual/release questions run a small JSON decision call that defaults to **no search** on ambiguity, errors or timeouts.

Un-cached Serper calls are capped per UTC day (`SERPER_DAILY_CALL_LIMIT`, default `50`), with `SERPER_AUTO_RESERVE_PERCENT` (default `20%`) reserved strictly for explicit `/search` commands. Cache hits and free arXiv lookups do not consume quota. API clients can explicitly set `enable_web_search:false` to prevent all search and URL fetching. Search is independent of the agent master switch, so basic retrieval remains available with the agent disabled.

## Code execution

`/run` executes a provided Python, JavaScript or Bash snippet in the sandbox; the message context menu can run a selected snippet too. The channel must permit execution. The runner enforces no networking, non-root execution, read-only code mounts and resource/time/output caps. Execution results show success, stdout/stderr, timeout and truncation.

`/sandbox status` checks runner limits. `/sandbox auto_mode` chooses:

| Policy | Behavior |
| --- | --- |
| `off` | No automatic code testing; permitted manual `/run` remains available |
| `auto` | Exposes execution for relevant runnable code tasks; the model decides whether a lightweight check helps |
| `always` | Requests testing for runnable code output; casual conversation stays tool-free |

Automatic testing also requires channel permission and an enabled agent with a native-tool model. One corrected retry can follow a failed run when configured. Code needing packages, network access, secrets or a full application environment may not be runnable in this sandbox; the answer should disclose what was actually tested.

## Tools, MCP and approvals

`/agent status` shows effective runtime/MCP settings, budgets and auto mode for the current channel. `/agent tools` shows the backend's guild-visible registry with pagination. Administrators can save `/agent enable enabled:true/false` for Channel or Server scope. Operator master flags and allowlists take precedence; a saved enable does not bypass them.

`/mcp status` reports connection health; `/mcp tools` lists the configured external tools visible to the current guild. The operator chooses trusted servers, explicitly grants tools in `allowed_tools` (`tool_risks` classifies risk only), and enforces scope. Discovery alone does not authorize a tool. DMs cannot use guild-only tools.

A write/destructive call creates a pending action with its tool, arguments, risk and initiating user. Review the preview; for a large payload, **Review arguments** downloads the complete sanitized JSON. The initiating user or a Discord administrator may click **Approve** or **Deny**; actions staged without a valid initiating user require an administrator override. Only an approved, intact, unexpired action with a valid signature can be claimed for execution. Approvals expire after five minutes.

Repeated clicks cannot start the same action twice. A claim is an at-most-once attempt: a timeout or crash can leave the external outcome uncertain. Verify the target system before creating a replacement action. If the tool, risk or scope changes, execution can be refused even after approval. Denial and expiry do not execute the tool.

## Command reference

| Commands | Purpose |
| --- | --- |
| `/mode`, `/mode_reset`, `/persona` | Channel/server operating mode and custom channel persona/presets |
| `/model status`, `/model set`, `/model tunnel`, `/model reset` | Selection, dynamic Tier-3 HTTPS tunnels, and inheritance |
| `/thinking`, `/info` | Reasoning preference and current engine information |
| `/search` | Quick/deep web research, category selection, and interactive follow-up buttons |
| `/run`, `/sandbox status`, `/sandbox auto_mode` | Manual execution and testing policy |
| `/agent status`, `/agent tools`, `/agent enable` | Runtime status, registry and scoped preference |
| `/mcp status`, `/mcp tools` | External connection/tool visibility |
| `/file generate`, `/create_file` | Generate a downloadable standalone file |
| `/export`, `/summarize` | Export or summarize recent context |
| `/remember`, `/ingest_repo` | Add server/global lore (bot owner for `global`, server admin for `server` or `/ingest_repo`) |
| `/github pr`, `/github issue` | Read and summarize GitHub items |
| `/voice join`, `/voice leave`, `/tts` | Server-only voice-channel connection (same channel or `Move Members` to move/disconnect) and speech output |
| `/image`, `/meme`, `/trivia` | Media and community activities |
| `/remind`, `/rank`, `/leaderboard`, `/stats` | Reminders, participation (server-only `/leaderboard`), and usage statistics (bot owner for DM `/stats`) |
| `/moderation enable`, `/moderation sensitivity`, `/moderation log` | Server-only moderation controls |
| `/admin health`, `/admin memory`, `/admin channels`, `/admin set_role` | Live diagnostics and server-only admin config (`memory`, `channels`, `set_role`) |
| `/memory list`, `/memory delete`, `/forget`, `/privacy` | Inspect/delete individual (validated hex/UUID ID) or all episodic facts and inspect disclosure |

The owner-only `!sync` maintenance command refreshes Discord command registration. Exact availability/permissions are enforced by each command and server configuration. Approval is through buttons; there is no shipped `/approve` command. Deep research uses `/search deep:true`; there is no separate `/research` command.

## Files, privacy and troubleshooting

`/file generate` and `/create_file` use the separate direct-generation timeout and return sanitized download bytes. Documents and model output can be truncated to protect resources; parsing is not lossless for every format. `/api/chat/stream` buffers generation and then chunks the checked answer, so it does not provide incremental token delivery.

`/memory list` and `/memory delete id:<prefix>` let you inspect and delete individual episodic facts. `/forget` deletes all existing episodic facts only; it is not a permanent opt-out and does not delete Discord history, lore, logs or provider copies. New conversations may produce new facts. Consult [PRIVACY.md](PRIVACY.md) and your operator for broader controls.

For missing tools, inspect `/agent status`, `/mcp status`, guild grants and native model support. For execution failure, inspect permission, auto mode, runner status and the actual stderr/timeout. For a model failure, the operator should check its endpoint, key and account model access. `/stats` estimates use configured model rates and reported usage; unknown costs are not zero, and external service fees are separate.
