from __future__ import annotations
import asyncio
import html as html_lib
import ipaddress
import logging
import re
import time
import urllib.parse
import zlib
from html.parser import HTMLParser
import httpx

from backend.config import settings
from backend.search.cache import SearchCache, fetch_cache
from backend.search.models import FetchResult
from backend.security.ssrf import (
    is_safe_ip_address,
    is_safe_public_url,
    is_safe_public_url_async,
    resolve_and_validate_public_ips,
)

logger = logging.getLogger("zauq.search.fetcher")

# Semaphore shared across all concurrent fetch calls
_FETCH_SEM: asyncio.Semaphore | None = None

# Lightweight circuit breaker for Jina Reader
_jina_consecutive_failures: int = 0
_jina_open_until: float = 0.0

_NEGATIVE_CACHE_TTL_SECONDS = 60
_neg_fetch_cache = SearchCache(max_entries=256)


def _get_semaphore() -> asyncio.Semaphore:
    global _FETCH_SEM
    if _FETCH_SEM is None:
        concurrency = max(1, int(getattr(settings, "WEB_FETCH_CONCURRENCY", 3)))
        _FETCH_SEM = asyncio.Semaphore(concurrency)
    return _FETCH_SEM


def reset_jina_circuit_breaker() -> None:
    """Reset Jina circuit breaker state (useful for tests/operator reload)."""
    global _jina_consecutive_failures, _jina_open_until
    _jina_consecutive_failures = 0
    _jina_open_until = 0.0


def _is_jina_open() -> bool:
    return time.monotonic() < _jina_open_until


def _record_jina_success() -> None:
    global _jina_consecutive_failures, _jina_open_until
    _jina_consecutive_failures = 0
    _jina_open_until = 0.0


def _record_jina_failure() -> None:
    global _jina_consecutive_failures, _jina_open_until
    threshold = max(1, int(getattr(settings, "JINA_CIRCUIT_BREAKER_THRESHOLD", 2)))
    cooldown = max(10, int(getattr(settings, "JINA_CIRCUIT_BREAKER_COOLDOWN_SECONDS", 180)))
    _jina_consecutive_failures += 1
    if _jina_consecutive_failures >= threshold:
        _jina_open_until = time.monotonic() + cooldown
        logger.warning(f"Jina circuit breaker opened for {cooldown}s after {_jina_consecutive_failures} failures.")


_BINARY_CONTENT_PREFIXES = ("image/", "video/", "audio/", "font/")
_BINARY_CONTENT_TYPES = frozenset({
    "application/zip",
    "application/gzip",
    "application/x-gzip",
    "application/x-tar",
    "application/x-7z-compressed",
    "application/octet-stream",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
})

_SOFT_ERROR_PATTERNS = (
    re.compile(r"just a moment\.{0,3}", re.IGNORECASE),
    re.compile(r"attention required!\s*\|\s*cloudflare", re.IGNORECASE),
    re.compile(r"verify you are (?:human|a human)", re.IGNORECASE),
    re.compile(r"enable javascript and cookies to continue", re.IGNORECASE),
    re.compile(r"checking (?:your browser|if the site connection is secure)", re.IGNORECASE),
    re.compile(r"ray id:\s*[a-f0-9]{12,}", re.IGNORECASE),
    re.compile(r"\b(?:403 forbidden|401 unauthorized|access denied)\b", re.IGNORECASE),
    re.compile(r"please (?:complete|solve) the captcha", re.IGNORECASE),
)


def is_soft_error_page(text: str) -> bool:
    """Detect HTTP 200 bot-challenge, CAPTCHA, or soft-403 error pages."""
    sample = (text or "").strip()
    if not sample:
        return True
    lower_head = sample[:2000]
    # Short pages matching error/challenge signatures are definitely not real content
    if len(sample) < 2500:
        return any(p.search(lower_head) for p in _SOFT_ERROR_PATTERNS)
    # Larger pages still get flagged if Cloudflare/CAPTCHA gate dominates the opening
    opening = sample[:600]
    return sum(1 for p in _SOFT_ERROR_PATTERNS if p.search(opening)) >= 2


def _is_binary_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return False
    if ct == "application/pdf":
        return False  # Handled explicitly via parse_pdf()
    return ct.startswith(_BINARY_CONTENT_PREFIXES) or ct in _BINARY_CONTENT_TYPES


