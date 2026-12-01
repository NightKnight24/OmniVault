import ipaddress
import re
import socket
import urllib.parse
from typing import Optional, Set

import httpx

ALLOWED_COVER_HOSTS: Set[str] = {
    "cdn.thegamesdb.net",
    "thegamesdb.net",
    "upload.wikimedia.org",
    "raw.githubusercontent.com",
    "images.igdb.com",
    "media.rawg.io",
    "cdn.cloudflare.steamstatic.com",
    "shared.akamai.steamstatic.com",
}

_METADATA_HOSTS: Set[str] = {
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata.goog",
    "fd00:ec2::254",
}

_MAGNET_RE = re.compile(r"^magnet:\?[^\x00-\x1f\x7f<>\"']+$", re.IGNORECASE)


def _strip_brackets(host: str) -> str:
    h = host.strip()
    if h.startswith("[") and h.endswith("]"):
        return h[1:-1]
    return h


def _check_ip_safety(ip_obj: ipaddress._BaseAddress, bare_host: str, *, allow_loopback: bool) -> None:
    if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_reserved:
        raise ValueError(f"Blocked non-routable IP address '{bare_host}'.")
    if not allow_loopback and (ip_obj.is_loopback or ip_obj.is_private):
        raise ValueError(f"Blocked loopback or private IP address '{bare_host}'.")


def validate_url(
    url: str,
    *,
    allow_magnet: bool = False,
    allow_loopback: bool = False,
    allowed_hosts: Optional[Set[str]] = None,
    resolve_dns: bool = False,
) -> str:
    """
    Validates external/provider/mirror URLs to prevent SSRF and dangerous URI schemes.
    When resolve_dns=True, resolves hostnames via DNS and blocks private/loopback/metadata IPs.
    Returns the normalized/trimmed URL string or raises ValueError.
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("URL cannot be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("URL contains invalid control characters.")

    low = raw.lower()
    if low.startswith("magnet:"):
        if not allow_magnet:
            raise ValueError("Magnet URIs are not allowed in this field.")
        if not _MAGNET_RE.match(raw):
            raise ValueError("Invalid magnet URI format.")
        return raw

    parsed = urllib.parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme '{scheme or 'none'}'. Only http:// and https:// are allowed.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("URL must include a valid hostname.")

    bare_host = _strip_brackets(hostname)
    if bare_host in _METADATA_HOSTS:
        raise ValueError("Blocked access to cloud metadata host.")

    if allowed_hosts is not None:
        normalized_allow = {h.lower().lstrip(".") for h in allowed_hosts if h}
        if not any(bare_host == h or bare_host.endswith(f".{h}") for h in normalized_allow):
            raise ValueError(f"Host '{bare_host}' is not in the allowed host list.")

    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(bare_host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        _check_ip_safety(ip_obj, bare_host, allow_loopback=allow_loopback)
    else:
        if not allow_loopback:
            if bare_host == "localhost" or bare_host.endswith(".localhost") or bare_host.endswith(".local") or bare_host.endswith(".internal"):
                raise ValueError(f"Blocked local/internal hostname '{bare_host}'.")
        else:
            if bare_host.endswith(".internal"):
                raise ValueError(f"Blocked internal metadata hostname '{bare_host}'.")

        if resolve_dns:
            try:
                infos = socket.getaddrinfo(bare_host, None)
                for _fam, _type, _proto, _canon, sockaddr in infos:
                    resolved_ip = sockaddr[0].split("%")[0]
                    try:
                        resolved_obj = ipaddress.ip_address(resolved_ip)
                    except ValueError:
                        continue
                    _check_ip_safety(resolved_obj, bare_host, allow_loopback=allow_loopback)
            except socket.gaierror:
                pass

    return raw


def make_ssrf_redirect_hook(allow_loopback: bool = False):
    """Creates an async httpx response hook that validates every HTTP redirect target against SSRF."""

    async def _validate_redirect(response: httpx.Response) -> None:
        if response.is_redirect:
            location = response.headers.get("location")
            if location:
                target = urllib.parse.urljoin(str(response.url), location.strip())
                validate_url(target, allow_loopback=allow_loopback, resolve_dns=True)

    return _validate_redirect
