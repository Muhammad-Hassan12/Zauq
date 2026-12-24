from __future__ import annotations
import json
import logging
import time
from typing import AsyncGenerator, Dict, List, Optional, Tuple
import httpx

from backend.config import settings
from backend.memory.usage import record_usage
from backend.security.ssrf import validate_tier3_endpoint_url_async

logger = logging.getLogger("zauq.kaggle_client")

_PROBE_CACHE_TTL_SECONDS = 30.0
# url -> (timestamp_monotonic, is_online, detected_model)
_PROBE_CACHE: dict[str, tuple[float, bool, Optional[str]]] = {}


def clear_probe_cache(url: Optional[str] = None) -> None:
    """Clear cached probe results (all or a specific endpoint URL)."""
    if url:
        _PROBE_CACHE.pop(url.rstrip("/"), None)
    else:
        _PROBE_CACHE.clear()


class KaggleClient:
    """OpenAI-compatible client for Tier-3 remote GPU tunnels (Cloudflare, ngrok, vLLM, etc.)."""

    def __init__(self, tunnel_url: Optional[str] = None, api_key: Optional[str] = None):
        raw = tunnel_url if tunnel_url is not None else settings.KAGGLE_TUNNEL_URL
        self.tunnel_url = (raw or "").strip().rstrip("/")
        self.api_key = (api_key if api_key is not None else getattr(settings, "KAGGLE_API_KEY", "")) or ""

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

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
                # Prefer /v1/models so we can auto-detect the hosted model name
                try:
                    res = await client.get(f"{normalized}/v1/models", headers=self._headers())
                    if res.status_code == 200:
                        detected: Optional[str] = None
                        try:
                            body = res.json()
                            data = body.get("data") if isinstance(body, dict) else None
                            if isinstance(data, list) and data and isinstance(data[0], dict):
                                detected = str(data[0].get("id") or "").strip() or None
                        except Exception:
                            detected = None
                        _PROBE_CACHE[normalized] = (now, True, detected)
                        return True, detected, None
                except httpx.RequestError:
                    pass

                # Fallback: /health endpoint
                res_h = await client.get(f"{normalized}/health", headers=self._headers())
                if res_h.status_code == 200:
                    _PROBE_CACHE[normalized] = (now, True, None)
                    return True, None, None
                _PROBE_CACHE[normalized] = (now, False, None)
                return False, None, f"Tier-3 worker returned HTTP {res_h.status_code}."
        except Exception as exc:
            logger.debug(f"Tier-3 probe failed for {normalized}: {exc}")
            _PROBE_CACHE[normalized] = (now, False, None)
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
            res = await client.post(url, json=payload, headers=self._headers())
            if res.status_code != 200:
                raise RuntimeError(f"Tier-3 API Error ({res.status_code}): {res.text[:500]}")
            data = res.json()
            record_usage("kaggle", str(effective_model or "worker-default"), data)
            return data["choices"][0]["message"]["content"]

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
            async with client.stream("POST", url, json=payload, headers=self._headers()) as res:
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
