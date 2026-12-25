from __future__ import annotations
import json
import logging
import time
import urllib.parse
from typing import AsyncGenerator, Dict, List, Optional, Tuple
import httpx

from backend.config import settings
from backend.memory.usage import record_usage
from backend.models.gemini_client import sanitize_response_output
from backend.security.ssrf import (
    _check_tier3_host_allowlist,
    get_validated_tier3_ips,
    validate_tier3_endpoint_url_async,
)

logger = logging.getLogger("zauq.kaggle_client")

_PROBE_CACHE_TTL_SECONDS = 30.0
_PROBE_CACHE_MAX_ENTRIES = 128
# url -> (timestamp_monotonic, is_online, detected_model)
_PROBE_CACHE: dict[str, tuple[float, bool, Optional[str]]] = {}


def _store_probe_cache(key: str, ok: bool, model: Optional[str]) -> None:
    now = time.monotonic()
    if len(_PROBE_CACHE) >= _PROBE_CACHE_MAX_ENTRIES:
        expired = [k for k, (ts, _, _) in _PROBE_CACHE.items() if now - ts >= _PROBE_CACHE_TTL_SECONDS]
        for k in expired:
            _PROBE_CACHE.pop(k, None)
        if len(_PROBE_CACHE) >= _PROBE_CACHE_MAX_ENTRIES:
            oldest = min(_PROBE_CACHE, key=lambda k: _PROBE_CACHE[k][0])
            _PROBE_CACHE.pop(oldest, None)
    _PROBE_CACHE[key] = (now, ok, model)


def clear_probe_cache(url: Optional[str] = None) -> None:
    """Clear cached probe results (all or a specific endpoint URL)."""
    if url:
        _PROBE_CACHE.pop(url.rstrip("/"), None)
    else:
        _PROBE_CACHE.clear()


def _is_trusted_for_global_key(tunnel_url: str) -> bool:
    """Only attach global KAGGLE_API_KEY to trusted Tier-3 tunnel origins."""
    if not tunnel_url:
        return False
    clean = tunnel_url.rstrip("/").lower()
    tp = urllib.parse.urlsplit(clean)
    if tp.scheme != "https" or not tp.hostname:
        return False
    raw_allow = (getattr(settings, "TIER3_ALLOWED_HOSTS", "") or "").strip()
    if raw_allow:
        host = tp.hostname.lower().strip("[]").rstrip(".")
        allowed, _ = _check_tier3_host_allowlist(host)
        return allowed
    env_url = (getattr(settings, "KAGGLE_TUNNEL_URL", "") or "").strip().rstrip("/").lower()
    if env_url:
        ep = urllib.parse.urlsplit(env_url)
        return ep.scheme == tp.scheme and ep.netloc == tp.netloc
    # Neither allowlist nor static env URL configured (owner-only dynamic tunnel mode)
    return True


