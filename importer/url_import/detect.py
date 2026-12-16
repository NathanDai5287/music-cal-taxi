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
    "audio/x-m4a", "audio/m4a", "audio/aac", "audio/ogg", "audio/opus",
    "audio/wav", "audio/x-wav", "audio/vnd.wave", "audio/aiff", "audio/x-aiff",
    "audio/alac", "audio/x-ms-wma", "audio/dsd", "audio/x-dsf",
}
_ARCHIVE_MIME = {"application/zip", "application/x-zip", "application/x-zip-compressed", "application/x-compressed"}
_HTML_MIME = {"text/html", "application/xhtml+xml"}

_ASF_MAGIC = b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"
_AUDIO_FTYP_BRANDS = {b"M4A ", b"M4B ", b"M4P ", b"mp4a", b"alac", b"f4a ", b"f4b "}
_GENERIC_ISOBMFF_BRANDS = {b"isom", b"iso2", b"mp41", b"mp42"}

_MIME_EXT = {
    "audio/flac": ".flac", "audio/x-flac": ".flac",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/alac": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg", "audio/opus": ".opus",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/vnd.wave": ".wav",
    "audio/aiff": ".aiff", "audio/x-aiff": ".aiff",
    "audio/x-ms-wma": ".wma",
    "audio/dsd": ".dsf", "audio/x-dsf": ".dsf",
    "application/zip": ".zip", "application/x-zip": ".zip", "application/x-zip-compressed": ".zip",
    "text/html": ".html", "application/xhtml+xml": ".html",
}


def _read_head(path: str | None) -> bytes:
    if path and os.path.exists(path):
        try:
            with open(path, "rb") as f:
                return f.read(32)
        except OSError:
            return b""
    return b""


def _magic_ext(head: bytes, content_type: str = "", filename: str = "") -> tuple[str, str]:
    """Return (kind, ext) inferred solely from file magic bytes."""
    if head.startswith(b"fLaC"):
        return AUDIO, ".flac"
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return ARCHIVE, ".zip"
    if head.startswith(b"OggS"):
        return AUDIO, ".ogg"
    if head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xfa", b"\xff\xf3", b"\xff\xf2"):
        return AUDIO, ".mp3"
    if head[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return AUDIO, ".aac"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return AUDIO, ".wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return AUDIO, ".aiff"
    if head[:4] == b"DSD ":
        return AUDIO, ".dsf"
    if head[:16] == _ASF_MAGIC:
        return AUDIO, ".wma"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _AUDIO_FTYP_BRANDS:
            return AUDIO, ".m4a"
        if brand in _GENERIC_ISOBMFF_BRANDS:
            ctype = (content_type or "").split(";")[0].strip().lower()
            ext = os.path.splitext(filename or "")[1].lower()
            if ctype in _AUDIO_MIME or ext in (".m4a", ".alac", ".aac"):
                return AUDIO, ext if ext in AUDIO_EXT else ".m4a"
    return UNKNOWN, ""


def _magic(head: bytes, content_type: str = "", filename: str = "") -> str:
    return _magic_ext(head, content_type, filename)[0]


def infer_ext(content_type: str, path: str | None = None, filename: str = "") -> str:
    """Return a canonical file extension (with leading dot) for a downloaded file, or ''."""
    head = _read_head(path)
    _, ext = _magic_ext(head, content_type, filename)
    if ext:
        return ext
    ctype = (content_type or "").split(";")[0].strip().lower()
    return _MIME_EXT.get(ctype, "")


def detect(content_type: str, filename: str, path: str | None = None) -> str:
    head = _read_head(path)
    kind = _magic(head, content_type, filename)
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
