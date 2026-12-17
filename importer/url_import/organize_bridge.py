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
        rows.append({
            "folder": r.folder,
            "tracks": len(r.tracks),
            "title": meta.get("album") or r.folder,
            "artist": meta.get("artist") or "",
            "isrc": meta.get("isrc") or "",
        })
    return rows
