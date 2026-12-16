"""URL validation and the SSRF guard for the paste-a-URL importer.

A pasted URL is untrusted input, so we resolve it ourselves, check every
address it points at, and pin the connection to addresses we have already
approved. Anything that is not a plain public global address (loopback,
RFC1918, link-local / cloud metadata, multicast, reserved, NAT64, SIIT, or
unspecified, in both families) is rejected before a socket is opened.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urljoin, urlparse

MAX_REDIRECTS = 5
DNS_TIMEOUT_S = 5.0

_DEFAULT_PORTS = {80, 443, 8000, 8080, 8443}
_BLOCKED_V6_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),     # NAT64 well-known prefix
    ipaddress.ip_network("64:ff9b:1::/48"),   # NAT64 local-use prefix
    ipaddress.ip_network("::ffff:0:0/96"),    # SIIT IPv4-translated
    ipaddress.ip_network("::/96"),            # deprecated IPv4-compatible IPv6
)


def _allowed_ports() -> set[int]:
    raw = os.environ.get("IMPORTER_ALLOWED_PORTS", "").strip()
    if not raw:
        return _DEFAULT_PORTS
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out or _DEFAULT_PORTS


class Reject(Exception):
    """The URL is not something we will fetch. `reason` is safe to show a user."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _bare(ip: str) -> ipaddress._BaseAddress:
    """Unwrap IPv4-mapped IPv6 (::ffff:1.2.3.4) down to the real address."""
    addr = ipaddress.ip_address(ip)
    while addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr


def _usable(ip) -> bool:
    try:
        addr = _bare(str(ip))
    except ValueError:
        return False
    if not addr.is_global:
        return False
    if (
        addr.is_multicast
        or addr.is_reserved
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
    ):
        return False
    if addr.version == 6 and any(addr in net for net in _BLOCKED_V6_NETS):
        return False
    return True


def parse(url: str) -> str:
    """Return the hostname, having rejected schemes/hosts/ports we will not follow."""
    u = urlparse(url)
    scheme = (u.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise Reject(f"only http and https links are supported, got “{u.scheme or 'nothing'}”")
    if not u.hostname:
        raise Reject("that link has no host to fetch")
    if u.username is not None or u.password is not None or "@" in (u.netloc or ""):
        raise Reject("links with a username or password in them are not supported")
    try:
        port = u.port
    except ValueError:
        raise Reject("that link has an invalid port")
    if port is not None and port not in _allowed_ports():
        raise Reject(f"port {port} is not allowed for URL imports")
    return u.hostname


def _check_infos(hostname: str, infos) -> list[str]:
    ips = sorted({_bare(str(i[4][0])) for i in infos}, key=str)
    if not ips:
        raise Reject(f"could not look up {hostname}")
    for ip in ips:
        if not _usable(ip):
            raise Reject(f"{hostname} points at an address we won't reach")
    return [str(ip) for ip in ips]


def resolve(hostname: str) -> list[str]:
    """Every global IP the host points at. Raises Reject if any are off-limits."""
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise Reject(f"could not look up {hostname}") from e
    return _check_infos(hostname, infos)


async def resolve_async(hostname: str) -> list[str]:
    """Non-blocking version of resolve() for async handlers."""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM),
            timeout=DNS_TIMEOUT_S,
        )
    except (socket.gaierror, TimeoutError, asyncio.TimeoutError) as e:
        raise Reject(f"could not look up {hostname}") from e
    return _check_infos(hostname, infos)


def validate(url: str) -> str:
    """scheme + host + a full resolve, so a bad link fails fast with a real reason."""
    host = parse(url)
    resolve(host)
    return host


async def validate_async(url: str) -> str:
    """Async scheme + host + non-blocking resolve."""
    host = parse(url)
    await resolve_async(host)
    return host


class PinnedResolver:
    """An aiohttp resolver that only ever yields addresses we have approved.

    It re-checks on every resolve (including after each redirect hop), which is
    what stops a DNS-rebinding trick where the first lookup is clean and the
    connection's re-lookup comes back on a different address.
    """

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[dict]:
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, None, family=family, type=socket.SOCK_STREAM),
                timeout=DNS_TIMEOUT_S,
            )
        except (socket.gaierror, TimeoutError, asyncio.TimeoutError) as e:
            raise Reject(f"could not look up {host}") from e
        out: list[dict] = []
        seen: set[str] = set()
        for fam, _, proto, _, sa in infos:
            ip = sa[0]
            if not _usable(ip):
                raise Reject(f"{host} points at an address we won't reach")
            if ip in seen:
                continue
            seen.add(ip)
            out.append({
                "hostname": host,
                "host": ip,
                "port": port,
                "family": fam,
                "proto": proto,
                "flags": socket.AI_NUMERICHOST,
            })
        if not out:
            raise Reject(f"{host} points at an address we won't reach")
        return out

    async def close(self) -> None:
        return None


def follow(current: str, location: str) -> str:
    """Resolve a relative redirect target and block HTTPS -> HTTP downgrades."""
    target = urljoin(current, location)
    cur_scheme = (urlparse(current).scheme or "").lower()
    tgt_scheme = (urlparse(target).scheme or "").lower()
    if cur_scheme == "https" and tgt_scheme == "http":
        raise Reject("a redirect tried to downgrade from https to http")
    return target
