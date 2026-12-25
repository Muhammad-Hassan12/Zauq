import re
import httpx
from backend.config import settings

BACKEND_URL = f"http://{settings.BACKEND_HOST}:{settings.BACKEND_PORT}"

_MASS_MENTION_RE = re.compile(r"@(everyone|here)\b", re.IGNORECASE)


def api_headers(
    *,
    admin: bool = False,
    user_id: str | None = None,
    guild_id: str | None = None,
) -> dict:
    """Returns internal API auth headers (plus admin & identity headers when supplied)."""
    headers: dict[str, str] = {}
    if settings.INTERNAL_API_KEY:
        headers["X-Zauq-Token"] = settings.INTERNAL_API_KEY
    if admin:
        admin_key = settings.ADMIN_API_KEY or settings.INTERNAL_API_KEY
        if admin_key:
            headers["X-Zauq-Admin-Token"] = admin_key
    if user_id:
        headers["X-Zauq-User-Id"] = str(user_id)[:64]
    if guild_id:
        headers["X-Zauq-Guild-Id"] = str(guild_id)[:64]
    return headers


def api_client(
    timeout: float = 10.0,
    *,
    admin: bool = False,
    user_id: str | None = None,
    guild_id: str | None = None,
) -> httpx.AsyncClient:
    """Returns a pre-configured AsyncClient with auth headers set."""
    return httpx.AsyncClient(
        timeout=timeout,
        headers=api_headers(admin=admin, user_id=user_id, guild_id=guild_id),
    )


def format_backend_error(res: httpx.Response, max_len: int = 350) -> str:
    """Safely extract, de-mention, and bound an error detail from a backend response."""
    detail = ""
    try:
        body = res.json()
        if isinstance(body, dict) and body.get("detail") is not None:
            detail = str(body["detail"])
    except Exception:
        pass
    if not detail:
        detail = getattr(res, "text", "") or f"HTTP {getattr(res, 'status_code', '?')}"
    detail = _MASS_MENTION_RE.sub(lambda m: f"@\u200b{m.group(1)}", detail)
    detail = detail.replace("<@&", "<@\u200b&").strip()
    if len(detail) > max_len:
        detail = detail[: max_len - 3] + "..."
    return detail
