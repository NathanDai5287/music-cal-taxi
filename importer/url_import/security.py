"""Per-user rate limiting, concurrency caps, and log/storage redaction.

These are the cheap guards that stop one signed-in session from flooding the
importer or dragging the whole box down. URLs stored on disk or sent to logs
are stripped of credentials, query parameters, and fragments so signed links
and tokens don't leak.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit, urlunsplit

RATE_LIMIT = 30        # import requests
RATE_WINDOW = 300      # ... within five minutes
MAX_ACTIVE_JOBS = 4

_hits: dict[str, list[float]] = {}


def rate_limited(user: str, limit: int = RATE_LIMIT, window: int = RATE_WINDOW) -> bool:
    now = time.time()
    recent = [t for t in _hits.get(user, []) if now - t < window]
    if len(recent) >= limit:
        _hits[user] = recent
        return True
    _hits[user] = recent + [now]
    if len(_hits) > 256:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] >= window]:
            _hits.pop(k, None)
    return False


def redact(url: str) -> str:
    """A URL with userinfo, query string, and fragment stripped."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
