from __future__ import annotations
import re
import logging
from typing import Any, List, Optional

from backend.config import settings
from backend.tools.base import ToolSpec
from backend.tools.registry import ToolRegistry, tool_registry
from backend.models.capabilities import supports_native_tools
from backend.integrations.web_search import web_search_engine
from backend.search.gate import (
    _BORDERLINE_FACTUAL_RE,
    _CODE_OR_GENERAL_TASK_RE,
    _EXPLICIT_WEB_RE,
    _GREETING_OR_ACK_RE,
    _UNAMBIGUOUS_LIVE_RE,
    strip_code_segments,
)

logger = logging.getLogger("zauq.agent.capability_router")

_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_CODE_ALWAYS_VERB_RE = re.compile(
    r"\b(implement|solve|calculate|compute|verify|write\s+(?:a|an|some)\s+(?:program|function|class|test|script|code))\b",
    re.IGNORECASE,
)
_NATIVE_TOOL_PRIORITY = {"web.search": 0, "web.fetch": 1, "code.execute": 2}

_CODE_EXEC_KEYWORDS = {
    "run python",
    "execute code",
    "run code",
    "run script",
    "test this code",
    "evaluate code",
    "execute python",
    "run this",
}

_GITHUB_KEYWORDS = {
    "github issue",
    "pull request",
    "create issue",
    "close issue",
    "github pr",
    "github repo",
    "commit history",
    "git commit",
}