class _ReadableHTMLParser(HTMLParser):
    """Stdlib block-aware HTML-to-text extractor that preserves headings and paragraphs."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "aside", "form", "iframe", "canvas"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
    _BLOCK_TAGS = frozenset({
        "p", "div", "section", "article", "main", "header",
        "li", "tr", "pre", "blockquote", "br", "hr", "table", "ul", "ol",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._heading_level = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS:
            self._heading_level = int(t[1])
            self._chunks.append("\n\n" + ("#" * self._heading_level) + " ")
        elif t == "li":
            self._chunks.append("\n- ")
        elif t == "br":
            self._chunks.append("\n")
        elif t in self._BLOCK_TAGS:
            self._chunks.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS:
            self._heading_level = 0
            self._chunks.append("\n\n")
        elif t in self._BLOCK_TAGS:
            self._chunks.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", data)
        if cleaned:
            self._chunks.append(cleaned)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        raw = html_lib.unescape(raw)
        # Normalize spaces per line and collapse excessive blank lines
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        text = "\n".join(lines)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def extract_readable_html(raw_html: str) -> str:
    """Convert raw HTML into readable block-structured markdown-like text."""
    if not raw_html:
        return ""
    parser = _ReadableHTMLParser()
    try:
        parser.feed(raw_html)
        parser.close()
        text = parser.get_text()
        if text:
            return text
    except Exception as exc:
        logger.debug(f"Readable HTML parser fallback triggered: {exc}")
    # Minimal safe fallback preserving block breaks
    cleaned = re.sub(r"<(script|style|noscript|svg|nav|footer|aside).*?</\1>", "", raw_html, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"</?(?:p|div|li|br|h[1-6]|tr|section|article|blockquote)[^>]*>", "\n\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


async def _bounded_get_bytes(
    url: str,
    timeout: float,
    *,
    allow_compression: bool = False,
    user_agent: str | None = None,
    extra_headers: dict[str, str] | None = None,
    max_bytes: int | None = None,
) -> tuple[int, dict, bytes]:
    """Perform one SSRF-pinned HTTP GET without implicit redirects or proxies.

    Connects strictly to validated public IP(s) while preserving Host and TLS SNI
    so DNS rebinding cannot redirect outbound traffic to internal/private networks.
    Tries subsequent validated IPs on connect failure (e.g., unreachable IPv6 route).
    Proxy environment variables cannot bypass this transport boundary.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Invalid public URL")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ascii_host = parsed.hostname.encode("idna").decode("ascii")
    formatted_host = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    host_header = f"{formatted_host}:{port}" if port != default_port else formatted_host
    ips = await asyncio.to_thread(resolve_and_validate_public_ips, parsed.hostname, port)

    headers = {
        "Host": host_header,
        "User-Agent": user_agent or _USER_AGENT,
        "Accept-Encoding": "gzip, deflate, identity" if allow_compression else "identity",
    }
    if allow_compression:
        headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf;q=0.8,*/*;q=0.7"
    if extra_headers:
        headers.update(extra_headers)

    last_connect_err: Exception | None = None
    for ip in ips:
        # Defense-in-depth re-check per IP
        if not is_safe_ip_address(ipaddress.ip_address(ip)):
            raise ValueError("Restricted destination")
        target = httpx.URL(url).copy_with(host=ip)
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False, verify=True) as client:
                async with client.stream("GET", target, headers=headers, extensions={"sni_hostname": ascii_host}) as response:
                    if response.status_code != 200:
                        return response.status_code, dict(response.headers), b""
                    encoding = response.headers.get("content-encoding", "identity").lower().strip()
                    if not allow_compression:
                        if encoding not in ("identity", ""):
                            raise ValueError("Compressed downloads are not accepted")
                    elif encoding not in ("identity", "", "gzip", "x-gzip", "deflate"):
                        raise ValueError("Compressed downloads are not accepted")
                    content_type = response.headers.get("content-type", "")
                    if max_bytes is None and _is_binary_content_type(content_type):
                        raise ValueError(f"Unsupported binary content-type: {content_type.split(';', 1)[0]}")
                    limit = max(1, int(max_bytes)) if max_bytes is not None else min(max(settings.WEB_FETCH_MAX_BYTES, 1), 2000000)
                    length = response.headers.get("content-length")
                    if length and length.isdigit() and int(length) > limit:
                        raise ValueError("Download exceeds byte limit")
                    body = bytearray()
                    if allow_compression and encoding in ("gzip", "x-gzip", "deflate"):
                        wbits = (16 + zlib.MAX_WBITS) if encoding in ("gzip", "x-gzip") else zlib.MAX_WBITS
                        decompressor = zlib.decompressobj(wbits)
                        raw_seen = 0
                        async for chunk in response.aiter_raw(chunk_size=8192):
                            raw_seen += len(chunk)
                            if raw_seen > limit:
                                raise ValueError("Download exceeds byte limit")
                            max_out = limit - len(body) + 1
                            try:
                                piece = decompressor.decompress(chunk, max_out)
                            except zlib.error:
                                if encoding == "deflate" and raw_seen == len(chunk) and not body:
                                    decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                                    piece = decompressor.decompress(chunk, max_out)
                                else:
                                    raise ValueError("Invalid compressed response stream")
                            if len(body) + len(piece) > limit or decompressor.unconsumed_tail:
                                raise ValueError("Download exceeds byte limit")
                            body.extend(piece)
                        tail = decompressor.flush()
                        if len(body) + len(tail) > limit:
                            raise ValueError("Download exceeds byte limit")
                        body.extend(tail)
                    else:
                        async for chunk in response.aiter_raw(chunk_size=8192):
                            if len(body) + len(chunk) > limit:
                                raise ValueError("Download exceeds byte limit")
                            body.extend(chunk)
                    return response.status_code, dict(response.headers), bytes(body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_connect_err = exc
            continue
    if last_connect_err is not None:
        raise last_connect_err
    raise ValueError("Restricted destination")


async def _bounded_get(
    url: str,
    timeout: float,
    *,
    allow_compression: bool = False,
    user_agent: str | None = None,
) -> tuple[int, dict, str]:
    """Text wrapper around _bounded_get_bytes preserving backward-compatible signature."""
    status, headers, raw = await _bounded_get_bytes(
        url, timeout, allow_compression=allow_compression, user_agent=user_agent
    )
    return status, headers, raw.decode("utf-8", errors="replace")


# Fetch implementation

_USER_AGENT = "Mozilla/5.0 (compatible; Zauq-Bot/4.5.0)"
_DIRECT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 ZauqBot/4.5.0"
)
_JINA_BASE = "https://r.jina.ai/"


async def _fetch_via_jina(url: str, max_chars: int) -> tuple[str | None, str | None]:
    """Try to fetch readable content via Jina Reader.

    Returns (content, error_reason). Trips circuit breaker on repeated 429/timeout errors.
    """
    if _is_jina_open():
        return None, "jina_circuit_open"
    jina_url = f"{_JINA_BASE}{url}"
    jina_timeout = max(1.0, float(getattr(settings, "WEB_JINA_TIMEOUT_SECONDS", 8.0) or 8.0))
    extra_headers: dict[str, str] = {"Accept": "text/plain,text/markdown;q=0.9,*/*;q=0.8"}
    jina_key = (getattr(settings, "JINA_API_KEY", "") or "").strip()
    if jina_key:
        extra_headers["Authorization"] = f"Bearer {jina_key}"
    try:
        status, _, raw = await _bounded_get_bytes(jina_url, jina_timeout, extra_headers=extra_headers)
        if status == 429 or status >= 500:
            _record_jina_failure()
            return None, f"jina_http_{status}"
        if status == 200:
            body = raw.decode("utf-8", errors="replace").strip()
            if len(body) > 50 and not is_soft_error_page(body):
                _record_jina_success()
                return body[:max_chars], None
            return None, "jina_soft_error"
        return None, f"jina_http_{status}"
    except httpx.TimeoutException:
        _record_jina_failure()
        logger.debug(f"Jina timed out for '{url}'")
        return None, "jina_timeout"
    except Exception as exc:
        logger.debug(f"Jina failed for '{url}': {exc}")
        return None, str(exc)


