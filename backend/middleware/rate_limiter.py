import os
import time
import json
import uuid
import weakref
import logging
from collections import defaultdict
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

logger = logging.getLogger("zauq.rate_limiter")

try:
    import redis.asyncio as aioredis
except ImportError:
    aioredis = None

# Per-endpoint rate limit overrides (guild_limit, user_limit)
_ENDPOINT_LIMITS = {
    "/api/sandbox/exec": (10, 5),
    "/api/media/image": (10, 3),
    "/api/media/tts": (15, 5),
    "/api/media/meme": (15, 5),
    "/api/moderation/check": (20, 10),
}
_INTERNAL_HIGH_LIMIT_PATHS = frozenset({
    "/api/xp/award",
    "/api/reminders/mark_delivering",
    "/api/reminders/mark_delivered",
    "/api/admin/config",
})
_INTERNAL_HIGH_LIMITS = (300, 120)
_DEFAULT_LIMITS = (30, 15)
_MAX_KEYS_PER_STORE = 10_000
_MAX_BODY_INSPECT_BYTES = 65_536
_ACTIVE_RATE_LIMITERS: weakref.WeakSet = weakref.WeakSet()


def reset_rate_limiters() -> None:
    """Clear in-memory request counters for all active RateLimitMiddleware instances."""
    for rl in list(_ACTIVE_RATE_LIMITERS):
        rl.guild_requests.clear()
        rl.user_requests.clear()
        rl.ip_requests.clear()


