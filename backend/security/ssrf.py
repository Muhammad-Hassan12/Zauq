"""Authoritative SSRF Defense and URL Validation for Zauq v4.

Defends against Server-Side Request Forgery across:
- web.fetch (direct fetch and redirect chains)
- Autonomous research roamers
- MCP HTTP client connections
"""

from __future__ import annotations
import asyncio
import ipaddress
import logging
import socket
import urllib.parse
from typing import List, Set

logger = logging.getLogger("zauq.security.ssrf")

# Cloud metadata and loopback hostnames
_BLOCKED_HOSTNAMES: Set[str] = frozenset({
    "localhost",
    "metadata.google.internal",
    "metadata.internal",
    "instance-data",
    "169.254.169.254",
    "metadata.nic.internal",
})

# Specific IP networks that must never be targeted by public web fetching
_ADDITIONAL_BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),         # Current network (only valid as source)
    ipaddress.ip_network("100.64.0.0/10"),     # Shared address space / CGNAT (RFC 6598)
    ipaddress.ip_network("198.18.0.0/15"),     # Benchmark testing (RFC 2544)
    ipaddress.ip_network("240.0.0.0/4"),       # Reserved for future use (Class E)
    ipaddress.ip_network("fc00::/7"),          # IPv6 Unique Local Addresses (ULA)
    ipaddress.ip_network("fe80::/10"),         # IPv6 Link-Local
]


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
    ):
        return False

    # Check additional reserved / private ranges
    for net in _ADDITIONAL_BLOCKED_NETWORKS:
        try:
            if ip in net:
                return False
        except TypeError:
            # IPv4 vs IPv6 network mismatch
            continue

    return True


def is_safe_public_url(url: str) -> bool:
    """Validates that a URL:
    - Uses http or https scheme
    - Does not resolve to private, loopback, link-local, or cloud metadata endpoints
    - Is safe for outbound fetching from the backend server
    """
    if not url or not isinstance(url, str):
        return False

    try:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False

        hostname = parsed.hostname
        if not hostname:
            return False

        hostname_lower = hostname.lower().strip("[]")
        if hostname_lower in _BLOCKED_HOSTNAMES:
            return False

        # Fast-path: direct IP address check
        try:
            direct_ip = ipaddress.ip_address(hostname_lower)
            return is_safe_ip_address(direct_ip)
        except ValueError:
            pass

        # DNS resolution check
        addr_info = socket.getaddrinfo(hostname, None)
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
    hostname_lower = (hostname or "").lower().strip("[]")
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

    addr_info = socket.getaddrinfo(hostname, port, 0, socket.SOCK_STREAM)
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
    """Validate syntax, HTTPS scheme, no credentials, and strip common API suffixes."""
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

    path = (parsed.path or "").rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1/models", "/v1", "/health"):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break

    host = parsed.hostname.lower()
    netloc = f"{host}:{parsed.port}" if parsed.port and parsed.port != 443 else host
    normalized = urllib.parse.urlunsplit(("https", netloc, path, "", "")).rstrip("/")
    return True, normalized, ""


def _check_tier3_host_allowlist(hostname: str) -> tuple[bool, str]:
    from backend.config import settings
    raw_allow = (getattr(settings, "TIER3_ALLOWED_HOSTS", "") or "").strip()
    if not raw_allow:
        return True, ""
    allowed = [h.strip().lower().lstrip(".") for h in raw_allow.split(",") if h.strip()]
    if not allowed:
        return True, ""
    host = hostname.lower().strip("[]")
    if any(host == suffix or host.endswith("." + suffix) for suffix in allowed):
        return True, ""
    return False, f"Host '{host}' is not in TIER3_ALLOWED_HOSTS ({', '.join(allowed)})."


def validate_tier3_endpoint_url(url: str) -> tuple[bool, str, str]:
    """Validate a dynamic Tier-3 worker URL (HTTPS, optional allowlist, public-only IPs)."""
    ok, normalized, err = _normalize_tier3_base_url(url)
    if not ok:
        return False, "", err
    parsed = urllib.parse.urlsplit(normalized)
    host_ok, host_err = _check_tier3_host_allowlist(parsed.hostname or "")
    if not host_ok:
        return False, "", host_err
    port = parsed.port or 443
    try:
        resolve_and_validate_public_ips(parsed.hostname or "", port)
    except Exception:
        return False, "", "Tier-3 endpoint URL must resolve strictly to public internet IP addresses."
    return True, normalized, ""


async def validate_tier3_endpoint_url_async(url: str) -> tuple[bool, str, str]:
    """Non-blocking wrapper around validate_tier3_endpoint_url."""
    return await asyncio.to_thread(validate_tier3_endpoint_url, url)


def validate_mcp_endpoint_url(url: str, allow_operator_private: bool = True) -> tuple[bool, str]:
    """Validate MCP streamable_http server URL.

    Operator configuration (mcp_servers.json) can point to private service URLs
    within the Docker network (e.g. http://my-mcp:8080).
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

        if not allow_operator_private:
            if not is_safe_public_url(url):
                return False, "Target URL resolves to private or restricted network address."

        return True, ""
    except Exception as e:
        return False, f"Malformed URL: {e}"
