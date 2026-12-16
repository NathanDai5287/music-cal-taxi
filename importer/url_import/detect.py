"""Tell what a downloaded thing actually is.

The Content-Type a server sends is a hint, not a fact, so we check the bytes we
already have. Order: magic bytes (always trustworthy), then Content-Type, then
the file extension (last, and only as a tiebreak).
"""
from __future__ import annotations

import os

from organize import AUDIO_EXT

AUDIO = "audio"
ARCHIVE = "archive"
HTML = "html"
UNKNOWN = "unknown"

_AUDIO_MIME = {
    "audio/flac", "audio/x-flac", "audio/mpeg", "audio/mp3", "audio/mp4",
    "audio/x-m4a", "audio/aac", "audio/ogg", "audio/opus", "audio/wav",
    "audio/x-wav", "audio/vnd.wave", "audio/aiff", "audio/alac",
}
_ARCHIVE_MIME = {"application/zip", "application/x-zip", "application/x-zip-compressed", "application/x-compressed"}
_HTML_MIME = {"text/html", "application/xhtml+xml"}

_MAGIC = (
    (b"fLaC", AUDIO),
    (b"PK\x03\x04", ARCHIVE),
    (b"PK\x05\x06", ARCHIVE),          # empty zip
    (b"OggS", AUDIO),
    (b"ID3", AUDIO),
)


def _magic(head: bytes) -> str:
    for needle, kind in _MAGIC:
        if head.startswith(needle):
            return kind
    if head[:2] == b"\xff\xfb" or head[:2] == b"\xff\xf3":
        return AUDIO                      # an MPEG frame with no ID3 header
    if head[4:8] == b"ftyp":
        return AUDIO                      # m4a / alac / mp4 audio
    return UNKNOWN


def detect(content_type: str, filename: str, path: str | None = None) -> str:
    head = b""
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            head = f.read(16)
    kind = _magic(head)
    if kind != UNKNOWN:
        return kind
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in _AUDIO_MIME:
        return AUDIO
    if ctype in _ARCHIVE_MIME:
        return ARCHIVE
    if ctype in _HTML_MIME:
        return HTML
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in AUDIO_EXT:
        return AUDIO
    if ext == ".zip":
        return ARCHIVE
    if ext in (".html", ".htm"):
        return HTML
    return UNKNOWN
