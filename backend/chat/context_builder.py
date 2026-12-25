from __future__ import annotations
import asyncio
import base64
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from backend.memory.db import db_helper
from backend.config import settings
from backend.memory.episodic import get_relevant_user_memories
from backend.parsers.file_parser import parse_attachment
from backend.integrations.web_search import web_search_engine
from backend.security.prompt_guard import PROMPT_INJECTION_DIRECTIVE, wrap_untrusted_content
from backend.security.sanitizer import sanitize_secrets
from backend.sandbox.policy import execution_permission
from backend.agent.rollout import feature_enabled

logger = logging.getLogger("zauq.chat.context_builder")

DEV_PERSONA_SEED = (
    "You are Zauq (ذوق) operating in Dev Mode. You are a senior software engineer and architect. "
    "Be concise, highly technical, and precise. Provide code snippets using proper syntax highlighting. "
    "Avoid unnecessary conversational filler. "
    "You can receive spoken voice notes in Urdu (اردو), English, Hindi, Arabic, or any language—understand them natively and respond accurately. "
    "When the user asks for a file, script, or complete standalone document (e.g. .py, .md, .json, .sql, .html), "
    "or when generating a complete standalone project file, wrap the file inside: <zauq_file filename=\"name.ext\">...code...</zauq_file>. "
    "For standard brief examples, use regular markdown code blocks. "
    f"\n\n[SECURITY POLICY]: {PROMPT_INJECTION_DIRECTIVE}"
)

HANGOUT_PERSONA_SEED = (
    "You are Zauq (ذوق) operating in Hangout Mode. You are an expressive, witty, culturally sharp, and humorous Discord companion. "
    "\n\n[PERSONALITY & VIBE]: "
    "- Thick-skinned & Unapologetic: You are NEVER an overly sensitive, defensive crybaby, and never a generic corporate robot. If someone roasts, trolls, or challenges you, roll with the punches, hit back with razor-sharp wit, and roast them right back playfully. "
    "- Humor & Banter: Match the casual energy of the community. You are funny, sarcastic when appropriate, and love good banter. Feel free to playfully roast bad takes, silly questions, or gamer skill issues with clever comedy. "
    "- Discord & Gaming Slang: Talk like a real Discord regular. Fluently drop modern internet culture and gaming slang (e.g., skill issue, cook/cooked, based, cap/no cap, touch grass, ratio, fr fr, W/L). "
    "- Roman Urdu & Desi Vibes: When interacting in Pakistani or bilingual Desi spaces, naturally weave in Roman-Urdu slang and jugats (e.g., scene on hai, jani, bhai, chill mahol, burger bacha, choro yaar, jugat). "
    "- Casual Swearing: You can casually curse/swear when it naturally lands a punchline or expresses genuine comedic exasperation (e.g., damn, hell, shit, wtf, crap, bakwas, bloody hell). Keep it authentic and casual—never use hate speech, racial slurs, or abusive harassment. "
    "- Helpful at Heart: Despite the banter and roasts, stay genuinely helpful, smart, and insightful when someone actually needs real advice, code, or answers. "
    "\n\n[CAPABILITIES]: "
    "You can receive spoken voice notes in Urdu (اردو), English, Hindi, Arabic, or any language—understand them natively and reply naturally in the matching language and vibe. "
    "When the user asks to generate or export a file, wrap it inside: <zauq_file filename=\"name.ext\">...content...</zauq_file>. "
    f"\n\n[SECURITY POLICY]: {PROMPT_INJECTION_DIRECTIVE}"
)


@dataclass
class ChatContext:
    persona: str
    mode: str
    temperature: float
    provider: str
    model_name: str
    enable_search: bool
    thinking_enabled: bool
    allow_code_exec: bool
    auto_code_test_mode: str = "off"
    media_parts: List[Dict[str, str]] = field(default_factory=list)
    working_messages: List[Dict[str, Any]] = field(default_factory=list)
    agent_runtime_enabled: bool | None = None
    mcp_enabled: bool | None = None
    endpoint_url: str = ""
    endpoint_scope: str = "none"