def _normalize_scope_id(value) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (str, int)):
        text = str(value).strip()
        return text[:64] if text else None
    return None


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, guild_limit: int = 30, user_limit: int = 10, window_seconds: int = 60):
        super().__init__(app)
        self.guild_limit = guild_limit
        self.user_limit = user_limit
        self.window_seconds = window_seconds
        self.guild_requests = defaultdict(list)
        self.user_requests = defaultdict(list)
        self.ip_requests = defaultdict(list)
        self.last_cleanup = time.time()

        redis_url = os.getenv("REDIS_URL", "")
        self.redis = aioredis.from_url(redis_url) if (aioredis and redis_url) else None
        _ACTIVE_RATE_LIMITERS.add(self)

    def _cleanup_stale_keys(self, now: float):
        if now - self.last_cleanup > 60:
            for store in (self.guild_requests, self.user_requests, self.ip_requests):
                for key in list(store.keys()):
                    store[key] = [t for t in store[key] if now - t < self.window_seconds]
                    if not store[key]:
                        del store[key]
            self.last_cleanup = now

    def _evict_if_full(self, requests_dict: dict, now: float) -> None:
        if len(requests_dict) < _MAX_KEYS_PER_STORE:
            return
        for key in list(requests_dict.keys()):
            requests_dict[key] = [t for t in requests_dict[key] if now - t < self.window_seconds]
            if not requests_dict[key]:
                del requests_dict[key]
        if len(requests_dict) >= _MAX_KEYS_PER_STORE:
            oldest_key = min(
                requests_dict.keys(),
                key=lambda k: requests_dict[k][-1] if requests_dict[k] else 0.0,
            )
            requests_dict.pop(oldest_key, None)

    def _is_rate_limited(self, requests_dict: dict, key: str, limit: int, *, record: bool = True) -> bool:
        if not key:
            return False
        now = time.time()
        self._cleanup_stale_keys(now)
        timestamps = [t for t in requests_dict.get(key, []) if now - t < self.window_seconds]
        if len(timestamps) >= limit:
            if timestamps:
                requests_dict[key] = timestamps
            else:
                requests_dict.pop(key, None)
            return True
        if record:
            if key not in requests_dict:
                self._evict_if_full(requests_dict, now)
            timestamps.append(now)
            requests_dict[key] = timestamps
        elif timestamps:
            requests_dict[key] = timestamps
        return False

    async def _check_rate_limit(
        self,
        requests_dict: dict,
        bucket: str,
        scope_type: str,
        key: str,
        limit: int,
        *,
        record: bool = True,
    ) -> bool:
        if not key:
            return False
        namespaced = f"{bucket}:{key}"
        if self.redis:
            try:
                now = time.time()
                redis_key = f"rl:{bucket}:{scope_type}:{key}"
                pipe = self.redis.pipeline()
                pipe.zremrangebyscore(redis_key, 0, now - self.window_seconds)
                pipe.zcard(redis_key)
                results = await pipe.execute()
                count = int(results[1])
                if count >= limit:
                    return True
                if record:
                    member = f"{now}:{uuid.uuid4().hex[:8]}"
                    pipe2 = self.redis.pipeline()
                    pipe2.zadd(redis_key, {member: now})
                    pipe2.expire(redis_key, self.window_seconds)
                    await pipe2.execute()
                return False
            except Exception as e:
                logger.debug(f"Redis rate limiting failed, falling back: {e}")
        return self._is_rate_limited(requests_dict, namespaced, limit, record=record)

    def _bucket_and_limits(self, path: str) -> tuple[str, int, int]:
        if path in _INTERNAL_HIGH_LIMIT_PATHS:
            return path, _INTERNAL_HIGH_LIMITS[0], _INTERNAL_HIGH_LIMITS[1]
        if path.startswith("/api/chat"):
            return "/api/chat", self.guild_limit, self.user_limit
        if path in _ENDPOINT_LIMITS:
            g_lim, u_lim = _ENDPOINT_LIMITS[path]
            return path, g_lim, u_lim
        return "default", _DEFAULT_LIMITS[0], _DEFAULT_LIMITS[1]

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

        # Rate-limit mutating endpoints and GET requests on admin paths
        if request.method not in ("POST", "PUT", "PATCH", "DELETE", "GET"):
            return await call_next(request)
        if request.method == "GET" and not path.startswith("/api/admin"):
            return await call_next(request)

        bucket, guild_limit, user_limit = self._bucket_and_limits(path)
        client_ip = request.client.host if request.client else "unknown"

        # 1. Prefer trusted headers, then query parameters
        guild_id = _normalize_scope_id(
            request.headers.get("X-Zauq-Guild-Id") or request.query_params.get("guild_id")
        )
        user_id = _normalize_scope_id(
            request.headers.get("X-Zauq-User-Id") or request.query_params.get("user_id")
        )

        # 2. Fall back to small JSON bodies for POST/PUT/PATCH when IDs not supplied via headers/query
        if (not guild_id or not user_id) and request.method in ("POST", "PUT", "PATCH"):
            raw_cl = request.headers.get("content-length")
            should_read_body = True
            if raw_cl is not None:
                try:
                    if int(raw_cl) > _MAX_BODY_INSPECT_BYTES:
                        should_read_body = False
                except ValueError:
                    should_read_body = False

            if should_read_body:
                content_type = (request.headers.get("content-type") or "").lower()
                if not content_type or "json" in content_type:
                    orig_receive = request._receive
                    body_bytes = await request.body()
                    body_sent = False

                    async def receive():
                        nonlocal body_sent
                        if not body_sent:
                            body_sent = True
                            return {"type": "http.request", "body": body_bytes, "more_body": False}
                        return await orig_receive()

                    request = Request(request.scope, receive=receive)
                    if body_bytes and len(body_bytes) <= _MAX_BODY_INSPECT_BYTES:
                        try:
                            body = json.loads(body_bytes.decode("utf-8"))
                            if isinstance(body, dict):
                                if not guild_id:
                                    guild_id = _normalize_scope_id(body.get("guild_id"))
                                if not user_id:
                                    user_id = _normalize_scope_id(body.get("user_id"))
                        except Exception:
                            # Invalid JSON falls through to IP fallback check below
                            pass

        # Pre-check guild + user + IP limits before recording so rejected calls don't burn sibling quota
        if guild_id and await self._check_rate_limit(
            self.guild_requests, bucket, "guild", guild_id, guild_limit, record=False
        ):
            return JSONResponse(
                status_code=429,
                content={"detail": f"Guild rate limit exceeded (max {guild_limit} requests/min). Please try again shortly."},
            )

        if user_id:
            if await self._check_rate_limit(
                self.user_requests, bucket, "user", user_id, user_limit, record=False
            ):
                return JSONResponse(
                    status_code=429,
                    content={"detail": f"User rate limit exceeded (max {user_limit} requests/min). Please slow down."},
                )
        else:
            if await self._check_rate_limit(
                self.ip_requests, bucket, "ip", client_ip, user_limit, record=False
            ):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Please slow down."},
                )

        # Record counts once all checks passed
        if guild_id:
            await self._check_rate_limit(
                self.guild_requests, bucket, "guild", guild_id, guild_limit, record=True
            )
        if user_id:
            await self._check_rate_limit(
                self.user_requests, bucket, "user", user_id, user_limit, record=True
            )
        else:
            await self._check_rate_limit(
                self.ip_requests, bucket, "ip", client_ip, user_limit, record=True
            )

        return await call_next(request)
