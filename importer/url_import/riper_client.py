"""Client for the local ripper service.

The ripper is a small Node process (importer/riper) that drives doubledouble in
a real browser. This client submits a link, polls for the result, and can cancel
in flight. It talks plain HTTP to 127.0.0.1, so nothing leaves the machine
except the calls to the music service itself.
"""
from __future__ import annotations

import asyncio
import os

import aiohttp

RIPPER_URL = os.environ.get("RIPPER_URL", "http://127.0.0.1:4535")
POLL_S = 3.0
CONNECT_S = 5


class RipperError(Exception):
    pass


async def _post(http: aiohttp.ClientSession, path: str, payload: dict) -> dict:
    async with http.post(RIPPER_URL + path, json=payload,
                         timeout=aiohttp.ClientTimeout(connect=CONNECT_S, total=30)) as r:
        body = await r.json()
        if r.status >= 400:
            raise RipperError(body.get("error", f"the ripper returned HTTP {r.status}"))
        return body


async def _get(http: aiohttp.ClientSession, path: str) -> dict:
    async with http.get(RIPPER_URL + path, timeout=aiohttp.ClientTimeout(connect=CONNECT_S, total=30)) as r:
        body = await r.json()
        if r.status >= 400:
            raise RipperError(body.get("error", f"the ripper returned HTTP {r.status}"))
        return body


async def rip(url: str, out_dir: str, cancel: asyncio.Event) -> dict:
    """Submit a link and wait for the ripper to produce the archive in out_dir.

    Returns the final status dict. On success status is "done" and the archive
    is at status["file"]. Raises RipperError on failure or if the ripper is down.
    """
    try:
        async with aiohttp.ClientSession() as http:
            sub = await _post(http, "/rip", {"url": url, "outDir": out_dir})
    except (aiohttp.ClientConnectionError, OSError) as e:
        raise RipperError("the ripper service is not running") from e
    job_id = sub["id"]
    async with aiohttp.ClientSession() as http:
        while True:
            if cancel.is_set():
                await _cancel(http, job_id)
                return {"status": "canceled"}
            st = await _get(http, f"/rip/{job_id}")
            status = st.get("status")
            if status in ("done", "error", "canceled"):
                return st
            await asyncio.sleep(POLL_S)


async def _cancel(http: aiohttp.ClientSession, job_id: str) -> None:
    try:
        async with http.delete(RIPPER_URL + f"/rip/{job_id}",
                               timeout=aiohttp.ClientTimeout(connect=CONNECT_S, total=15)) as r:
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
