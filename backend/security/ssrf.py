"""Authoritative SSRF Defense and URL Validation for Zauq v4.

Defends against Server-Side Request Forgery across:
- web.fetch (direct fetch and redirect chains)
- Autonomous research roamers
- Tier-3 remote worker tunnels
- MCP HTTP client connections
"""

from __future__ import annotations
import asyncio
import ipaddress
import logging
import socket
import time
import urllib.parse
from typing import List, Set

logger = logging.getLogger("zauq.security.ssrf")

# Cloud metadata hostnames (always blocked even in operator private MCP mode)
_METADATA_HOSTNAMES: Set[str] = frozenset({
    "metadata.google.internal",
    "metadata.internal",
    "instance-data",
    "169.254.169.254",
    "metadata.nic.internal",
})

# Cloud metadata and loopback hostnames
_BLOCKED_HOSTNAMES: Set[str] = _METADATA_HOSTNAMES | frozenset({
    "localhost",
})

# Specific IP networks that must never be targeted by public web fetching
_ADDITIONAL_BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),         # Current network (only valid as source)
    ipaddress.ip_network("100.64.0.0/10"),     # Shared address space / CGNAT (RFC 6598)
    ipaddress.ip_network("198.18.0.0/15"),     # Benchmark testing (RFC 2544)
    ipaddress.ip_network("240.0.0.0/4"),       # Reserved for future use (Class E)
    ipaddress.ip_network("fc00::/7"),          # IPv6 Unique Local Addresses (ULA)
    ipaddress.ip_network("fe80::/10"),         # IPv6 Link-Local
    ipaddress.ip_network("fec0::/10"),         # Deprecated IPv6 Site-Local
]

_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")

# Short-TTL bounded cache of validated public IPs for Tier-3 DNS-rebinding pinning
_TIER3_IP_CACHE_TTL_SECONDS = 60.0
_TIER3_IP_CACHE_MAX_ENTRIES = 128
_TIER3_VALIDATED_IPS: dict[str, tuple[float, list[str]]] = {}


def _cache_tier3_ips(normalized_url: str, ips: list[str]) -> None:
    now = time.monotonic()
    if len(_TIER3_VALIDATED_IPS) >= _TIER3_IP_CACHE_MAX_ENTRIES:
        expired = [k for k, (ts, _) in _TIER3_VALIDATED_IPS.items() if now - ts >= _TIER3_IP_CACHE_TTL_SECONDS]
        for k in expired:
            _TIER3_VALIDATED_IPS.pop(k, None)
        if len(_TIER3_VALIDATED_IPS) >= _TIER3_IP_CACHE_MAX_ENTRIES:
            oldest = min(_TIER3_VALIDATED_IPS, key=lambda k: _TIER3_VALIDATED_IPS[k][0])
            _TIER3_VALIDATED_IPS.pop(oldest, None)
    _TIER3_VALIDATED_IPS[normalized_url.rstrip("/")] = (now, list(ips))


def get_validated_tier3_ips(normalized_url: str) -> list[str]:
    """Return pinned validated public IP list for a Tier-3 URL if cached and fresh."""
    entry = _TIER3_VALIDATED_IPS.get((normalized_url or "").rstrip("/"))
    if not entry:
        return []
    ts, ips = entry
    if time.monotonic() - ts >= _TIER3_IP_CACHE_TTL_SECONDS:
        _TIER3_VALIDATED_IPS.pop((normalized_url or "").rstrip("/"), None)
        return []
    return list(ips)


