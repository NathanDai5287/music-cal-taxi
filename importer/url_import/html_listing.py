"""Parse an HTML directory listing down to its audio links.

We keep this shallow on purpose: one page in, a flat set of same-origin audio
links out. No recursion, no following the whole site. Every link we hand back
has already been validated by the caller against the SSRF guard.
"""
from __future__ import annotations

import os
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from organize import AUDIO_EXT

MAX_LISTING_BYTES = 2 * 1024**2          # a directory page is small


class ListingError(ValueError):
    pass


def audio_exts() -> set[str]:
    return AUDIO_EXT


def extract(base_url: str, html: str) -> list[str]:
    """Every audio file link on the page, deduped, same-origin only."""
    if len(html.encode("utf-8", "ignore")) > MAX_LISTING_BYTES:
        raise ListingError("that page is too large to read as a listing")
    base = urlparse(base_url)
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    links: list[str] = []
    for a in soup.find_all("a", href=True):
        url = urljoin(base_url, a["href"])
        u = urlparse(url)
        if (u.scheme, u.netloc) != (base.scheme, base.netloc):
            continue
        ext = os.path.splitext(u.path)[1].lower()
        if ext not in AUDIO_EXT:
            continue
        key = u.path + ("?" + u.query if u.query else "")
        if key in seen:
            continue
        seen.add(key)
        links.append(url)
    return links


def looks_like_listing(content_type: str, html: str) -> bool:
    """True when the page actually lists files rather than being an error page."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype and not ctype.startswith("text/html"):
        return False
    soup = BeautifulSoup(html, "lxml")
    return len(soup.find_all("a", href=True)) >= 1
