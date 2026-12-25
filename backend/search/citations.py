"""URL canonicalization and research citation validation."""
from __future__ import annotations
import re
import urllib.parse

_TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "dclid", "msclkid", "ref", "ref_src",
    "mc_cid", "mc_eid", "igsh", "si", "feature", "spm",
})


def canonicalize_url(url: str) -> str:
    """Normalize a URL for deduplication and citation matching."""
    if not url or not isinstance(url, str):
        return ""
    raw = url.strip().rstrip(".,;:!?")
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return raw
        host = parsed.hostname.lower()
        if host.startswith("www."):
            host = host[4:]
        port = parsed.port
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        host_fmt = f"[{host}]" if ":" in host else host
        netloc = f"{host_fmt}:{port}" if (port and port != default_port) else host_fmt
        path = parsed.path or "/"
        if path != "/":
            path = path.rstrip("/")
        # arXiv PDF/HTML/ABS normalization for deduping identical papers
        if host == "arxiv.org":
            m = re.match(r"^/(?:abs|pdf|html)/([^/?#]+?)(?:\.pdf)?$", path, re.IGNORECASE)
            if m:
                path = f"/abs/{re.sub(r'v\d+$', '', m.group(1))}"
        kept_params = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
            if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
        ]
        kept_params.sort()
        query = urllib.parse.urlencode(kept_params, doseq=True)
        # Always normalize http/https to https for comparison
        return urllib.parse.urlunsplit(("https", netloc, path, query, ""))
    except Exception:
        return raw


def validate_citations(answer: str, source_urls: set[str]) -> str:
    """Allow research citations only to retrieved source URLs (canonicalized)."""
    canonical_allowed = {canonicalize_url(u) for u in source_urls if u}
    raw_allowed = {u.strip() for u in source_urls if u}

    def replace(match: re.Match[str]) -> str:
        title, url = match.groups()
        if url in raw_allowed or canonicalize_url(url) in canonical_allowed:
            return match.group(0)
        return f"{title} (unverified source omitted)"

    # Keep code examples intact; their URLs are examples, not research citations.
    # Supports balanced single-level parentheses (e.g. Wikipedia URLs).
    parts = re.split(r"(```[\s\S]*?```)", answer)
    return "".join(
        part if part.startswith("```")
        else re.sub(r"\[([^\]\n]+)\]\((https?://(?:[^\s()]|\([^\s()]*\))+)\)", replace, part)
        for part in parts
    )