def is_safe_ip_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Check if an IP address belongs to public routable internet space."""
    # Handle IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
    ):
        return False

    # Check additional reserved / private ranges
    for net in _ADDITIONAL_BLOCKED_NETWORKS:
        try:
            if ip in net:
                return False
        except TypeError:
            continue

    return True


def is_safe_public_url(url: str) -> bool:
    """Validates that a URL:
    - Uses http or https scheme
    - Contains no embedded credentials
    - Does not resolve to private, loopback, link-local, or cloud metadata endpoints
    - Is safe for outbound fetching from the backend server
    """
    if not url or not isinstance(url, str):
        return False

    try:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.username or parsed.password:
            return False

        hostname = parsed.hostname
        if not hostname:
            return False

        hostname_lower = hostname.lower().strip("[]").rstrip(".")
        if not hostname_lower or hostname_lower in _BLOCKED_HOSTNAMES:
            return False

        # Fast-path: direct IP address check
        try:
            direct_ip = ipaddress.ip_address(hostname_lower)
            return is_safe_ip_address(direct_ip)
        except ValueError:
            pass

        # DNS resolution check
        addr_info = socket.getaddrinfo(hostname_lower, None)
        if not addr_info:
            return False

        for _family, _type, _proto, _canon, sockaddr in addr_info:
            ip_str = sockaddr[0]
            ip = ipaddress.ip_address(ip_str)
            if not is_safe_ip_address(ip):
                return False

        return True
    except Exception as exc:
        logger.debug(f"SSRF validation rejected '{url}': {exc}")
        return False


def resolve_and_validate_public_ips(hostname: str, port: int) -> List[str]:
    """Resolve hostname synchronously and ensure every returned IP is public."""
    hostname_lower = (hostname or "").lower().strip("[]").rstrip(".")
    if not hostname_lower or hostname_lower in _BLOCKED_HOSTNAMES:
        raise ValueError("Restricted destination")
    try:
        direct_ip = ipaddress.ip_address(hostname_lower)
        if not is_safe_ip_address(direct_ip):
            raise ValueError("Restricted destination")
        return [str(direct_ip)]
    except ValueError as exc:
        if str(exc) == "Restricted destination":
            raise

    addr_info = socket.getaddrinfo(hostname_lower, port, 0, socket.SOCK_STREAM)
    ips: List[str] = []
    seen: Set[str] = set()
    for _family, _type, _proto, _canon, sockaddr in addr_info:
        ip_str = sockaddr[0]
        if not is_safe_ip_address(ipaddress.ip_address(ip_str)):
            raise ValueError("Restricted destination")
        if ip_str not in seen:
            seen.add(ip_str)
            ips.append(ip_str)
    if not ips:
        raise ValueError("Restricted destination")
    return ips


async def is_safe_public_url_async(url: str) -> bool:
    """Async wrapper for SSRF validation so DNS resolution never blocks the event loop."""
    return await asyncio.to_thread(is_safe_public_url, url)


def _normalize_tier3_base_url(url: str) -> tuple[bool, str, str]:
    """Validate syntax, HTTPS scheme, no credentials, valid port, and strip common API suffixes."""
    if not url or not isinstance(url, str):
        return False, "", "Endpoint URL cannot be empty."
    raw = url.strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception as exc:
        return False, "", f"Malformed URL: {exc}"
    if parsed.scheme.lower() != "https":
        return False, "", "Tier-3 tunnel URL must use https:// (plaintext http:// is not permitted)."
    if not parsed.hostname:
        return False, "", "Invalid URL: missing hostname."
    if parsed.username or parsed.password:
        return False, "", "Embedded credentials are not permitted in Tier-3 endpoint URLs."
    if parsed.query or parsed.fragment:
        return False, "", "Query parameters and fragments are not permitted in Tier-3 base URLs."

    try:
        port = parsed.port
    except ValueError:
        return False, "", "Invalid port in Tier-3 URL."

    path = (parsed.path or "").rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1/models", "/v1", "/health"):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break

    host = parsed.hostname.lower().strip("[]").rstrip(".")
    formatted_host = f"[{host}]" if ":" in host else host
    netloc = f"{formatted_host}:{port}" if port and port != 443 else formatted_host
    normalized = urllib.parse.urlunsplit(("https", netloc, path, "", "")).rstrip("/")
    return True, normalized, ""


def _check_tier3_host_allowlist(hostname: str) -> tuple[bool, str]:
    from backend.config import settings
    raw_allow = (getattr(settings, "TIER3_ALLOWED_HOSTS", "") or "").strip()
    if not raw_allow:
        return True, ""
    allowed = [h.strip().lower().lstrip(".").rstrip(".") for h in raw_allow.split(",") if h.strip()]
    if not allowed:
        return True, ""
    host = hostname.lower().strip("[]").rstrip(".")
    if any(host == suffix or host.endswith("." + suffix) for suffix in allowed):
        return True, ""
    return False, f"Host '{host}' is not in TIER3_ALLOWED_HOSTS ({', '.join(allowed)})."


def validate_tier3_endpoint_url(url: str) -> tuple[bool, str, str]:
    """Validate a dynamic Tier-3 worker URL (HTTPS, optional allowlist, public-only IPs)."""
    ok, normalized, err = _normalize_tier3_base_url(url)
    if not ok:
        return False, "", err
    parsed = urllib.parse.urlsplit(normalized)
    host = (parsed.hostname or "").lower().strip("[]").rstrip(".")
    host_ok, host_err = _check_tier3_host_allowlist(host)
    if not host_ok:
        return False, "", host_err
    try:
        port = parsed.port or 443
    except ValueError:
        return False, "", "Invalid port in Tier-3 URL."
    try:
        ips = resolve_and_validate_public_ips(host, port)
        _cache_tier3_ips(normalized, ips)
    except Exception:
        return False, "", "Tier-3 endpoint URL must resolve strictly to public internet IP addresses."
    return True, normalized, ""


async def validate_tier3_endpoint_url_async(url: str) -> tuple[bool, str, str]:
    """Non-blocking wrapper around validate_tier3_endpoint_url."""
    return await asyncio.to_thread(validate_tier3_endpoint_url, url)


def validate_mcp_endpoint_url(url: str, allow_operator_private: bool = True) -> tuple[bool, str]:
    """Validate MCP streamable_http server URL.

    Operator configuration (mcp_servers.json) can point to private service URLs
    within the Docker network (e.g. http://my-mcp:8080), while always blocking
    cloud metadata and link-local 169.254.0.0/16 addresses.
    Non-operator/user input is strictly rejected if not a safe public URL.
    """
    if not url or not isinstance(url, str):
        return False, "URL cannot be empty."

    try:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False, f"Invalid scheme '{parsed.scheme}'. MCP server URL must be http or https."

        if not parsed.hostname:
            return False, "Invalid URL: missing hostname."

        hostname_lower = parsed.hostname.lower().strip("[]").rstrip(".")
        if hostname_lower in _METADATA_HOSTNAMES:
            return False, "Cloud metadata endpoints are blocked for MCP connections."

        try:
            direct_ip = ipaddress.ip_address(hostname_lower)
            check_ip = direct_ip.ipv4_mapped if (isinstance(direct_ip, ipaddress.IPv6Address) and direct_ip.ipv4_mapped) else direct_ip
            if isinstance(check_ip, ipaddress.IPv4Address) and check_ip in _LINK_LOCAL_V4:
                return False, "Link-local metadata addresses are blocked for MCP connections."
        except ValueError:
            pass

        if not allow_operator_private:
            if not is_safe_public_url(url):
                return False, "Target URL resolves to private or restricted network address."

        return True, ""
    except Exception as e:
        return False, f"Malformed URL: {e}"
