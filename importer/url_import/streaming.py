"""Recognize links to music services that the ripper can resolve.

A pasted link is routed to the ripper only when it clearly points at one of the
services doubledouble handles. Anything else (a plain file, a zip, an HTML
listing) keeps flowing through the normal direct-download path.
"""
from __future__ import annotations

from urllib.parse import urlparse

# (service, host suffix). A link matches when its host equals the suffix or sits
# underneath it (any subdomain). Overly broad root domains (apple.com, amazon.com,
# yandex.ru) are narrowed to their music hosts so direct file links on e.g.
# disk.yandex.ru or generic web pages are not hijacked.
_HOST_RULES: list[tuple[str, str]] = [
    ("spotify", "spotify.com"),
    ("spotify", "spotify.link"),
    ("spotify", "spoti.fi"),
    ("applemusic", "music.apple.com"),
    ("applemusic", "itunes.apple.com"),
    ("applemusic", "apple.co"),
    ("amazon", "music.amazon.com"),
    ("amazon", "music.amazon.co.uk"),
    ("amazon", "music.amazon.de"),
    ("amazon", "music.amazon.ca"),
    ("amazon", "music.amazon.fr"),
    ("amazon", "music.amazon.it"),
    ("amazon", "music.amazon.es"),
    ("amazon", "music.amazon.nl"),
    ("amazon", "music.amazon.se"),
    ("amazon", "music.amazon.pl"),
    ("amazon", "music.amazon.co.jp"),
    ("amazon", "music.amazon.com.au"),
    ("amazon", "music.amazon.in"),
    ("amazon", "music.amazon.com.br"),
    ("amazon", "music.amazon.com.mx"),
    ("amazon", "amazonmusic.com"),
    ("soundcloud", "soundcloud.com"),
    ("soundcloud", "snd.sc"),
    ("qobuz", "qobuz.com"),
    ("deezer", "deezer.com"),
    ("deezer", "deezer.page.link"),
    ("deezer", "dzr.page.link"),
    ("tidal", "tidal.com"),
    ("tidal", "tdl.sh"),
    ("napster", "napster.com"),
    ("beatport", "beatport.com"),
    ("kkbox", "kkbox.com"),
    ("audius", "audius.co"),
    ("audiomack", "audiomack.com"),
    ("yandex", "music.yandex.ru"),
    ("yandex", "music.yandex.com"),
    ("pandora", "pandora.com"),
]

_DEEZER_COUNTRIES = ("fr", "de", "es", "it", "ru", "nl", "pl", "se", "br", "pt", "co.uk")


def _host(url: str) -> str:
    u = urlparse(url)
    if (u.scheme or "").lower() not in ("http", "https"):
        return ""
    host = (u.hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def match(url: str) -> str | None:
    """Return the service name if this is a link the ripper can resolve, else None."""
    host = _host(url)
    if not host:
        return None
    for service, suffix in _HOST_RULES:
        if host == suffix or host.endswith("." + suffix):
            return service
    for country in _DEEZER_COUNTRIES:
        dom = f"deezer.{country}"
        if host == dom or host.endswith("." + dom):
            return "deezer"
    return None
