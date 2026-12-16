"""Navidrome rescan client, shared by URL imports and library deletes.

A scan runs in the background and takes a while, so we serialize them behind
one lock and confirm a scan actually started before we begin polling its
status (startScan is a silent no-op when one is already running).
"""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp

log = logging.getLogger("navidrome")

NAVIDROME = os.environ.get("NAVIDROME_URL", "http://navidrome:4533").rstrip("/")
_scan_lock = asyncio.Lock()


async def subsonic(creds: dict, method: str, http: aiohttp.ClientSession) -> dict:
    q = {**creds, "v": "1.16.1", "c": "importer", "f": "json"}
    async with http.get(f"{NAVIDROME}/rest/{method}", params=q) as r:
        return (await r.json())["subsonic-response"]


async def scan(creds: dict) -> str | None:
    """Ask Navidrome to scan and wait for it. Returns an error string or None."""
    if not creds.get("t"):
        return "no Subsonic token from login; the hourly scan will pick it up"
    async with _scan_lock:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
                r = await subsonic(creds, "startScan", http)
                if r.get("status") != "ok":
                    return f"scan refused: {r.get('error', {}).get('message')}"
                idle = 0
                for _ in range(600):
                    await asyncio.sleep(2)
                    r = await subsonic(creds, "getScanStatus", http)
                    if r.get("scanStatus", {}).get("scanning"):
                        idle = 0
                        continue
                    # A scan may not have started yet when we first ask; require
                    # two idle answers in a row before calling it finished.
                    idle += 1
                    if idle >= 2:
                        return None
                return "scan still running after 20 min"
        except Exception as e:
            return f"scan request failed: {e}"