async def _fetch_direct(url: str, max_chars: int) -> tuple[str | None, str, str]:
    """
    SSRF-safe direct HTTP fetch with manual redirect tracking,
    block-aware HTML extraction, and PDF parsing support.

    Returns (text_or_none, method, content_type).
    """
    current_url = url
    try:
        for _ in range(4):  # max 3 redirects + final 200, each re-validated asynchronously
            if not await is_safe_public_url_async(current_url):
                logger.warning(f"Direct fetch blocked SSRF redirect to '{current_url}'")
                return None, "blocked", ""
            status, response_headers, raw = await _bounded_get_bytes(
                current_url,
                8.0,
                allow_compression=True,
                user_agent=_DIRECT_USER_AGENT,
            )
            if status in (301, 302, 303, 307, 308):
                location = response_headers.get("location")
                if location:
                    current_url = urllib.parse.urljoin(current_url, location)
                    continue
                break
            if status == 200:
                ct = (response_headers.get("content-type", "") or "").split(";", 1)[0].strip().lower()
                if ct == "application/pdf" or current_url.lower().split("?", 1)[0].endswith(".pdf"):
                    from backend.parsers.file_parser import parse_pdf
                    pdf_text = await asyncio.to_thread(parse_pdf, raw)
                    if pdf_text and not pdf_text.startswith("[PDF"):
                        return pdf_text[:max_chars], "pdf", ct or "application/pdf"
                    return None, "pdf", ct or "application/pdf"
                body = raw.decode("utf-8", errors="replace")
                if ct in ("text/plain", "text/markdown", "application/json"):
                    text = body.strip()
                else:
                    text = extract_readable_html(body)
                if not text or is_soft_error_page(text):
                    return None, "direct", ct
                return text[:max_chars], "direct", ct
            break
    except Exception as exc:
        logger.debug(f"Direct fetch failed for '{url}': {exc}")
    return None, "direct", ""


