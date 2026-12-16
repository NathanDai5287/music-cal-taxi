"""Stream a URL to a temp file.

Never the whole response in memory: we write a `.part` file in 1 MiB chunks,
check the cancel flag on every hop and every chunk, enforce a size cap even when
the server lies about Content-Length, and only rename to the real name once the
last byte is down. Redirects are followed by hand so each hop is re-validated.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from urllib.parse import unquote, urlparse

import aiohttp

from . import ssrf

CHUNK = 1 << 20
_REDIRECTS = (301, 302, 303, 307, 308)
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.I)


class Canceled(Exception):
    pass


def _parse_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        n = int(value.strip())
    except (ValueError, TypeError):
        return None
    return n if n >= 0 else None


def _parse_content_range(value: str | None) -> tuple[int, int, int | None] | None:
    if not value:
        return None
    m = _CONTENT_RANGE_RE.match(value.strip())
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    total = None if m.group(3) == "*" else int(m.group(3))
    if end < start:
        return None
    return start, end, total


def _clean_leaf(name: str) -> str:
    name = name.strip().strip('"').strip("'")
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return ""
    return name


def _name_from_disposition(value: str | None, fallback: str) -> str:
    if value:
        # RFC 6266 / 5987: filename*= takes precedence over filename=
        m_ext = re.search(r"filename\*\s*=\s*[^'\s;]*'[^'\s;]*'([^;\r\n]+)", value, re.I)
        if m_ext:
            candidate = _clean_leaf(unquote(m_ext.group(1).strip().strip('"')))
            if candidate:
                return candidate
        m_quoted = re.search(r'filename\s*=\s*"((?:\\.|[^"\\])+)"', value, re.I)
        if m_quoted:
            raw = re.sub(r'\\(.)', r'\1', m_quoted.group(1))
            candidate = _clean_leaf(unquote(raw))
            if candidate:
                return candidate
        m_tok = re.search(r"filename\s*=\s*([^;\s\r\n]+)", value, re.I)
        if m_tok:
            candidate = _clean_leaf(unquote(m_tok.group(1)))
            if candidate:
                return candidate
    return fallback


def _name_from_url(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    if not path:
        return ""
    return _clean_leaf(unquote(os.path.basename(path)))


def _safe_name(name: str) -> str:
    name = os.path.basename(name) or "download"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(".") or "download"
    return name[:150]


async def download(
    session: aiohttp.ClientSession,
    url: str,
    dest_dir: str,
    cancel: asyncio.Event,
    on_progress,
    max_bytes: int,
    resume_path: str | None = None,
) -> tuple[str, str, str]:
    """Fetch `url` into dest_dir. Returns (path, content_type, final_url).

    `resume_path` is a previous `.part` to continue when the server honours
    Range; if it does not, we start over cleanly.
    """
    os.makedirs(dest_dir, exist_ok=True)
    current = url
    part = resume_path or os.path.join(dest_dir, "download.part")
    hops = 0
    restarted = False
    while hops <= ssrf.MAX_REDIRECTS:
        if cancel.is_set():
            raise Canceled()
        await ssrf.validate_async(current)
        headers = {}
        existing = 0
        if resume_path and os.path.exists(part):
            existing = os.path.getsize(part)
            if existing > 0:
                headers["Range"] = f"bytes={existing}-"
        async with session.get(current, allow_redirects=False, headers=headers) as r:
            if r.status in _REDIRECTS:
                location = r.headers.get("Location")
                if not location:
                    raise ssrf.Reject("a redirect pointed nowhere")
                current = ssrf.follow(current, location)
                hops += 1
                continue
            if r.status == 416:  # our resume range was past the end
                if resume_path:
                    resume_path = None
                    part = os.path.join(dest_dir, "download.part")
                    continue
                raise ssrf.Reject("the server rejected the resume position")
            if r.status not in (200, 206):
                raise ssrf.Reject(f"the link did not return a file (HTTP {r.status})")

            clen = _parse_int(r.headers.get("Content-Length"))
            have = 0
            total: int | None = clen
            mode = "wb"

            if r.status == 206 and resume_path and existing > 0:
                cr = _parse_content_range(r.headers.get("Content-Range"))
                if cr is not None and cr[0] == existing:
                    have = existing
                    mode = "r+b"
                    total = cr[2] if cr[2] is not None else (have + clen if clen is not None else None)
                elif cr is not None and cr[0] == 0:
                    have = 0
                    mode = "wb"
                    total = cr[2] if cr[2] is not None else clen
                elif not restarted:
                    # Server sent an unexpected 206 range; restart cleanly without Range.
                    restarted = True
                    resume_path = None
                    part = os.path.join(dest_dir, "download.part")
                    continue
                else:
                    raise ssrf.Reject("the server returned an invalid partial range")
            else:
                part = os.path.join(dest_dir, "download.part")
                resume_path = None

            if total is not None and total > max_bytes:
                raise ssrf.Reject(f"file is {total / 1e9:.1f} GB, above the limit")
            if clen is not None and have + clen > max_bytes:
                raise ssrf.Reject(f"file is {(have + clen) / 1e9:.1f} GB, above the limit")

            ctype = r.headers.get("Content-Type", "")
            t0 = time.time()
            try:
                with open(part, mode) as f:
                    if mode == "r+b":
                        f.seek(have)
                        f.truncate(have)
                    on_progress(have, total)
                    async for chunk in r.content.iter_chunked(CHUNK):
                        if cancel.is_set():
                            raise Canceled()
                        f.write(chunk)
                        have += len(chunk)
                        if have > max_bytes:
                            raise ssrf.Reject(f"file is over the {max_bytes / 1e9:.0f} GB limit")
                        if time.time() - t0 > 1.0:  # throttle progress to ~1 Hz
                            t0 = time.time()
                            on_progress(have, total)
                on_progress(have, total)
            except BaseException:
                try:
                    if not resume_path and os.path.exists(part):
                        os.remove(part)
                except OSError:
                    pass
                raise

            fallback = _name_from_url(current) or ("download" + _ext(ctype))
            chosen = _safe_name(_name_from_disposition(r.headers.get("Content-Disposition"), fallback))
            final = os.path.join(dest_dir, chosen)
            if os.path.exists(final):
                stem, ext = os.path.splitext(chosen)
                n = 2
                while os.path.exists(final):
                    final = os.path.join(dest_dir, f"{stem} ({n}){ext}")
                    n += 1
            os.replace(part, final)
            return final, ctype, current
    raise ssrf.Reject("the link bounced too many times")


def _ext(content_type: str) -> str:
    content_type = (content_type or "").split(";")[0].strip().lower()
    return {
        "audio/flac": ".flac", "audio/x-flac": ".flac",
        "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
        "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
        "audio/ogg": ".ogg", "audio/opus": ".opus",
        "audio/wav": ".wav", "audio/x-wav": ".wav",
        "audio/aiff": ".aiff", "audio/x-aiff": ".aiff",
        "audio/aac": ".aac",
        "application/zip": ".zip", "application/x-zip": ".zip",
        "text/html": ".html", "application/xhtml+xml": ".html",
    }.get(content_type, ".bin")
