"""Daily UTC quota guard for uncached Serper API calls.

Cache hits never consume quota. Autonomous chat searches stop before the
configured reserve percentage so explicit /search commands retain headroom.
"""

from __future__ import annotations
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

from backend.config import settings

logger = logging.getLogger("zauq.search.quota")


def _default_persist_path() -> Path | None:
    if os.environ.get("ZAUQ_ENV_FILE") == "/dev/null" or "PYTEST_CURRENT_TEST" in os.environ:
        return None
    return Path("logs") / "serper_quota.json"


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class SerperQuotaTracker:
    """Tracks daily uncached Serper API calls with an explicit-search reserve pool."""

    def __init__(self, persist_path: Path | None = None, use_default_path: bool = True) -> None:
        self._explicit_path = persist_path
        self._use_default_path = use_default_path
        self._day = _utc_day()
        self._used = 0
        self._loaded = False

    def _path(self) -> Path | None:
        if self._explicit_path is not None:
            return self._explicit_path
        return _default_persist_path() if self._use_default_path else None

    def _ensure_loaded(self) -> None:
        today = _utc_day()
        if not self._loaded:
            self._loaded = True
            p = self._path()
            if p and p.exists():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if data.get("day") == today and isinstance(data.get("used"), int):
                        self._day = today
                        self._used = max(0, data["used"])
                        return
                except Exception as exc:
                    logger.debug(f"Could not read Serper quota state: {exc}")
        if self._day != today:
            self._day = today
            self._used = 0
            self._save()

    def _save(self) -> None:
        p = self._path()
        if not p:
            return
        tmp_name: str | None = None
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            lock_path = p.with_suffix(".lock")
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        encoding="utf-8",
                        dir=p.parent,
                        prefix=".serper_quota_",
                        suffix=".tmp",
                        delete=False,
                    ) as tmp_file:
                        tmp_name = tmp_file.name
                        json.dump({"day": self._day, "used": self._used}, tmp_file)
                    os.replace(tmp_name, p)
                    tmp_name = None
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except Exception as exc:
            logger.debug(f"Could not persist Serper quota state: {exc}")
        finally:
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass

    def _limits(self) -> tuple[int, int]:
        daily_limit = max(0, int(getattr(settings, "SERPER_DAILY_CALL_LIMIT", 50)))
        if daily_limit == 0:
            return 0, 0
        reserve_pct = max(0, min(95, int(getattr(settings, "SERPER_AUTO_RESERVE_PERCENT", 20))))
        reserve = int(round(daily_limit * reserve_pct / 100.0))
        auto_cap = max(0, daily_limit - reserve)
        return daily_limit, auto_cap

    def check(self, *, is_explicit: bool = False, requested: int = 1) -> tuple[bool, int, str | None]:
        """Return (allowed, remaining_for_mode, reason_if_denied)."""
        self._ensure_loaded()
        daily_limit, auto_cap = self._limits()
        if daily_limit == 0:
            return True, -1, None
        cap = daily_limit if is_explicit else auto_cap
        remaining = max(0, cap - self._used)
        if requested <= remaining:
            return True, remaining, None
        if not is_explicit and self._used < daily_limit:
            return (
                False,
                remaining,
                f"Auto web search budget reached ({self._used}/{auto_cap} auto calls used; "
                f"{daily_limit - self._used} reserved for explicit /search today).",
            )
        return (
            False,
            remaining,
            f"Daily Serper search limit reached ({self._used}/{daily_limit} calls used today).",
        )

    def record(self, count: int = 1) -> None:
        """Increment daily uncached Serper API call count."""
        if count <= 0:
            return
        self._ensure_loaded()
        self._used += int(count)
        self._save()

    def snapshot(self) -> dict[str, Any]:
        """Return non-sensitive quota status for telemetry endpoints."""
        self._ensure_loaded()
        daily_limit, auto_cap = self._limits()
        return {
            "day_utc": self._day,
            "used": self._used,
            "daily_limit": daily_limit,
            "auto_limit": auto_cap,
            "remaining_total": None if daily_limit == 0 else max(0, daily_limit - self._used),
            "remaining_auto": None if daily_limit == 0 else max(0, auto_cap - self._used),
        }

    def reset(self) -> None:
        """Reset in-memory (and persisted) counter for the current UTC day."""
        self._day = _utc_day()
        self._used = 0
        self._loaded = True
        self._save()


serper_quota = SerperQuotaTracker()