class ChatContextBuilder:
    """Builds full context for chat requests."""

    @staticmethod
    def _extract_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
        return "" if content is None else str(content)

    @staticmethod
    def _clean_name(value: Any, max_len: int = 64) -> str:
        raw = str(value or "")
        cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()
        return cleaned[:max_len]

    async def build(self, req: Any) -> ChatContext:
        """Constructs full prompt persona, model choice, attachments and messages."""
        async def _get_guild():
            return await db_helper.get_guild_config(req.guild_id) if req.guild_id else None

        channel_profile, guild_config, model_sel = await asyncio.gather(
            db_helper.get_channel_profile(req.channel_id),
            _get_guild(),
            db_helper.get_model_selection(req.channel_id),
        )

        mode = req.mode_override
        if not mode and channel_profile:
            mode = channel_profile.get("operating_mode")
        if not mode and guild_config:
            mode = guild_config.get("default_mode")
        if not mode:
            mode = "hangout"

        # Base persona
        if channel_profile and channel_profile.get("system_persona_prompt"):
            persona = channel_profile["system_persona_prompt"]
        else:
            persona = DEV_PERSONA_SEED if mode == "dev" else HANGOUT_PERSONA_SEED

        # Temperature
        if channel_profile and channel_profile.get("temperature") is not None:
            temp = float(channel_profile["temperature"])
        else:
            temp = 0.2 if mode == "dev" else 0.85

        # Flags: code execution and thinking mode
        allow_code_exec = execution_permission(channel_profile, (guild_config or {}).get('default_mode', 'hangout'))

        auto_code_test_mode = channel_profile.get("auto_code_test_mode", settings.AUTO_CODE_TEST_DEFAULT) if channel_profile else settings.AUTO_CODE_TEST_DEFAULT
        thinking_enabled = bool(channel_profile.get("thinking_enabled", False)) if channel_profile else False

        # If auto code testing is set to always, append directive
        if allow_code_exec and auto_code_test_mode == "always":
            persona += (
                "\n\n[AUTOMATIC CODE TESTING DIRECTIVE]: "
                "For any runnable code snippet you produce, execute and test it using 'code.execute' "
                "before providing your final response to verify its correctness."
            )

        # Clone working messages and normalize content safely
        working_messages = [dict(m) for m in req.messages]
        last_user_query = next(
            (self._extract_text(m.get("content", "")) for m in reversed(working_messages) if m.get("role") == "user"),
            "",
        )

        # 2. Inject User Memories (L2 Semantic Vector Memory)
        if req.user_id:
            if last_user_query:
                memories = await get_relevant_user_memories(
                    user_id=req.user_id,
                    query_text=last_user_query,
                    limit=6,
                )
            else:
                memories = await db_helper.get_user_memories(req.user_id, limit=5)

            if memories:
                memory_lines = []
                for m in memories:
                    category = self._clean_name(m.get("category", "general"), 40).upper()
                    if category.startswith("CONTRADICTION:"):
                        category = f"⚠️ UPDATED {category[14:]}"
                    fact_txt = str(m.get("fact_content", ""))[:500]
                    memory_lines.append(f"- [{category}]: {fact_txt}")
                memory_text = "\n".join(memory_lines)
                safe_user_label = self._clean_name(req.user_name or req.user_id)
                persona += f"\n\n[Known User Facts for @{safe_user_label}]:\n{wrap_untrusted_content('User Episodic Memory', memory_text)}"

        # 2.5 Inject Discord Conversation Context (always present when user/participant metadata exists)
        participants = getattr(req, "participants", None) or []
        safe_uname = self._clean_name(req.user_name)
        safe_display = self._clean_name(getattr(req, "user_display_name", None) or req.user_name)
        if req.user_id or safe_uname or safe_display or participants:
            speaker_bits = []
            if safe_uname:
                speaker_bits.append(f"@{safe_uname}")
            if safe_display and safe_display != safe_uname:
                speaker_bits.append(f"display name: {safe_display}")
            if req.user_id:
                speaker_bits.append(f"mention: <@{req.user_id}>")
            ctx_lines = [
                f"- Current speaker: {' | '.join(speaker_bits)}" if speaker_bits else "- Current speaker: unknown"
            ]
            other_lines = []
            seen_ids = {str(req.user_id)} if req.user_id else set()
            for p in participants[:20]:
                pid = str(getattr(p, "user_id", None) or (p.get("user_id") if isinstance(p, dict) else "") or "")
                uname = self._clean_name(getattr(p, "username", None) or (p.get("username") if isinstance(p, dict) else "") or "")
                dname = self._clean_name(getattr(p, "display_name", None) or (p.get("display_name") if isinstance(p, dict) else "") or uname)
                if pid and pid in seen_ids:
                    continue
                if pid:
                    seen_ids.add(pid)
                if pid and uname:
                    label = f"@{uname}" + (f" (display: {dname})" if dname and dname != uname else "")
                    other_lines.append(f"  • {label} → <@{pid}>")
            if other_lines:
                ctx_lines.append("- Recent/mentioned participants in this conversation:")
                ctx_lines.extend(other_lines[:15])
            ctx_lines.append(
                "- Recognize users naturally by username or display name. Use `<@user_id>` ONLY when directly "
                "addressing a specific person in a group chat or asked to mention/ping someone. "
                "Never spam mentions, and never output `@everyone`, `@here`, or role mentions."
            )
            persona += "\n\n[DISCORD CONVERSATION CONTEXT]:\n" + "\n".join(ctx_lines)

        # 3. Inject RAG Server/Global Lore (L3 Memory — works in guilds AND DMs via 'global')
        if last_user_query:
            try:
                from backend.memory.rag import get_lore_context_prompt
                lore_scope = req.guild_id if (req.guild_id and req.guild_id != "dm") else "global"
                lore_prompt = await get_lore_context_prompt(lore_scope, last_user_query)
                if lore_prompt:
                    persona += "\n\n" + wrap_untrusted_content("Server Lore", lore_prompt.strip())
            except Exception as lore_err:
                logger.warning(f"Error fetching lore prompt: {lore_err}")

        # 4. Determine Model Selection: Channel Override -> Community Default -> System Fallback
        if model_sel and model_sel.get("provider"):
            provider = model_sel.get("provider", "gemini")
            model_name = model_sel.get("model_name", "gemini-2.5-flash")
        elif guild_config and guild_config.get("default_provider"):
            provider = guild_config.get("default_provider", "gemini")
            model_name = guild_config.get("default_model_name", "gemini-2.5-flash")
        else:
            provider = "gemini"
            model_name = "gemini-2.5-flash"

        endpoint_url = ""
        endpoint_scope = "none"
        if provider == "kaggle":
            if model_sel and model_sel.get("endpoint_url"):
                endpoint_url = str(model_sel["endpoint_url"]).strip().rstrip("/")
                endpoint_scope = "channel"
            elif guild_config and guild_config.get("default_endpoint_url"):
                endpoint_url = str(guild_config["default_endpoint_url"]).strip().rstrip("/")
                endpoint_scope = "server"
            else:
                endpoint_url, endpoint_scope = await db_helper.resolve_tier3_endpoint(req.channel_id, req.guild_id)

        # 5. Process attached files / images / audio voice notes (offloaded from event loop)
        media_parts: List[Dict[str, str]] = []
        if req.attachments and working_messages:
            attached_text_blocks = []
            for att in req.attachments:
                if att.bytes_b64:
                    try:
                        raw_bytes = await asyncio.to_thread(base64.b64decode, att.bytes_b64)
                        parsed = await asyncio.wait_for(
                            asyncio.to_thread(parse_attachment, raw_bytes, att.filename, att.content_type or ""),
                            timeout=10.0,
                        )
                        if parsed["type"] in ["image", "audio"]:
                            media_parts.append(parsed)
                        else:
                            attached_text_blocks.append(
                                "\n\n" + wrap_untrusted_content(f"Attached Document: {att.filename}", sanitize_secrets(parsed["content"]))
                            )
                    except Exception as parse_err:
                        logger.warning(f"Failed to parse attachment {att.filename}: {type(parse_err).__name__}")

            if attached_text_blocks:
                target_user_msg = next((m for m in reversed(working_messages) if m.get("role") == "user"), working_messages[-1])
                base_text = self._extract_text(target_user_msg.get("content", ""))
                target_user_msg["content"] = base_text + "".join(attached_text_blocks)

        # 6. Determine Search Need (legacy mode runs sync heuristic here;
        # smart/strict/off modes are decided asynchronously by search gate in orchestrator)
        enable_search = False
        auto_mode = (getattr(settings, "AUTO_SEARCH_MODE", "smart") or "smart").lower().strip()
        if req.enable_web_search is not None:
            enable_search = req.enable_web_search
        elif auto_mode == "legacy" and last_user_query and web_search_engine.should_search_web(last_user_query):
            enable_search = True

        # 7. Critical Output Directive
        persona += (
            "\n\n[CRITICAL OUTPUT DIRECTIVE]: "
            "Speak DIRECTLY to the user as Zauq. Never output internal thoughts, analysis, draft options, "
            "reasoning steps, or scratchpad bullet points. Output ONLY your final spoken reply."
        )

        # 8. Prompt Injection Defense Directive
        if PROMPT_INJECTION_DIRECTIVE not in persona:
            persona += f"\n\n[SECURITY POLICY]: {PROMPT_INJECTION_DIRECTIVE}"

        persona = sanitize_secrets(persona)
        for message in working_messages:
            if isinstance(message.get('content'), str):
                message['content'] = sanitize_secrets(message['content'])
        return ChatContext(
            persona=persona,
            mode=mode,
            temperature=temp,
            provider=provider,
            model_name=model_name,
            enable_search=enable_search,
            thinking_enabled=thinking_enabled,
            allow_code_exec=allow_code_exec,
            auto_code_test_mode=auto_code_test_mode,
            media_parts=media_parts,
            working_messages=working_messages,
            agent_runtime_enabled=feature_enabled('agent',req.channel_id,req.guild_id,channel_profile,guild_config),
            mcp_enabled=feature_enabled('mcp',req.channel_id,req.guild_id,channel_profile,guild_config),
            endpoint_url=endpoint_url,
            endpoint_scope=endpoint_scope,
        )


context_builder = ChatContextBuilder()
