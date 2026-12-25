"""Discord mention validation and safe allowlisting for Zauq responses.

Protects against hallucinated user IDs, prompt-injected @everyone/@here/role pings,
and excessive user mention spam while keeping code blocks completely untouched.
"""

from __future__ import annotations
import re
from typing import Any, Sequence

from backend.config import settings

_CODE_SPLIT_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")
_ROLE_MENTION_RE = re.compile(r"<@&\d+>")
_MASS_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])@(everyone|here)\b", re.IGNORECASE)
_COMBINED_USER_RE = re.compile(
    r"<@!?(\d+)>|(?<![A-Za-z0-9._%+\-])@([A-Za-z0-9_.\-]{2,32})"
)


def _participant_fields(item: Any) -> tuple[str, str]:
    """Extract (user_id, username) from a ParticipantItem or dict."""
    if isinstance(item, dict):
        uid = str(item.get("user_id") or "").strip()
        uname = str(item.get("username") or item.get("display_name") or "").strip()
    else:
        uid = str(getattr(item, "user_id", "") or "").strip()
        uname = str(getattr(item, "username", "") or getattr(item, "display_name", "") or "").strip()
    return uid, uname


def sanitize_discord_mentions(
    text: str,
    participants: Sequence[Any] | None = None,
    *,
    max_mentions: int | None = None,
) -> tuple[str, list[str]]:
    """Sanitize mentions outside code blocks in strict left-to-right order.

    Returns (safe_text, allowed_user_ids).
    """
    if not text:
        return "", []

    cap = max(
        0,
        int(
            max_mentions
            if max_mentions is not None
            else getattr(settings, "DISCORD_MAX_MENTIONS_PER_REPLY", 3)
        ),
    )

    allowed_ids: dict[str, str] = {}
    username_counts: dict[str, int] = {}
    username_to_id: dict[str, str] = {}

    for p in participants or []:
        uid, uname = _participant_fields(p)
        if not uid.isdigit():
            continue
        allowed_ids[uid] = uname or uid
        if uname:
            low = uname.lower()
            username_counts[low] = username_counts.get(low, 0) + 1
            username_to_id[low] = uid

    # Exclude ambiguous usernames shared by multiple participants
    unique_username_to_id = {
        k: v for k, v in username_to_id.items() if username_counts.get(k) == 1
    }

    approved_ordered: list[str] = []
    approved_set: set[str] = set()

    def _approve_or_fallback(uid: str, fallback_label: str) -> str:
        if uid in approved_set:
            return f"<@{uid}>"
        if len(approved_ordered) < cap:
            approved_set.add(uid)
            approved_ordered.append(uid)
            return f"<@{uid}>"
        return f"@{fallback_label}"

    def _replace_user_token(match: re.Match[str]) -> str:
        raw_uid = match.group(1)
        if raw_uid is not None:
            if raw_uid in allowed_ids:
                return _approve_or_fallback(raw_uid, allowed_ids[raw_uid])
            return "@user"
        raw_name = match.group(2)
        if raw_name.lower() in ("everyone", "here"):
            return match.group(0)
        trimmed_name = raw_name.rstrip(".-")
        trailing = raw_name[len(trimmed_name):]
        uid = unique_username_to_id.get(trimmed_name.lower())
        if uid:
            return _approve_or_fallback(uid, trimmed_name) + trailing
        return match.group(0)

    parts = _CODE_SPLIT_RE.split(text)
    out_parts: list[str] = []
    for part in parts:
        if not part:
            continue
        if part.startswith("```") or (part.startswith("`") and part.endswith("`")):
            out_parts.append(part)
            continue
        cleaned = _MASS_MENTION_RE.sub(lambda m: f"@\u200b{m.group(1)}", part)
        cleaned = _COMBINED_USER_RE.sub(_replace_user_token, cleaned)
        cleaned = _ROLE_MENTION_RE.sub("@role", cleaned)
        out_parts.append(cleaned)

    return "".join(out_parts), approved_ordered
