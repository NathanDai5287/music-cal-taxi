"""Parse an HTML directory listing down to its audio links.

We keep this shallow on purpose: one page in, a flat set of same-origin audio
links out. No recursion, no following the whole site. Every link we hand back
is validated by the caller against the SSRF guard.
"""
from __future__ import annotations

import os
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from organize import AUDIO_EXT

MAX_LISTING_BYTES = 2 * 1024**2          # a directory page is small
MAX_LISTING_LINKS = 500


class ListingError(ValueError):
    pass


def _origin(u) -> tuple[str, str, int]:
    scheme = (u.scheme or "").lower()
    host = (u.hostname or "").lower().rstrip(".")
    try:
        port = u.port
    except ValueError:
        port = -1
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def extract(base_url: str, html: str) -> list[str]:
    """Every audio file link on the page, deduped, same-origin only."""
    if len(html.encode("utf-8", "ignore")) > MAX_LISTING_BYTES:
        raise ListingError("that page is too large to read as a listing")
    base = urlparse(base_url)
    base_origin = _origin(base)
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    links: list[str] = []
    for a in soup.find_all("a", href=True):
        url = urljoin(base_url, a["href"])
        u = urlparse(url)
        if _origin(u) != base_origin:
            continue
        ext = os.path.splitext(u.path)[1].lower()
        if ext not in AUDIO_EXT:
            continue
        key = u.path + ("?" + u.query if u.query else "")
        if key in seen:
            continue
        seen.add(key)
        links.append(url)
        if len(links) >= MAX_LISTING_LINKS:
            break
    return links
