"""Hand a folder of downloaded files to the existing organizer.

Everything about naming, grouping, and moving into the library already lives in
organize.py; this just points it at a folder and reports what landed. The
result is byte-identical to dropping the same files by hand.
"""
from __future__ import annotations

from typing import Callable

import organize
from . import metadata


def ingest(
    workdir: str,
    library: str,
    on_stage: Callable[[str], None] | None = None,
) -> list[dict]:
    """Organize every audio file under workdir into the library.

    Returns one row per release: {folder, tracks, title, artist, isrc}.
    """
    releases = organize.scan(workdir)
    if not releases:
        raise ValueError("no audio files found to import")

    # Read metadata BEFORE organize.apply() moves source files out of workdir.
    metas = [metadata.read(r.tracks[0].src) if r.tracks else {} for r in releases]
    moves = organize.plan(releases, library=library)
    if on_stage:
        on_stage("organizing")
    organize.apply(moves, library)

    rows = []
    for r, meta in zip(releases, metas):
        first = r.tracks[0] if r.tracks else None
        album = (first.album if first else "") or meta.get("album") or r.folder
        artist = (first.album_artist if first else "") or meta.get("artist") or ""
        rows.append({
            "folder": r.folder,
            "tracks": len(r.tracks),
            "album": album,
            "title": album,
            "artist": artist,
            "track_title": first.title if len(r.tracks) == 1 and first else "",
            "isrc": meta.get("isrc") or "",
        })
    return rows
