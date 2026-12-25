"""Secret Sanitizer for Zauq v4.

Guarantees that sensitive environment variables, API keys, tokens, and credentials
are scrubbed and never leaked to LLM context, tool traces, or Discord responses.
"""

from __future__ import annotations
import os
import re
from typing import Any, Set

from backend.config import settings

# Generic regex patterns for common API keys and tokens
_SECRET_PATTERNS = [
    # Google AI Studio / Gemini API keys (starts with AIzaSy)
    re.compile(r"AIzaSy[A-Za-z0-9_-]{24,}"),
    # OpenAI, Anthropic, DeepSeek, and generic sk- keys
    re.compile(r"sk-(?:ant-)?[A-Za-z0-9_-]{20,}"),
    # GitHub personal access and fine-grained tokens
    re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
    # Supabase / JWT tokens
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
]

_BEARER_PATTERN = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9\-._~+/]+=*")
_URL_QUERY_SECRET_PATTERN = re.compile(
    r"(?i)([?&](?:key|api_key|apikey|token|access_token)=)[^&\s\"'<>]+"
)

# Delimiter-aware sensitive dictionary keys (avoids false positives on 'author', 'authors', 'max_tokens', 'tokens')
_SENSITIVE_KEY_PATTERN = re.compile(
    r"(?i)(?:^|[_-])("
    r"api[_-]?key|secret|password|passwd|authorization|private[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|bearer[_-]?token|"
    r"id[_-]?token|session[_-]?token|bot[_-]?token|token|auth"
    r")(?:$|[_-])"
)

_ENV_SECRET_PATTERN = re.compile(
    r"(?i)(api[_-]?key|secret|token|password|auth|authorization|private[_-]?key)"
)

_REPLACEMENT = "[REDACTED_SECRET]"
_MAX_SANITIZE_DEPTH = 32


def _get_configured_secrets() -> Set[str]:
    """Collect all non-empty active secret values from settings and environment."""
    secrets = set()

    # Settings fields known to hold secrets
    known_fields = (
        "SERPER_API_KEY",
        "GEMINI_API_KEY",
        "SUPABASE_KEY",
        "DO_MODEL_ACCESS_KEY",
        "INTERNAL_API_KEY",
        "ADMIN_API_KEY",
        "DISCORD_BOT_TOKEN",
        "ANTHROPIC_API_KEY",
        "QWEN_API_KEY",
        "DEEPSEEK_API_KEY",
        "KAGGLE_API_KEY",
        "JINA_API_KEY",
    )

    for field in known_fields:
        val = getattr(settings, field, None)
        if val and isinstance(val, str) and len(val.strip()) >= 6:
            secrets.add(val.strip())

    # Environment variables with sensitive names
    for env_name, env_val in os.environ.items():
        if _ENV_SECRET_PATTERN.search(env_name):
            if env_val and len(env_val.strip()) >= 6:
                secrets.add(env_val.strip())

    return secrets


def sanitize_secrets(text: str) -> str:
    """Scrub known secrets and standard token formats from string content.

    Returns the sanitized string with sensitive data replaced by [REDACTED_SECRET].
    """
    if not text or not isinstance(text, str):
        return text

    sanitized = text

    # 1. Exact string matches of configured secrets
    active_secrets = sorted(_get_configured_secrets(), key=len, reverse=True)
    for sec in active_secrets:
        if sec in sanitized:
            sanitized = sanitized.replace(sec, _REPLACEMENT)

    # 2. Pattern-based redaction for token formats
    sanitized = _BEARER_PATTERN.sub(rf"\g<1>{_REPLACEMENT}", sanitized)
    sanitized = _URL_QUERY_SECRET_PATTERN.sub(rf"\g<1>{_REPLACEMENT}", sanitized)

    for pat in _SECRET_PATTERNS:
        sanitized = pat.sub(_REPLACEMENT, sanitized)

    return sanitized


def sanitize_object(data: Any, _depth: int = 0) -> Any:
    """Recursively scrub secrets from nested dicts, lists, and primitives."""
    if _depth > _MAX_SANITIZE_DEPTH:
        return "[TRUNCATED_DEPTH]"
    if isinstance(data, str):
        return sanitize_secrets(data)
    elif isinstance(data, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in data.items():
            key_str = str(k)
            safe_key = sanitize_secrets(k) if isinstance(k, str) else k
            if _SENSITIVE_KEY_PATTERN.search(key_str):
                cleaned[safe_key] = _REPLACEMENT
            else:
                cleaned[safe_key] = sanitize_object(v, _depth + 1)
        return cleaned
    elif isinstance(data, list):
        return [sanitize_object(item, _depth + 1) for item in data]
    elif isinstance(data, tuple):
        return tuple(sanitize_object(item, _depth + 1) for item in data)
    elif isinstance(data, set):
        return {sanitize_object(item, _depth + 1) for item in data}
    return data
