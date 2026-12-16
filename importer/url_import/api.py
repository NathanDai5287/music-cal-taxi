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


def register(app: web.Application, env: jobs.Env, store: jobs.Store, session_of) -> None:
    """Add the importer routes. `session_of` is app.py's current-session lookup."""

    async def create(req: web.Request) -> web.Response:
        s = session_of(req)
        body = await _json(req)
        url = str(body.get("url", "")).strip()
        mode = str(body.get("mode", "auto"))
        if not url:
            raise web.HTTPBadRequest(text="paste a link to import")
        if security.rate_limited(s["user"]):
            raise web.HTTPTooManyRequests(text="slow down a moment")
        if store.active() >= security.MAX_ACTIVE_JOBS:
            raise web.HTTPTooManyRequests(text="wait for a current import to finish")
        try:
            ssrf.validate(url)
        except ssrf.Reject as e:
            raise web.HTTPBadRequest(text=e.reason)
        job = store.add(url, mode, s["user"], s["creds"])
        log.info("new import job %s from %s: %s", job.id, s["user"], security.redact(url))
        return web.json_response({"job_id": job.id, "status": job.status})

    async def list_jobs(req: web.Request) -> web.Response:
        return web.json_response({"jobs": store.recent()})

    async def get_job(req: web.Request) -> web.Response:
        job = store.get(req.match_info["id"])
        if not job:
            raise web.HTTPNotFound(text="no such import")
        return web.json_response(job.public())

    async def cancel_job(req: web.Request) -> web.Response:
        job = store.get(req.match_info["id"])
        if not job:
            raise web.HTTPNotFound(text="no such import")
        job.cancel.set()
        log.info("cancel requested for job %s", job.id)
        return web.json_response(job.public())

    async def events(req: web.Request) -> web.StreamResponse:
        job = store.get(req.match_info["id"])
        if not job:
            raise web.HTTPNotFound(text="no such import")
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        await resp.prepare(req)
        q: asyncio.Queue = asyncio.Queue()
        job.listeners.add(q)
        try:
            await resp.write(_sse(job.public()))
            while True:
                snap = await q.get()
                await resp.write(_sse(snap))
                if snap["status"] in TERMINAL:
                    break
        finally:
            job.listeners.discard(q)
        return resp

    app.add_routes([
        web.post(PREFIX + "/api/import/url", create),
        web.get(PREFIX + "/api/jobs", list_jobs),
        web.get(PREFIX + "/api/jobs/{id}", get_job),
        web.post(PREFIX + "/api/jobs/{id}/cancel", cancel_job),
        web.get(PREFIX + "/api/jobs/{id}/events", events),
    ])
