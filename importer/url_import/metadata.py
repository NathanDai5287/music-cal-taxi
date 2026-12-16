"""Read a little metadata the organizer doesn't, for the job summary.

The organizer already pulls title/artist/album off the tags; this only adds
the ISRC (stored for the record, not used to go find more copies) so the UI
can show what it imported. Everything degrades to empty strings on a file with
no readable tags.
"""
from __future__ import annotations

import os

import mutagen


def _first(tags, key: str) -> str:
    try:
        v = tags.get(key)
    except Exception:
        return ""
    return str(v[0]).strip() if v else ""


def read(path: str) -> dict:
    try:
        tags = mutagen.File(path, easy=True)
    except Exception:
        tags = None
    tags = tags or {}
    return {
        "title": _first(tags, "title") or os.path.splitext(os.path.basename(path))[0],
        "album": _first(tags, "album"),
        "artist": _first(tags, "albumartist") or _first(tags, "artist"),
        "isrc": _first(tags, "isrc"),
    }
