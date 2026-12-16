"""Client for the local ripper service.

The ripper is a small Node process (importer/riper) that drives doubledouble in
a real browser. This client submits a link, polls for the result, forwards live
progress, and cancels in flight. It talks HTTP over 127.0.0.1 with an optional
per-boot bearer token.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Callable

import aiohttp

POLL_S = 2.0
CONNECT_S = 5
MAX_POLL_ERRORS = 3


def _base_url() -> str:
    return os.environ.get("RIPPER_URL", "http://127.0.0.1:4535").rstrip("/")


def _timeout_s() -> float:
    return float(os.environ.get("RIPPER_TIMEOUT_S", "3600"))


def _headers() -> dict[str, str]:
    tok = os.environ.get("RIPPER_TOKEN", "").strip()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


class RipperError(Exception):
    pass


async def _decode_json(r: aiohttp.ClientResponse) -> dict:
    try:
        body = await r.json(content_type=None)
    except Exception as e:
        text = (await r.text())[:200]
        raise RipperError(f"the ripper returned an invalid response (HTTP {r.status}): {text}") from e
    if not isinstance(body, dict):
        raise RipperError(f"the ripper returned an unexpected response (HTTP {r.status})")
    if r.status >= 400:
        raise RipperError(body.get("error") or f"the ripper returned HTTP {r.status}")
    return body


async def _post(http: aiohttp.ClientSession, path: str, payload: dict) -> dict:
    async with http.post(
        _base_url() + path,
        json=payload,
        headers=_headers(),
        timeout=aiohttp.ClientTimeout(connect=CONNECT_S, total=30),
    ) as r:
        return await _decode_json(r)


async def _get(http: aiohttp.ClientSession, path: str) -> dict:
    async with http.get(
        _base_url() + path,
        headers=_headers(),
        timeout=aiohttp.ClientTimeout(connect=CONNECT_S, total=30),
    ) as r:
        return await _decode_json(r)


async def rip(
    url: str,
    out_dir: str,
    cancel: asyncio.Event,
    on_progress: Callable[[dict], None] | None = None,
) -> dict:
    """Submit a link and wait for the ripper to produce the file in out_dir.

    Returns the final status dict. On success status is "done" and the file
    is at status["file"]. Raises RipperError on failure or if the ripper is down.
    """
    if cancel.is_set():
        return {"status": "canceled"}

    deadline = time.monotonic() + _timeout_s()
    async with aiohttp.ClientSession() as http:
        try:
            sub = await _post(http, "/rip", {"url": url, "outDir": out_dir})
        except (aiohttp.ClientConnectionError, OSError) as e:
            raise RipperError("the ripper service is not running") from e
        except aiohttp.ClientError as e:
            raise RipperError(f"could not reach the ripper service: {e}") from e

        job_id = sub.get("id")
        if not job_id:
            raise RipperError("the ripper did not return a job id")

        finished = False
        consecutive_errors = 0
        try:
            while True:
                if cancel.is_set():
                    await _cancel(http, job_id)
                    finished = True
                    return {"status": "canceled"}
                if time.monotonic() > deadline:
                    await _cancel(http, job_id)
                    finished = True
                    raise RipperError("the streaming download timed out")
                try:
                    st = await _get(http, f"/rip/{job_id}")
                    consecutive_errors = 0
                except (aiohttp.ClientError, OSError) as e:
                    consecutive_errors += 1
                    if consecutive_errors >= MAX_POLL_ERRORS:
                        raise RipperError("lost connection to the ripper service") from e
                else:
                    if on_progress:
                        on_progress(st)
                    status = st.get("status")
                    if status in ("done", "error", "canceled"):
                        finished = True
                        return st
                try:
                    await asyncio.wait_for(cancel.wait(), timeout=POLL_S)
                except (asyncio.TimeoutError, TimeoutError):
                    pass
        except asyncio.CancelledError:
            await _cancel(http, job_id)
            raise
        finally:
            if not finished:
                await _cancel(http, job_id)


async def _cancel(http: aiohttp.ClientSession, job_id: str) -> None:
    try:
        async with http.delete(
            _base_url() + f"/rip/{job_id}",
            headers=_headers(),
            timeout=aiohttp.ClientTimeout(connect=CONNECT_S, total=15),
        ) as r:
            await r.read()
    except (aiohttp.ClientError, OSError):
        pass


async def healthy() -> bool:
    try:
        async with aiohttp.ClientSession() as http:
            await _get(http, "/health")
        return True
    except Exception:
        return False
