"""URL validation and the SSRF guard for the paste-a-URL importer.

A pasted URL is untrusted input, so we resolve it ourselves, check every
address it points at, and pin the connection to addresses we have already
approved. The gate is `ipaddress.is_global`: it is False for loopback,
RFC1918, link-local (which is what the cloud metadata service lives on),
multicast, and the reserved/unspecified ranges, in both families. Anything
that is not a plain global address is dropped before we open a socket.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

MAX_REDIRECTS = 5


class Reject(Exception):
    """The URL is not something we will fetch. `reason` is safe to show a user."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _bare(ip: str) -> ipaddress._BaseAddress:
    """Unwrap IPv4-mapped IPv6 (::ffff:1.2.3.4) down to the real address."""
    ip = ipaddress.ip_address(ip)
    while ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def _usable(ip) -> bool:
    return _bare(str(ip)).is_global


def parse(url: str) -> str:
    """Return the hostname, having rejected schemes/hosts we will not follow."""
    u = urlparse(url)
    if u.scheme not in ("http", "https"):
        raise Reject(f"only http and https links are supported, got “{u.scheme or 'nothing'}”")
    if not u.hostname:
        raise Reject("that link has no host to fetch")
    if u.username or u.password:
        raise Reject("links with a username or password in them are not supported")
    return u.hostname


def resolve(hostname: str) -> list[str]:
    """Every global IP the host points at. Raises Reject if any are off-limits."""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as e:
        raise Reject(f"could not look up {hostname}") from e
    ips = sorted({_bare(str(i[4][0])) for i in infos})
    for ip in ips:
        if not _usable(ip):
            raise Reject(f"{hostname} points at an address we won't reach")
    if not ips:
        raise Reject(f"could not look up {hostname}")
    return [str(ip) for ip in ips]


def validate(url: str) -> str:
    """scheme + host + a full resolve, so a bad link fails fast with a real reason."""
    host = parse(url)
    resolve(host)
    return host


class PinnedResolver:
    """An aiohttp resolver that only ever yields addresses we have approved.

    It re-checks on every resolve (including after each redirect hop), which is
    what stops a DNS-rebinding trick where the first lookup is clean and the
    connection's re-lookup comes back on a different address.
    """

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[dict]:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, None)
        out: list[dict] = []
        for _, _, _, _, sa in infos:
            ip = sa[0]
            if _usable(ip):
                out.append({"host": ip, "port": port})
        if not out:
            raise Reject(f"{host} points at an address we won't reach")
        return out

    async def close(self) -> None:
        return None


def follow(current: str, location: str) -> str:
    """Resolve a relative redirect target against the URL we came from."""
    return urljoin(current, location)
