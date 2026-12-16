"""Recognize links to music services that the ripper can resolve.

A pasted link is routed to the ripper only when it clearly points at one of the
services doubledouble handles. Anything else (a plain file, a zip, an HTML
listing) keeps flowing through the normal direct-download path.
"""
from __future__ import annotations

from urllib.parse import urlparse

# (service, host suffix). A link matches when its host equals the suffix or sits
# underneath it (any subdomain). Country TLDs for Deezer/Qobuz etc. are covered
# by the bare-domain suffix, so "deezer.fr" matches the "deezer." rule below.
_HOST_RULES: list[tuple[str, str]] = [
    ("spotify", "spotify.com"),
    ("applemusic", "apple.com"),
    ("amazon", "amazon.com"),
    ("amazon", "amazon.co.uk"),
    ("amazon", "amazon.de"),
    ("amazon", "amazon.ca"),
    ("amazon", "amazon.fr"),
    ("amazon", "amazon.it"),
    ("amazon", "amazon.es"),
    ("amazon", "amazon.nl"),
    ("amazon", "amazon.se"),
    ("amazon", "amazon.pl"),
    ("amazon", "amazon.co.jp"),
    ("amazon", "amazon.com.au"),
    ("amazon", "amazon.in"),
    ("amazon", "amzn.to"),
    ("amazon", "amazonmusic.com"),
    ("soundcloud", "soundcloud.com"),
    ("qobuz", "qobuz.com"),
    ("deezer", "deezer.com"),
    ("tidal", "tidal.com"),
    ("napster", "napster.com"),
    ("beatport", "beatport.com"),
    ("kkbox", "kkbox.com"),
    ("audius", "audius.co"),
    ("audiomack", "audiomack.com"),
    ("yandex", "yandex.ru"),
    ("pandora", "pandora.com"),
]


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def match(url: str) -> str | None:
    """Return the service name if this is a link the ripper can resolve, else None."""
    host = _host(url)
    if not host:
        return None
    for service, suffix in _HOST_RULES:
        if host == suffix or host.endswith("." + suffix):
            return service
    # Deezer and Apple use bare country domains (deezer.fr, itunes.apple.com).
    if host.endswith(".apple.com") or host == "itunes.apple.com":
        return "applemusic"
    for country in ("fr", "de", "es", "it", "ru", "nl", "pl", "se", "br", "pt"):
        if host == f"deezer.{country}":
            return "deezer"
    return None
