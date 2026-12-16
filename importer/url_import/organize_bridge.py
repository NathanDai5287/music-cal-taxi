"""Hand a folder of downloaded files to the existing organizer.

Everything about naming, grouping, and moving into the library already lives in
organize.py; this just points it at a folder and reports what landed. The
result is byte-identical to dropping the same files by hand.
"""
from __future__ import annotations

import os

import organize
from . import metadata


def ingest(workdir: str, library: str) -> list[dict]:
    """Organize every audio file under workdir into the library.

    Returns one row per release: {folder, tracks, title, artist, isrc}.
    """
    releases = organize.scan(workdir)
    if not releases:
        raise ValueError("no audio files found to import")
    moves = organize.plan(releases)
    organize.apply(moves, library)
    rows = []
    for r in releases:
        first = r.tracks[0].src if r.tracks else None
        meta = metadata.read(first) if first else {}
        rows.append({
            "folder": r.folder,
            "tracks": len(r.tracks),
            "title": meta.get("album") or r.folder,
            "artist": meta.get("artist") or "",
            "isrc": meta.get("isrc") or "",
        })
    return rows


def first_audio(workdir: str) -> str | None:
    for dp, _, files in os.walk(workdir):
        for f in sorted(files):
            if os.path.splitext(f)[1].lower() in organize.AUDIO_EXT:
                return os.path.join(dp, f)
    return None
