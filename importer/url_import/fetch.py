"""Stream a URL to a temp file.

Never the whole response in memory: we write a `.part` file in 1 MiB chunks,
check the cancel flag on every chunk, enforce a size cap even when the server
lies about Content-Length, and only rename to the real name once the last byte
is down. Redirects are followed by hand so each hop is re-validated.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from urllib.parse import unquote

import aiohttp

from . import ssrf

CHUNK = 1 << 20
_CONNECT = 5
_READ = 30
_REDIRECTS = (301, 302, 303, 307, 308)


class Canceled(Exception):
    pass


def _name_from_disposition(value: str | None, fallback: str) -> str:
    if value:
        m = re.search(r"filename\*?=(?:UTF-8''|\"?)([^\";]+)\"?", value, re.I)
        if m:
            name = unquote(m.group(1).strip().strip("\""))
            if name and os.path.basename(name) == name:
                return name
    return fallback


def _safe_name(name: str) -> str:
    name = os.path.basename(name) or "download"
    name = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name).strip().rstrip(".") or "download"
    return name[:150]


async def download(
    session: aiohttp.ClientSession,
    url: str,
    dest_dir: str,
    cancel: asyncio.Event,
    on_progress,
    max_bytes: int,
    resume_path: str | None = None,
) -> tuple[str, str]:
    """Fetch `url` into dest_dir. Returns (path, content_type).

    `resume_path` is a previous `.part` to continue when the server honours
    Range; if it does not, we start over.
    """
    os.makedirs(dest_dir, exist_ok=True)
    current = url
    part = resume_path or os.path.join(dest_dir, "download.part")
    for _hop in range(ssrf.MAX_REDIRECTS + 1):
        ssrf.validate(current)
        headers = {}
        if resume_path and os.path.exists(part) and os.path.getsize(part) > 0:
            headers["Range"] = f"bytes={os.path.getsize(part)}-"
        async with session.get(current, allow_redirects=False, headers=headers) as r:
            if r.status in _REDIRECTS:
                location = r.headers.get("Location")
                if not location:
                    raise ssrf.Reject("a redirect pointed nowhere")
                current = ssrf.follow(current, location)
                resume_path = None
                continue
            if r.status == 416:                       # our resume range was past the end
                if resume_path:
                    resume_path = None
                    continue
                raise ssrf.Reject("the server rejected the resume position")
            if r.status not in (200, 206):
                raise ssrf.Reject(f"the link did not return a file (HTTP {r.status})")

            declared = r.headers.get("Content-Length")
            have = os.path.getsize(part) if r.status == 206 and os.path.exists(part) else 0
            if r.status == 206 and resume_path:
                mode = "r+b"
            else:
                have = 0
                mode = "wb"
                part = os.path.join(dest_dir, "download.part")
                resume_path = None
            if declared and have + int(declared) > max_bytes:
                raise ssrf.Reject(f"file is {int(declared) / 1e9:.1f} GB, above the limit")

            ctype = r.headers.get("Content-Type", "")
            t0 = time.time()
            with open(part, mode) as f:
                if mode == "r+b":
                    f.seek(0, 2)
                on_progress(have, declared)
                async for chunk in r.content.iter_chunked(CHUNK):
                    if cancel.is_set():
                        raise Canceled()
                    f.write(chunk)
                    have += len(chunk)
                    if have > max_bytes:
                        raise ssrf.Reject(f"file is over the {max_bytes / 1e9:.0f} GB limit")
                    if time.time() - t0 > 3:          # throttle progress to ~0.3 Hz
                        t0 = time.time()
                        on_progress(have, declared)
            on_progress(have, declared)
            final = os.path.join(dest_dir, _safe_name(_name_from_disposition(r.headers.get("Content-Disposition"), "download" + _ext(ctype))))
            os.replace(part, final)
            return final, ctype
    raise ssrf.Reject("the link bounced too many times")


def _ext(content_type: str) -> str:
    content_type = (content_type or "").split(";")[0].strip().lower()
    return {
        "audio/flac": ".flac", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
        "audio/ogg": ".ogg", "audio/wav": ".wav", "audio/aac": ".aac",
        "application/zip": ".zip", "text/html": ".html",
    }.get(content_type, ".bin")
