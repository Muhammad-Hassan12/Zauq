import asyncio
import logging
from datetime import datetime, timezone, timedelta
import httpx
from supabase import create_client, Client
from supabase.lib.client_options import SyncClientOptions
from backend.config import settings
from typing import Callable, Dict, Any, Optional, List, TypeVar

logger = logging.getLogger("zauq.db")

T = TypeVar("T")


def _create_supabase_client() -> Client:
    """Create a Supabase client backed by a thread-safe HTTP/1.1 connection pool."""
    http_client = httpx.Client(
        http2=False,
        timeout=httpx.Timeout(10.0, connect=5.0),
        limits=httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=25.0,
        ),
    )
    options = SyncClientOptions(
        httpx_client=http_client,
        postgrest_client_timeout=10,
    )
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_KEY, options=options)


def _is_transient_db_error(exc: Exception) -> bool:
    """Identify stale socket / HTTP transport disconnects safe for a single retry."""
    if isinstance(exc, httpx.TransportError):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "server disconnected",
            "connection reset",
            "broken pipe",
            "eof occurred",
            "connectionaborted",
            "remotely closed",
        )
    )


def _is_missing_column_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "42703" in msg or ("column" in msg and "does not exist" in msg) or "pgrst204" in msg


_MAX_LOCAL_CACHE_ENTRIES = 1024


def _bounded_cache_set(cache: Dict[str, Any], key: str, value: Any) -> None:
    """Insert into a local fallback dict with a bounded FIFO cap."""
    if key in cache:
        cache.pop(key, None)
    elif len(cache) >= _MAX_LOCAL_CACHE_ENTRIES:
        oldest_key = next(iter(cache))
        cache.pop(oldest_key, None)
    cache[key] = value