class KaggleClient:
    """OpenAI-compatible client for Tier-3 remote GPU tunnels (Cloudflare, ngrok, vLLM, etc.)."""

    def __init__(self, tunnel_url: Optional[str] = None, api_key: Optional[str] = None):
        raw = tunnel_url if tunnel_url is not None else settings.KAGGLE_TUNNEL_URL
        self.tunnel_url = (raw or "").strip().rstrip("/")
        if api_key is not None:
            self.api_key = api_key
        else:
            global_key = getattr(settings, "KAGGLE_API_KEY", "") or ""
            self.api_key = global_key if (global_key and _is_trusted_for_global_key(self.tunnel_url)) else ""

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _pinned_targets(self, url: str) -> list[tuple[httpx.URL | str, Dict[str, str], Dict[str, object]]]:
        """Build IP-pinned targets (Host + TLS SNI) when validated public IPs are available."""
        parsed = urllib.parse.urlsplit(url)
        base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", "")).rstrip("/")
        ips = get_validated_tier3_ips(base)
        if not ips or not parsed.hostname:
            return [(url, self._headers(), {})]
        ascii_host = parsed.hostname.encode("idna").decode("ascii")
        host_header = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
        port = parsed.port
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        if port and port != default_port:
            host_header = f"{host_header}:{port}"
        targets = []
        parsed_httpx = httpx.URL(url)
        for ip in ips:
            headers = dict(self._headers())
            headers["Host"] = host_header
            targets.append((parsed_httpx.copy_with(host=ip), headers, {"sni_hostname": ascii_host}))
        return targets

    async def probe(self, force: bool = False) -> Tuple[bool, Optional[str], Optional[str]]:
        """Validate SSRF and probe /v1/models (falling back to /health) with 30s cache.

        Returns (is_online, detected_model_id, error_message).
        """
        if not self.tunnel_url:
            return False, None, "Tier-3 tunnel URL is not configured."

        ok, normalized, ssrf_err = await validate_tier3_endpoint_url_async(self.tunnel_url)
        if not ok:
            return False, None, ssrf_err
        self.tunnel_url = normalized

        now = time.monotonic()
        if not force and normalized in _PROBE_CACHE:
            ts, cached_ok, cached_model = _PROBE_CACHE[normalized]
            if now - ts < _PROBE_CACHE_TTL_SECONDS:
                return cached_ok, cached_model, (None if cached_ok else "Tier-3 tunnel unreachable (cached).")

        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=False, trust_env=False) as client:
                for target_url, headers, ext in self._pinned_targets(f"{normalized}/v1/models"):
                    try:
                        kwargs = {"headers": headers}
                        if ext:
                            kwargs["extensions"] = ext
                        res = await client.get(target_url, **kwargs)
                        if res.status_code == 200:
                            detected: Optional[str] = None
                            try:
                                body = res.json()
                                data = body.get("data") if isinstance(body, dict) else None
                                if isinstance(data, list) and data and isinstance(data[0], dict):
                                    detected = str(data[0].get("id") or "").strip() or None
                            except Exception:
                                detected = None
                            _store_probe_cache(normalized, True, detected)
                            return True, detected, None
                        break
                    except httpx.RequestError:
                        continue

                last_status = None
                for target_url, headers, ext in self._pinned_targets(f"{normalized}/health"):
                    try:
                        kwargs = {"headers": headers}
                        if ext:
                            kwargs["extensions"] = ext
                        res_h = await client.get(target_url, **kwargs)
                        last_status = res_h.status_code
                        if res_h.status_code == 200:
                            _store_probe_cache(normalized, True, None)
                            return True, None, None
                        break
                    except httpx.RequestError:
                        continue

                _store_probe_cache(normalized, False, None)
                if last_status is not None:
                    return False, None, f"Tier-3 worker returned HTTP {last_status}."
                return False, None, "Tier-3 worker unreachable."
        except Exception as exc:
            logger.debug(f"Tier-3 probe failed for {normalized}: {type(exc).__name__}")
            _store_probe_cache(normalized, False, None)
            return False, None, f"Tier-3 worker unreachable: {type(exc).__name__}"

    async def ping(self) -> bool:
        is_online, _, _ = await self.probe()
        return is_online

    def _build_payload(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str],
        temperature: float,
        stream: bool,
        model_name: Optional[str],
    ) -> Dict[str, object]:
        formatted_messages = []
        if system_prompt:
            formatted_messages.append({"role": "system", "content": system_prompt})
        formatted_messages.extend(messages)
        payload: Dict[str, object] = {
            "messages": formatted_messages,
            "temperature": temperature,
            "stream": stream,
        }
        if model_name:
            payload["model"] = model_name
        return payload

    async def generate(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        model_name: Optional[str] = None,
    ) -> str:
        if not self.tunnel_url:
            raise ValueError("Tier-3 tunnel URL is not configured. Use /model tunnel to set one.")

        is_online, detected_model, probe_err = await self.probe()
        if not is_online:
            raise RuntimeError(probe_err or "Tier 3 (Kaggle T4 Tunnel) is currently offline or unreachable.")

        effective_model = model_name or detected_model
        url = f"{self.tunnel_url}/v1/chat/completions"
        payload = self._build_payload(messages, system_prompt, temperature, stream=False, model_name=effective_model)

        async with httpx.AsyncClient(timeout=60.0, follow_redirects=False, trust_env=False) as client:
            last_exc: Exception | None = None
            for target_url, headers, ext in self._pinned_targets(url):
                try:
                    kwargs = {"json": payload, "headers": headers}
                    if ext:
                        kwargs["extensions"] = ext
                    res = await client.post(target_url, **kwargs)
                    if res.status_code != 200:
                        raise RuntimeError(f"Tier-3 API Error ({res.status_code}): {res.text[:500]}")
                    data = res.json()
                    record_usage("kaggle", str(effective_model or "worker-default"), data)
                    try:
                        msg = data["choices"][0]["message"]
                        raw_text = msg.get("content") or ""
                        return sanitize_response_output(raw_text)
                    except (KeyError, IndexError, TypeError) as parse_err:
                        raise RuntimeError(f"Unexpected response format from Tier-3 worker ({type(parse_err).__name__}).")
                except httpx.RequestError as exc:
                    last_exc = exc
                    continue
            raise RuntimeError(f"Tier-3 worker unreachable: {type(last_exc).__name__ if last_exc else 'connection failed'}")

    async def generate_stream(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        model_name: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        if not self.tunnel_url:
            raise ValueError("Tier-3 tunnel URL is not configured. Use /model tunnel to set one.")

        is_online, detected_model, probe_err = await self.probe()
        if not is_online:
            raise RuntimeError(probe_err or "Tier 3 (Kaggle T4 Tunnel) is currently offline or unreachable.")

        effective_model = model_name or detected_model
        url = f"{self.tunnel_url}/v1/chat/completions"
        payload = self._build_payload(messages, system_prompt, temperature, stream=True, model_name=effective_model)

        async with httpx.AsyncClient(timeout=60.0, follow_redirects=False, trust_env=False) as client:
            target_url, headers, ext = self._pinned_targets(url)[0]
            kwargs = {"json": payload, "headers": headers}
            if ext:
                kwargs["extensions"] = ext
            async with client.stream("POST", target_url, **kwargs) as res:
                if res.status_code != 200:
                    err = await res.aread()
                    raise RuntimeError(f"Tier-3 Streaming Error ({res.status_code}): {err.decode(errors='replace')[:500]}")

                async for line in res.aiter_lines():
                    if line.startswith("data: "):
                        data_str = line[6:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            data = json.loads(data_str)
                            content = data["choices"][0].get("delta", {}).get("content", "")
                            if content:
                                yield content
                        except (json.JSONDecodeError, KeyError, IndexError):
                            continue