async def fetch_url(
    url: str,
    max_chars: int = 8000,
) -> FetchResult:
    """
    Fetch readable text from a public URL.

    Pipeline:
      1. Async SSRF check
      2. In-process URL fetch cache
      3. Native arXiv Atom fast-path (for arxiv.org/abs|pdf|html URLs)
      4. Jina Reader (with optional API key + circuit breaker + soft-error check)
      5. Safe direct HTTP fallback (block-aware HTML + PDF parsing)

    Always returns a FetchResult — never raises.
    Uses a semaphore to cap parallel fetch concurrency.
    """
    url = (url or "").strip()
    max_chars = max(100, min(int(max_chars), 40000))

    if not (url.startswith("http://") or url.startswith("https://")):
        return FetchResult(url=url, success=False, error="Invalid scheme (must be http/https)", method="blocked")

    if not await is_safe_public_url_async(url):
        logger.warning(f"Fetcher blocked SSRF attempt: '{url}'")
        return FetchResult(url=url, success=False, error="URL resolves to private/restricted address", method="blocked")

    cache_ttl = max(0, int(getattr(settings, "WEB_FETCH_CACHE_TTL_SECONDS", 900)))
    cache_key = fetch_cache.make_url_key(url)
    cached = fetch_cache.get(cache_key, ttl=cache_ttl) if cache_ttl > 0 else None
    if isinstance(cached, FetchResult):
        if cached.success:
            return FetchResult(
                url=url,
                success=True,
                content=cached.content[:max_chars],
                method=cached.method,
                content_type=cached.content_type,
                from_cache=True,
            )
    neg_cached = _neg_fetch_cache.get(cache_key, ttl=_NEGATIVE_CACHE_TTL_SECONDS)
    if isinstance(neg_cached, FetchResult):
        return FetchResult(
            url=url,
            success=False,
            error=neg_cached.error,
            method=neg_cached.method,
            from_cache=True,
        )

    sem = _get_semaphore()
    cache_fetch_cap = max(max_chars, 30000)
    parsed_host = (urllib.parse.urlsplit(url).hostname or "").lower()
    async with sem:
        # Fast-path for genuine arXiv paper URLs (hostname check prevents substring hijack)
        if parsed_host in ("arxiv.org", "www.arxiv.org", "export.arxiv.org") and getattr(settings, "SEARCH_ENABLE_NATIVE_ARXIV", True):
            from backend.search.providers.arxiv import arxiv_provider, extract_arxiv_id
            if extract_arxiv_id(url):
                paper_md = await arxiv_provider.fetch_paper_markdown(url)
                if paper_md:
                    res = FetchResult(url=url, success=True, content=paper_md[:max_chars], method="arxiv", content_type="text/markdown")
                    if cache_ttl > 0:
                        fetch_cache.set(cache_key, FetchResult(url=url, success=True, content=paper_md, method="arxiv", content_type="text/markdown"))
                    return res

        # Try Jina first (if circuit breaker closed); fetch up to cache_fetch_cap so quick fetches don't poison deep research cache
        jina_text, _jina_err = await _fetch_via_jina(url, cache_fetch_cap)
        if jina_text:
            full_res = FetchResult(url=url, success=True, content=jina_text, method="jina", content_type="text/markdown")
            if cache_ttl > 0:
                fetch_cache.set(cache_key, full_res)
            return FetchResult(url=url, success=True, content=jina_text[:max_chars], method="jina", content_type="text/markdown")

        # Fallback: direct HTTP (HTML / PDF)
        direct_text, method, ct = await _fetch_direct(url, cache_fetch_cap)
        if direct_text:
            full_res = FetchResult(url=url, success=True, content=direct_text, method=method, content_type=ct)
            if cache_ttl > 0:
                fetch_cache.set(cache_key, full_res)
            return FetchResult(url=url, success=True, content=direct_text[:max_chars], method=method, content_type=ct)

    fail_res = FetchResult(url=url, success=False, error="All fetch methods failed", method=method)
    _neg_fetch_cache.set(cache_key, fail_res)
    return fail_res


async def fetch_urls_parallel(
    urls: list[str],
    max_chars_per_page: int = 8000,
    max_pages: int | None = None,
) -> list[FetchResult]:
    """
    Fetch multiple URLs concurrently (bounded by the shared semaphore).
    """
    limit = max_pages if max_pages is not None else settings.WEB_FETCH_MAX_PAGES
    targets = urls[:limit]
    tasks = [fetch_url(u, max_chars=max_chars_per_page) for u in targets]
    return list(await asyncio.gather(*tasks, return_exceptions=False))
