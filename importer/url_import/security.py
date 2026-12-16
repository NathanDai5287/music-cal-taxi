"""Per-user rate limiting, concurrency caps, and log redaction.

These are the cheap guards that stop one signed-in session from flooding the
importer or dragging the whole box down. Nothing here is secret, but the URLs
we log are cleaned so signed links and tokens don't land in the logs.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit

RATE_LIMIT = 30        # import requests
RATE_WINDOW = 300      # ... within five minutes
MAX_ACTIVE_JOBS = 4

_hits: dict[str, list[float]] = {}


def rate_limited(user: str, limit: int = RATE_LIMIT, window: int = RATE_WINDOW) -> bool:
    now = time.time()
    recent = [t for t in _hits.get(user, []) if now - t < window]
    if len(recent) >= limit:
        return True
    _hits[user] = recent + [now]
    return False


def too_many_active(active: int, limit: int = MAX_ACTIVE_JOBS) -> bool:
    return active >= limit


def redact(url: str) -> str:
    """A URL with its query string stripped, for logging."""
    parts = urlsplit(url)
    return urlsplit(f"{parts.scheme}://{parts.netloc}{parts.path}").geturl()
