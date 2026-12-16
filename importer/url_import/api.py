"""HTTP routes for the paste-a-URL importer.

All of these sit under /import/api/, so the existing auth + CSRF guard applies.
The live progress endpoint is a server-sent event stream: the browser opens it
once per in-flight job and closes it when the job reaches a terminal state.
"""
from __future__ import annotations

import asyncio
import json
import logging

from aiohttp import web

from . import jobs, security, ssrf

log = logging.getLogger("urlapi")

PREFIX = "/import"
TERMINAL = jobs.TERMINAL
_VALID_MODES = ("auto", "direct", "streaming")
_MAX_LISTENERS_PER_JOB = 16
_SSE_KEEPALIVE_S = 15.0


async def _json(req: web.Request) -> dict:
    try:
        body = await req.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad request")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="bad request")
    return body


def _sse(snap: dict) -> bytes:
    return f"data: {json.dumps(snap)}\n\n".encode()


def _can_access(job: jobs.Job, user: str) -> bool:
    return job.user == user or job.user == "?"


def register(app: web.Application, env: jobs.Env, store: jobs.Store, session_of) -> None:
    """Add the importer routes. `session_of` is app.py's current-session lookup."""

    async def create(req: web.Request) -> web.Response:
        s = session_of(req)
        body = await _json(req)
        raw_url = body.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise web.HTTPBadRequest(text="paste a link to import")
        url = raw_url.strip()
        mode = body.get("mode", "auto")
        if not isinstance(mode, str) or mode not in _VALID_MODES:
            raise web.HTTPBadRequest(text="invalid import mode")
        if security.rate_limited(s["user"]):
            raise web.HTTPTooManyRequests(text="slow down a moment")
        if store.active() >= security.MAX_ACTIVE_JOBS:
            raise web.HTTPTooManyRequests(text="wait for a current import to finish")
        try:
            await ssrf.validate_async(url)
        except ssrf.Reject as e:
            raise web.HTTPBadRequest(text=e.reason)
        # Re-check active job cap after awaiting async DNS lookup (prevents TOCTOU burst).
        if store.active() >= security.MAX_ACTIVE_JOBS:
            raise web.HTTPTooManyRequests(text="wait for a current import to finish")
        job = store.add(url, mode, s["user"], s["creds"])
        log.info("new import job %s from %s: %s", job.id, s["user"], security.redact(url))
        return web.json_response({"job_id": job.id, "status": job.status})

    async def list_jobs(req: web.Request) -> web.Response:
        s = session_of(req)
        return web.json_response({"jobs": store.recent(user=s["user"])})

    async def get_job(req: web.Request) -> web.Response:
        s = session_of(req)
        job = store.get(req.match_info["id"])
        if not job or not _can_access(job, s["user"]):
            raise web.HTTPNotFound(text="no such import")
        return web.json_response(job.public())

    async def cancel_job(req: web.Request) -> web.Response:
        s = session_of(req)
        job = store.get(req.match_info["id"])
        if not job or not _can_access(job, s["user"]):
            raise web.HTTPNotFound(text="no such import")
        store.cancel(job.id)
        log.info("cancel requested for job %s by %s", job.id, s["user"])
        return web.json_response(job.public())

    async def dismiss_job(req: web.Request) -> web.Response:
        s = session_of(req)
        job = store.get(req.match_info["id"])
        if not job or not _can_access(job, s["user"]):
            raise web.HTTPNotFound(text="no such import")
        if not store.dismiss(job.id):
            raise web.HTTPConflict(text="cannot dismiss an active import")
        return web.json_response({})

    async def events(req: web.Request) -> web.StreamResponse:
        s = session_of(req)
        job = store.get(req.match_info["id"])
        if not job or not _can_access(job, s["user"]):
            raise web.HTTPNotFound(text="no such import")
        if len(job.listeners) >= _MAX_LISTENERS_PER_JOB:
            raise web.HTTPTooManyRequests(text="too many live listeners for this import")
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })
        await resp.prepare(req)
        q: asyncio.Queue = asyncio.Queue(maxsize=64)
        job.listeners.add(q)
        try:
            initial = job.public()
            await resp.write(_sse(initial))
            if initial["status"] in TERMINAL:
                return resp
            while True:
                try:
                    snap = await asyncio.wait_for(q.get(), timeout=_SSE_KEEPALIVE_S)
                except (asyncio.TimeoutError, TimeoutError):
                    await resp.write(b": keepalive\n\n")
                    if job.status in TERMINAL:
                        await resp.write(_sse(job.public()))
                        break
                    continue
                await resp.write(_sse(snap))
                if snap["status"] in TERMINAL:
                    break
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            job.listeners.discard(q)
        return resp

    app.add_routes([
        web.post(PREFIX + "/api/import/url", create),
        web.get(PREFIX + "/api/jobs", list_jobs),
        web.get(PREFIX + "/api/jobs/{id}", get_job),
        web.post(PREFIX + "/api/jobs/{id}/cancel", cancel_job),
        web.delete(PREFIX + "/api/jobs/{id}", dismiss_job),
        web.get(PREFIX + "/api/jobs/{id}/events", events),
    ])