class CapabilityRouter:
    """Routes requests to the minimal relevant tool subset deterministically."""

    def __init__(self, registry: Optional[ToolRegistry] = None) -> None:
        self.registry = registry if registry is not None else tool_registry

    def has_urls(self, text: str) -> bool:
        """Check if text outside code segments contains one or more HTTP/HTTPS URLs."""
        cleaned = strip_code_segments(text or "")
        return bool(_URL_PATTERN.search(cleaned))

    def has_search_intent(self, text: str) -> bool:
        """Check if text expresses search intent or may require current web knowledge."""
        if not text:
            return False
        mode = (getattr(settings, "AUTO_SEARCH_MODE", "smart") or "smart").strip().lower()
        if mode == "off":
            return False
        cleaned = strip_code_segments(text)
        if not cleaned or _GREETING_OR_ACK_RE.match(cleaned):
            return False
        if _EXPLICIT_WEB_RE.search(cleaned) or _UNAMBIGUOUS_LIVE_RE.search(cleaned):
            return True
        if mode == "strict":
            return False
        if web_search_engine.should_search_web(cleaned):
            return True
        if _CODE_OR_GENERAL_TASK_RE.search(cleaned):
            return False
        return bool(_BORDERLINE_FACTUAL_RE.search(cleaned))

    def has_code_intent(self, text: str) -> bool:
        """Check if user explicitly asks to run/execute code."""
        lower = text.lower()
        return any(kw in lower for kw in _CODE_EXEC_KEYWORDS)

    def has_github_intent(self, text: str) -> bool:
        """Check if user asks for GitHub MCP interactions."""
        lower = text.lower()
        return any(kw in lower for kw in _GITHUB_KEYWORDS)

    def select_tools(
        self,
        messages: List[dict[str, Any]],
        provider: str,
        model_name: str,
        *,
        enable_web_search: Optional[bool] = None,
        deep_search: bool = False,
        search_query: Optional[str] = None,
        allow_code_exec: bool = False,
        auto_code_test_mode: str = "off",
        guild_id: Optional[str] = None,
    ) -> List[ToolSpec]:
        """Select the minimal, relevant tool subset for this request.

        Args:
            messages: Conversation history.
            provider: Target LLM provider (gemini, anthropic, qwen, deepseek, etc.).
            model_name: Specific model name.
            enable_web_search: Explicit search flag from client.
            deep_search: Deep search mode flag.
            search_query: Explicit search query string.
            allow_code_exec: Whether code execution is permitted by channel policy.
            auto_code_test_mode: 'off', 'auto', or 'always'.
            guild_id: Requesting Discord guild ID (for scoping MCP tools).

        Returns:
            List of ToolSpec instances for tools the model is permitted to call.
        """
        # 1. Verify that provider supports tool calling
        if not supports_native_tools(provider, model_name):
            logger.debug(f"Provider '{provider}' (model='{model_name}') lacks native tool support. Returning no tools.")
            return []

        # Ensure native tools are registered (register_web_tools is idempotent)
        try:
            from backend.tools.native.web_tools import register_web_tools
            register_web_tools()
            import backend.tools.native.code_tools  # noqa: F401
        except Exception as e:
            logger.warning(f"Failed to ensure native tools registration: {e}")

        # Extract latest user message safely across str / list / None content shapes
        user_text = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                raw_content = m.get("content", "")
                if isinstance(raw_content, str):
                    user_text = raw_content
                elif isinstance(raw_content, list):
                    user_text = " ".join(
                        p.get("text", "") if isinstance(p, dict) else str(p)
                        for p in raw_content
                    )
                elif raw_content is not None:
                    user_text = str(raw_content)
                break

        cleaned_non_code = strip_code_segments(user_text)
        selected_names: set[str] = set()

        # 2. Check explicit search flags
        if enable_web_search is not False and (enable_web_search or deep_search or search_query):
            selected_names.add("web.search")
            selected_names.add("web.fetch")

        # 3. Check for URLs in messages (outside code blocks)
        if enable_web_search is not False and self.has_urls(user_text):
            selected_names.add("web.fetch")

        # 4. Check for implicit web search intent (respects AUTO_SEARCH_MODE)
        if enable_web_search is not False and self.has_search_intent(user_text):
            selected_names.add("web.search")
            selected_names.add("web.fetch")

        # 5. Check for code execution (Phase 5 policy: allow_code_exec=True AND auto_code_test_mode != 'off')
        if allow_code_exec and auto_code_test_mode != "off":
            runnable = (
                self.has_code_intent(user_text)
                or bool(re.search(r'\b(code|python|javascript|bash|script|function|algorithm)\b|```', user_text, re.I))
                or (auto_code_test_mode == "always" and bool(_CODE_ALWAYS_VERB_RE.search(cleaned_non_code)))
            )
            if runnable and 'pseudocode' not in user_text.lower():
                if "code.execute" in self.registry:
                    selected_names.add("code.execute")

        # 6. Check for GitHub intent (MCP or native)
        if self.has_github_intent(cleaned_non_code):
            for t in self.registry.list_tools(enabled_only=True):
                if t.name.startswith("github.") or t.name.startswith("mcp.github."):
                    selected_names.add(t.name)

        # 7. Collect ToolSpec objects from registry, enforcing guild scoping
        lower_non_code = cleaned_non_code.lower()
        for tool in self.registry.list_tools(enabled_only=True):
            if tool.source != 'mcp':
                continue
            hints = tool.selection_keywords or ([tool.server_id] if tool.server_id else [])
            if any(hint and re.search(r'\b' + re.escape(hint.lower()) + r'\b', lower_non_code) for hint in hints):
                selected_names.add(tool.name)

        # Prioritize native tools ahead of MCP tools before applying the 8-tool cap
        ordered_names = sorted(
            selected_names,
            key=lambda n: (_NATIVE_TOOL_PRIORITY.get(n, 10), n),
        )
        result: List[ToolSpec] = []
        for name in ordered_names:
            spec = self.registry.get(name)
            if spec and spec.enabled:
                if spec.allowed_guild_ids is not None:
                    if not guild_id or guild_id not in spec.allowed_guild_ids:
                        continue
                result.append(spec)

        logger.debug(
            f"CapabilityRouter selected {len(result)} tools for provider '{provider}': "
            f"{[t.name for t in result]}"
        )
        return result[:8]


# Global singleton
capability_router = CapabilityRouter()