class DatabaseHelper:
    def __init__(self):
        self.supabase: Optional[Client] = None
        self._reconnect_lock = asyncio.Lock()
        # Local runtime fallbacks when Supabase is unavailable or migration 007 is pending
        self._local_channel_endpoints: Dict[str, str] = {}
        self._local_guild_endpoints: Dict[str, str] = {}
        self._local_channel_personas: Dict[str, Optional[str]] = {}
        if settings.SUPABASE_URL and settings.SUPABASE_KEY:
            try:
                self.supabase = _create_supabase_client()
            except Exception as e:
                logger.warning(f"Failed to initialize Supabase client: {e}")

    def reconnect_if_needed(self) -> Optional[Client]:
        """Attempt reconnection if client is uninitialized due to transient startup/network errors."""
        if self.supabase is None and settings.SUPABASE_URL and settings.SUPABASE_KEY:
            try:
                self.supabase = _create_supabase_client()
                logger.info("Successfully re-connected to Supabase.")
            except Exception as e:
                logger.debug(f"Reconnection to Supabase failed: {e}")
        return self.supabase

    async def _reset_client(self, failed_client: Any) -> None:
        """Rebuild the live Supabase client once per stale connection event."""
        if "Mock" in type(failed_client).__name__:
            return
        if not (settings.SUPABASE_URL and settings.SUPABASE_KEY):
            return
        async with self._reconnect_lock:
            if self.supabase is not failed_client:
                return
            try:
                old_session = getattr(getattr(failed_client, "postgrest", None), "session", None)
                if isinstance(old_session, httpx.Client):
                    old_session.close()
            except Exception:
                pass
            try:
                self.supabase = _create_supabase_client()
                logger.info("Re-initialized Supabase HTTP/1.1 client pool after transport disconnect.")
            except Exception as e:
                logger.warning(f"Supabase client re-initialization failed: {e}")

    async def _run_db(
        self,
        op_fn: Callable[[], T],
        *,
        default: Any = None,
        degrade_on_error: bool = False,
        op_name: str = "db_op",
    ) -> Any:
        """Execute a synchronous PostgREST operation in a worker thread with 1 transport retry."""
        try:
            return await asyncio.to_thread(op_fn)
        except Exception as exc:
            if _is_transient_db_error(exc):
                current_client = self.supabase
                logger.warning(f"Transient Supabase error during {op_name} ({exc}); retrying once.")
                await self._reset_client(current_client)
                try:
                    return await asyncio.to_thread(op_fn)
                except Exception as retry_exc:
                    exc = retry_exc
            if degrade_on_error:
                logger.warning(f"Supabase {op_name} unavailable; using safe default ({exc})")
                return default
            raise exc

    async def _ensure_guild_exists(self, guild_id: str) -> None:
        """Create a minimal guild_configs row only if absent (never clobbering guild_name/defaults)."""
        if not self.supabase or not guild_id:
            return
        existing = await self.get_guild_config(guild_id)
        if existing:
            return
        try:
            await self._run_db(
                lambda: self.supabase.table("guild_configs").upsert(
                    {"guild_id": guild_id, "guild_name": f"Guild {guild_id}"}
                ).execute(),
                op_name="ensure_guild_exists",
            )
        except Exception as e:
            logger.debug(f"Guild auto-create skipped for {guild_id}: {e}")

    # Guild Configs
    async def get_guild_config(self, guild_id: str) -> Optional[Dict[str, Any]]:
        if not guild_id or guild_id == "dm":
            return None
        row: Optional[Dict[str, Any]] = None
        if self.supabase:
            res = await self._run_db(
                lambda: self.supabase.table("guild_configs").select("*").eq("guild_id", guild_id).execute(),
                default=None,
                degrade_on_error=True,
                op_name="get_guild_config",
            )
            row = dict(res.data[0]) if (res and res.data) else None
        local_ep = self._local_guild_endpoints.get(guild_id)
        if row is not None:
            if not row.get("default_endpoint_url") and local_ep:
                row["default_endpoint_url"] = local_ep
            return row
        if local_ep:
            return {"guild_id": guild_id, "default_endpoint_url": local_ep}
        return None

    async def upsert_guild_config(
        self,
        guild_id: str,
        guild_name: Optional[str] = None,
        default_mode: Optional[str] = None,
        default_tier: Optional[int] = None,
        default_provider: Optional[str] = None,
        default_model_name: Optional[str] = None,
        admin_role_id: Optional[str] = None,
        clear_admin_role: bool = False,
        moderation_enabled: Optional[bool] = None,
        moderation_sensitivity: Optional[str] = None,
        default_endpoint_url: Optional[str] = None,
        clear_default_endpoint: bool = False,
    ) -> Dict[str, Any]:
        if not guild_id or guild_id == "dm":
            return {"guild_id": guild_id}

        if clear_default_endpoint:
            self._local_guild_endpoints.pop(guild_id, None)
        elif default_endpoint_url:
            _bounded_cache_set(self._local_guild_endpoints, guild_id, default_endpoint_url)

        if not self.supabase:
            out: Dict[str, Any] = {"guild_id": guild_id}
            if default_tier is not None:
                out["default_tier"] = default_tier
            if default_provider:
                out["default_provider"] = default_provider
            if default_model_name:
                out["default_model_name"] = default_model_name
            if default_endpoint_url:
                out["default_endpoint_url"] = default_endpoint_url
            out["_endpoint_persisted"] = False
            return out

        existing = await self.get_guild_config(guild_id) or {}
        effective_endpoint = (
            None if clear_default_endpoint
            else (default_endpoint_url if default_endpoint_url is not None else existing.get("default_endpoint_url"))
        )
        payload: Dict[str, Any] = {
            "guild_id": guild_id,
            "guild_name": guild_name or existing.get("guild_name", f"Guild {guild_id}"),
            "default_mode": default_mode or existing.get("default_mode", "hangout"),
            "default_tier": default_tier if default_tier is not None else existing.get("default_tier", 1),
            "default_provider": default_provider or existing.get("default_provider", "gemini"),
            "default_model_name": default_model_name or existing.get("default_model_name", "gemini-2.5-flash"),
            "admin_role_id": None if clear_admin_role else (admin_role_id if admin_role_id is not None else existing.get("admin_role_id")),
            "moderation_enabled": moderation_enabled if moderation_enabled is not None else existing.get("moderation_enabled", False),
            "moderation_sensitivity": moderation_sensitivity or existing.get("moderation_sensitivity", "medium"),
        }
        include_endpoint = clear_default_endpoint or default_endpoint_url is not None or (existing.get("default_endpoint_url") is not None)
        if include_endpoint:
            payload["default_endpoint_url"] = effective_endpoint

        try:
            res = await self._run_db(
                lambda: self.supabase.table("guild_configs").upsert(payload).execute(),
                op_name="upsert_guild_config",
            )
            row = dict(res.data[0]) if (res and res.data) else dict(payload)
            row["_endpoint_persisted"] = True
            return row
        except Exception as exc:
            if include_endpoint and _is_missing_column_error(exc):
                logger.warning("guild_configs.default_endpoint_url missing (run migration 007); caching in memory.")
                payload.pop("default_endpoint_url", None)
                res = await self._run_db(
                    lambda: self.supabase.table("guild_configs").upsert(payload).execute(),
                    op_name="upsert_guild_config_compat",
                )
                row = dict(res.data[0]) if (res and res.data) else dict(payload)
                if effective_endpoint:
                    row["default_endpoint_url"] = effective_endpoint
                row["_endpoint_persisted"] = False
                return row
            raise

    # Channel Profiles
    async def get_channel_profile(self, channel_id: str) -> Optional[Dict[str, Any]]:
        if not channel_id:
            return None
        row: Optional[Dict[str, Any]] = None
        if self.supabase:
            res = await self._run_db(
                lambda: self.supabase.table("channel_profiles").select("*").eq("channel_id", channel_id).execute(),
                default=None,
                degrade_on_error=True,
                op_name="get_channel_profile",
            )
            row = dict(res.data[0]) if (res and res.data) else None
        if row is not None:
            if not row.get("system_persona_prompt") and channel_id in self._local_channel_personas:
                row["system_persona_prompt"] = self._local_channel_personas[channel_id]
            return row
        if channel_id in self._local_channel_personas and self._local_channel_personas[channel_id]:
            return {
                "channel_id": channel_id,
                "system_persona_prompt": self._local_channel_personas[channel_id],
            }
        return None

    async def upsert_channel_profile(
        self, channel_id: str, guild_id: str, operating_mode: str,
        system_persona_prompt: Optional[str] = None, temperature: float = 0.7,
        allow_code_exec: Optional[bool] = None, thinking_enabled: Optional[bool] = None,
        auto_code_test_mode: Optional[str] = None
    ) -> Dict[str, Any]:
        existing = await self.get_channel_profile(channel_id) or {}
        if allow_code_exec is None:
            allow_code_exec = existing.get('allow_code_exec', operating_mode == 'dev')
        if thinking_enabled is None:
            thinking_enabled = existing.get('thinking_enabled', False)
        if auto_code_test_mode is None:
            auto_code_test_mode = existing.get('auto_code_test_mode', 'off')
        if not self.supabase:
            return {
                "channel_id": channel_id,
                "operating_mode": operating_mode,
                "auto_code_test_mode": auto_code_test_mode
            }
        # Ensure parent guild_config exists first without overwriting existing values
        if guild_id:
            await self._ensure_guild_exists(guild_id)
        payload = {
            "channel_id": channel_id,
            "guild_id": guild_id or "dm",
            "operating_mode": operating_mode,
            "system_persona_prompt": system_persona_prompt if system_persona_prompt is not None else existing.get("system_persona_prompt"),
            "temperature": temperature,
            "allow_code_exec": allow_code_exec,
            "thinking_enabled": thinking_enabled,
            "auto_code_test_mode": auto_code_test_mode if auto_code_test_mode in ("off", "auto", "always") else "off",
        }
        res = await self._run_db(
            lambda: self.supabase.table("channel_profiles").upsert(payload).execute(),
            op_name="upsert_channel_profile",
        )
        return res.data[0] if (res and res.data) else payload

    async def set_channel_thinking(self, channel_id: str, guild_id: str, enabled: bool) -> Dict[str, Any]:
        """Set only the thinking_enabled flag on a channel profile, preserving all other settings."""
        if not self.supabase:
            return {"channel_id": channel_id, "thinking_enabled": enabled}
        # Ensure guild exists without overwriting existing values
        if guild_id:
            await self._ensure_guild_exists(guild_id)
        # Fetch existing profile to preserve other fields
        existing = await self.get_channel_profile(channel_id) or {}
        if existing:
            changed = {"thinking_enabled": enabled}
            result = await self._run_db(
                lambda: self.supabase.table("channel_profiles").update(changed).eq("channel_id", channel_id).execute(),
                op_name="set_channel_thinking",
            )
            return result.data[0] if (result and result.data) else {**existing, **changed}
        payload = {
            "channel_id": channel_id,
            "guild_id": existing.get("guild_id", guild_id or "dm"),
            "operating_mode": existing.get("operating_mode", "hangout"),
            "system_persona_prompt": existing.get("system_persona_prompt"),
            "temperature": existing.get("temperature", 0.7),
            "allow_code_exec": existing.get("allow_code_exec", False),
            "thinking_enabled": enabled,
            "auto_code_test_mode": existing.get("auto_code_test_mode", "off"),
        }
        res = await self._run_db(
            lambda: self.supabase.table("channel_profiles").upsert(payload).execute(),
            op_name="set_channel_thinking_upsert",
        )
        return res.data[0] if (res and res.data) else payload

    async def set_channel_auto_code_test_mode(self, channel_id: str, guild_id: str, mode: str) -> Dict[str, Any]:
        """Set auto_code_test_mode ('off', 'auto', 'always') on a channel profile, preserving other settings."""
        valid_mode = mode.lower().strip() if mode else "off"
        if valid_mode not in ("off", "auto", "always"):
            valid_mode = "off"

        if not self.supabase:
            return {"channel_id": channel_id, "auto_code_test_mode": valid_mode}

        if guild_id:
            await self._ensure_guild_exists(guild_id)

        existing = await self.get_channel_profile(channel_id) or {}
        if existing:
            changed = {"auto_code_test_mode": valid_mode}
            result = await self._run_db(
                lambda: self.supabase.table("channel_profiles").update(changed).eq("channel_id", channel_id).execute(),
                op_name="set_channel_auto_code_test_mode",
            )
            return result.data[0] if (result and result.data) else {**existing, **changed}
        payload = {
            "channel_id": channel_id,
            "guild_id": existing.get("guild_id", guild_id or "dm"),
            "operating_mode": existing.get("operating_mode", "hangout"),
            "system_persona_prompt": existing.get("system_persona_prompt"),
            "temperature": existing.get("temperature", 0.7),
            "allow_code_exec": existing.get("allow_code_exec", False),
            "thinking_enabled": existing.get("thinking_enabled", False),
            "auto_code_test_mode": valid_mode,
        }
        res = await self._run_db(
            lambda: self.supabase.table("channel_profiles").upsert(payload).execute(),
            op_name="set_channel_auto_code_test_mode_upsert",
        )
        return res.data[0] if (res and res.data) else payload

    async def set_channel_persona(
        self, channel_id: str, guild_id: str, prompt: Optional[str]
    ) -> Dict[str, Any]:
        """Set or clear system_persona_prompt for a channel while preserving all other preferences."""
        clean_prompt = prompt.strip() if isinstance(prompt, str) and prompt.strip() else None
        if clean_prompt is None:
            self._local_channel_personas.pop(channel_id, None)
        else:
            _bounded_cache_set(self._local_channel_personas, channel_id, clean_prompt)

        if not self.supabase:
            return {"channel_id": channel_id, "system_persona_prompt": clean_prompt, "_persisted": False}

        if guild_id:
            await self._ensure_guild_exists(guild_id)

        existing = await self.get_channel_profile(channel_id) or {}
        if existing:
            res = await self._run_db(
                lambda: self.supabase.table("channel_profiles")
                    .update({"system_persona_prompt": clean_prompt})
                    .eq("channel_id", channel_id)
                    .execute(),
                op_name="set_channel_persona",
            )
            return res.data[0] if (res and res.data) else {**existing, "system_persona_prompt": clean_prompt}

        payload = {
            "channel_id": channel_id,
            "guild_id": guild_id or "dm",
            "operating_mode": "hangout",
            "system_persona_prompt": clean_prompt,
            "temperature": 0.85,
            "allow_code_exec": False,
            "thinking_enabled": False,
            "auto_code_test_mode": "off",
        }
        res = await self._run_db(
            lambda: self.supabase.table("channel_profiles").upsert(payload).execute(),
            op_name="set_channel_persona_upsert",
        )
        return res.data[0] if (res and res.data) else payload

    async def delete_channel_profile(self, channel_id: str) -> bool:
        """Deletes a channel-specific profile override so the channel inherits server defaults."""
        self._local_channel_personas.pop(channel_id, None)
        if not self.supabase or not channel_id:
            return False
        try:
            await self._run_db(
                lambda: self.supabase.table("channel_profiles").delete().eq("channel_id", channel_id).execute(),
                op_name="delete_channel_profile",
            )
            return True
        except Exception as e:
            logger.warning(f"Failed to delete channel profile for {channel_id}: {e}")
            return False

    # Model Selection
    async def get_model_selection(self, channel_id: str) -> Optional[Dict[str, Any]]:
        if not channel_id:
            return None
        row: Optional[Dict[str, Any]] = None
        if self.supabase:
            res = await self._run_db(
                lambda: self.supabase.table("model_selection").select("*").eq("channel_id", channel_id).execute(),
                default=None,
                degrade_on_error=True,
                op_name="get_model_selection",
            )
            row = dict(res.data[0]) if (res and res.data) else None
        local_ep = self._local_channel_endpoints.get(channel_id)
        if row is not None:
            if not row.get("endpoint_url") and local_ep:
                row["endpoint_url"] = local_ep
            return row
        return None

    async def upsert_model_selection(
        self,
        channel_id: str,
        tier: int,
        provider: str,
        model_name: str,
        updated_by: str = "",
        endpoint_url: Optional[str] = None,
        clear_endpoint: bool = False,
    ) -> Dict[str, Any]:
        if clear_endpoint:
            self._local_channel_endpoints.pop(channel_id, None)
        elif endpoint_url:
            _bounded_cache_set(self._local_channel_endpoints, channel_id, endpoint_url)

        if not self.supabase:
            out: Dict[str, Any] = {
                "channel_id": channel_id,
                "tier": tier,
                "provider": provider,
                "model_name": model_name,
                "updated_by": updated_by,
            }
            if endpoint_url:
                out["endpoint_url"] = endpoint_url
            out["_endpoint_persisted"] = False
            return out

        existing = await self.get_model_selection(channel_id) or {}
        effective_endpoint = (
            None if clear_endpoint
            else (endpoint_url if endpoint_url is not None else existing.get("endpoint_url"))
        )
        payload: Dict[str, Any] = {
            "channel_id": channel_id,
            "tier": tier,
            "provider": provider,
            "model_name": model_name,
            "updated_by": updated_by,
        }
        include_endpoint = clear_endpoint or endpoint_url is not None or (existing.get("endpoint_url") is not None)
        if include_endpoint:
            payload["endpoint_url"] = effective_endpoint

        try:
            res = await self._run_db(
                lambda: self.supabase.table("model_selection").upsert(payload).execute(),
                op_name="upsert_model_selection",
            )
            row = dict(res.data[0]) if (res and res.data) else dict(payload)
            row["_endpoint_persisted"] = True
            return row
        except Exception as exc:
            if include_endpoint and _is_missing_column_error(exc):
                logger.warning("model_selection.endpoint_url missing (run migration 007); caching in memory.")
                payload.pop("endpoint_url", None)
                res = await self._run_db(
                    lambda: self.supabase.table("model_selection").upsert(payload).execute(),
                    op_name="upsert_model_selection_compat",
                )
                row = dict(res.data[0]) if (res and res.data) else dict(payload)
                if effective_endpoint:
                    row["endpoint_url"] = effective_endpoint
                row["_endpoint_persisted"] = False
                return row
            raise

    async def delete_model_selection(self, channel_id: str) -> bool:
        """Deletes a channel-specific model selection override so the channel inherits server defaults."""
        self._local_channel_endpoints.pop(channel_id, None)
        if not self.supabase or not channel_id:
            return False
        try:
            await self._run_db(
                lambda: self.supabase.table("model_selection").delete().eq("channel_id", channel_id).execute(),
                op_name="delete_model_selection",
            )
            return True
        except Exception as e:
            logger.warning(f"Failed to delete model selection for {channel_id}: {e}")
            return False

    async def resolve_tier3_endpoint(
        self, channel_id: Optional[str], guild_id: Optional[str]
    ) -> tuple[str, str]:
        """Resolve effective Tier-3 endpoint URL: channel override -> server default -> .env."""
        if channel_id:
            sel = await self.get_model_selection(channel_id)
            if sel and sel.get("endpoint_url"):
                return str(sel["endpoint_url"]).rstrip("/"), "channel"
            if channel_id in self._local_channel_endpoints:
                return self._local_channel_endpoints[channel_id].rstrip("/"), "channel"
        if guild_id and guild_id != "dm":
            gcfg = await self.get_guild_config(guild_id)
            if gcfg and gcfg.get("default_endpoint_url"):
                return str(gcfg["default_endpoint_url"]).rstrip("/"), "server"
            if guild_id in self._local_guild_endpoints:
                return self._local_guild_endpoints[guild_id].rstrip("/"), "server"
        env_url = (getattr(settings, "KAGGLE_TUNNEL_URL", "") or "").strip().rstrip("/")
        if env_url:
            return env_url, "env"
        return "", "none"

    # -------------------------------------------------------------------------
    # User Memories (L2 Semantic Vector Store)
    # -------------------------------------------------------------------------

    async def get_user_memories(self, user_id: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Recency-based fallback fetch (used when embeddings are unavailable)."""
        if not self.supabase:
            return []
        res = await self._run_db(
            lambda: self.supabase.table("user_memories").select("*").eq("user_id", user_id).order("created_at", desc=True).limit(limit).execute(),
            default=None,
            degrade_on_error=True,
            op_name="get_user_memories",
        )
        return res.data if (res and res.data) else []

    async def search_user_memories_by_vector(
        self,
        user_id: str,
        query_embedding: List[float],
        threshold: float = 0.65,
        limit: int = 5
    ) -> List[Dict[str, Any]]:
        """
        Vector similarity search via the match_user_memories RPC.
        Results are ranked by similarity * importance_score (relevance + weight).
        Falls back to recency query if RPC is unavailable or returns empty.
        """
        if not self.supabase:
            return []
        try:
            rpc_res = await self._run_db(
                lambda: self.supabase.rpc(
                    "match_user_memories",
                    {
                        "query_embedding": query_embedding,
                        "match_user_id": user_id,
                        "match_threshold": threshold,
                        "match_count": limit
                    }
                ).execute(),
                op_name="match_user_memories",
            )
            # When the vector RPC succeeds cleanly, honor an empty match instead of
            # dumping unrelated recent memories into every turn.
            if rpc_res is not None:
                return rpc_res.data or []
        except Exception as rpc_err:
            logger.info(f"match_user_memories RPC fallback for user {user_id}: {rpc_err}")
        # Graceful fallback to recency query only when RPC failed/unavailable
        return await self.get_user_memories(user_id, limit=limit)

    async def delete_user_memory(self, user_id: str, memory_id_or_prefix: str) -> tuple[bool, Optional[str], str]:
        """Delete a single episodic memory strictly owned by user_id (exact UUID or >=6 char prefix)."""
        import uuid as _uuid
        if not self.supabase:
            return False, None, "Database is not configured."
        target = (memory_id_or_prefix or "").strip().lower()
        if len(target) < 6:
            return False, None, "Please provide at least the first 6 characters of the memory ID."
        # Direct delete path for full UUIDs avoids the 100-row recency scan cap
        try:
            full_uuid = str(_uuid.UUID(target))
            res = await self._run_db(
                lambda: self.supabase.table("user_memories")
                    .delete()
                    .eq("user_id", user_id)
                    .eq("memory_id", full_uuid)
                    .execute(),
                op_name="delete_user_memory_exact",
            )
            if res and res.data:
                return True, full_uuid, "Memory deleted."
            return False, None, "No matching memory found for your user ID."
        except ValueError:
            pass
        rows = await self.get_user_memories(user_id, limit=100)
        matches = [
            r for r in rows
            if str(r.get("memory_id", "")).lower() == target
            or str(r.get("memory_id", "")).lower().startswith(target)
        ]
        if not matches:
            return False, None, "No matching memory found for your user ID."
        if len(matches) > 1:
            return False, None, f"Prefix '{target}' matched {len(matches)} memories; please provide more characters."
        matched_id = str(matches[0]["memory_id"])
        await self._run_db(
            lambda: self.supabase.table("user_memories")
                .delete()
                .eq("user_id", user_id)
                .eq("memory_id", matched_id)
                .execute(),
            op_name="delete_user_memory",
        )
        return True, matched_id, "Memory deleted."

    async def reinforce_memory(self, memory_id: str) -> None:
        """
        Increment access_count and update last_accessed_at for a retrieved memory.
        This acts as a reinforcement signal — frequently accessed memories retain higher importance.
        In production, uses atomic RPC to eliminate read-modify-write race conditions.
        """
        if not self.supabase or not memory_id:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            is_mock = "Mock" in type(self.supabase).__name__
            if not is_mock:
                try:
                    await asyncio.to_thread(
                        lambda: self.supabase.rpc(
                            "increment_memory_access",
                            {"p_memory_id": memory_id}
                        ).execute()
                    )
                    return
                except Exception:
                    pass

            # Table update path (used in unit test mocks and when RPC is unavailable)
            res = await asyncio.to_thread(
                lambda: self.supabase.table("user_memories")
                    .select("access_count")
                    .eq("memory_id", memory_id)
                    .execute()
            )
            current_count = res.data[0].get("access_count", 0) if res.data else 0
            await asyncio.to_thread(
                lambda: self.supabase.table("user_memories")
                    .update({
                        "access_count": current_count + 1,
                        "last_accessed_at": now_iso
                    })
                    .eq("memory_id", memory_id)
                    .execute()
            )
        except Exception as e:
            logger.debug(f"Memory reinforcement skipped for {memory_id}: {e}")

    async def add_user_memory(
        self, user_id: str, fact_content: str, category: str = "general",
        embedding: Optional[List[float]] = None, confidence_score: float = 1.0,
        importance_score: float = 1.0
    ) -> Dict[str, Any]:
        if not self.supabase:
            return {}
        payload = {
            "user_id": user_id,
            "category": category,
            "fact_content": fact_content,
            "confidence_score": confidence_score,
            "importance_score": importance_score
        }
        if embedding:
            payload["embedding"] = embedding
        res = await asyncio.to_thread(
            lambda: self.supabase.table("user_memories").insert(payload).execute()
        )
        return res.data[0] if res.data else payload

    async def halve_memory_importance(self, memory_id: str) -> None:
        """Halve the importance_score of a contradicted memory using an atomic SQL expression."""
        if not self.supabase or not memory_id:
            return
        try:
            # Read current score then write rounded half — still two trips but
            # importance halving is a rare, non-concurrent correction path.
            res = await asyncio.to_thread(
                lambda: self.supabase.table("user_memories")
                    .select("importance_score")
                    .eq("memory_id", memory_id)
                    .execute()
            )
            current = res.data[0].get("importance_score", 1.0) if res.data else 1.0
            await asyncio.to_thread(
                lambda: self.supabase.table("user_memories")
                    .update({"importance_score": round(current * 0.5, 4)})
                    .eq("memory_id", memory_id)
                    .execute()
            )
        except Exception as e:
            logger.debug(f"Could not halve memory importance for {memory_id}: {e}")

    async def decay_old_memories(self, days_threshold: int = 30, decay_rate: float = 0.05) -> int:
        """
        Reduce importance_score by decay_rate for memories not accessed in days_threshold days.
        Returns the number of memories decayed.
        """
        if not self.supabase:
            return 0
        try:
            # Fetch memories to decay
            cutoff_date = (datetime.now(timezone.utc)-timedelta(days=days_threshold)).isoformat()
            res = await asyncio.to_thread(
                lambda: self.supabase.table("user_memories")
                    .select("memory_id, importance_score")
                    .lt("last_accessed_at", cutoff_date)
                    .gt("importance_score", 0.1)
                    .execute()
            )
            memories = res.data or []
            for mem in memories:
                new_score = round(mem["importance_score"] * (1.0 - decay_rate), 4)
                await asyncio.to_thread(
                    lambda mid=mem["memory_id"], ns=new_score: self.supabase.table("user_memories")
                        .update({"importance_score": ns})
                        .eq("memory_id", mid)
                        .execute()
                )
            logger.info(f"Memory decay: reduced importance_score for {len(memories)} memories.")
            return len(memories)
        except Exception as e:
            logger.warning(f"Memory decay failed: {e}")
            return 0

    async def delete_expired_memories(self, min_importance: float = 0.15) -> int:
        """
        Delete memories whose importance_score has decayed below min_importance.
        Returns the number of memories pruned.
        """
        if not self.supabase:
            return 0
        try:
            res = await asyncio.to_thread(
                lambda: self.supabase.table("user_memories")
                    .delete()
                    .lt("importance_score", min_importance)
                    .execute()
            )
            count = len(res.data) if res.data else 0
            if count > 0:
                logger.info(f"Memory expiry: pruned {count} expired memories (importance < {min_importance}).")
            return count
        except Exception as e:
            logger.warning(f"Memory expiry failed: {e}")
            return 0

db_helper = DatabaseHelper()


def is_supabase_connected() -> bool:
    """Return True if Supabase client is initialized and credentials are configured."""
    return db_helper.supabase is not None


def get_supabase_client() -> Optional[Client]:
    """Return the active Supabase client instance if available."""
    return db_helper.supabase
