"""URL import jobs: the record, the queue, the worker, and the pipeline.

A job is one pasted link. It moves through
    queued -> validating -> downloading -> extracting
           -> scanning -> organizing -> rescanning -> done
           (or failed / canceled)
Network work (the downloading step) is unbounded and concurrent; the file-moving
steps (scanning + organizing) hold the same work_lock a manual drop uses, so a
URL import can never interleave its moves with a delete or another import.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import urlparse

import aiohttp

from . import archive, detect, fetch, html_listing, navidrome, organize_bridge, riper_client, security, ssrf, streaming

log = logging.getLogger("urljobs")

MAX_FILE_BYTES = int(os.environ.get("IMPORTER_MAX_FILE_BYTES", 5 * 1024**3))
MAX_TOTAL_BYTES = int(os.environ.get("IMPORTER_MAX_TOTAL_BYTES", 20 * 1024**3))
CONNECT_S = 5

TERMINAL = ("done", "failed", "canceled")


@dataclass
class Job:
    id: str
    url: str
    user: str
    creds: dict
    status: str = "queued"
    kind: str | None = None
    error: str | None = None
    bytes_done: int = 0
    bytes_total: int = 0
    files_done: int = 0
    files_total: int = 0
    releases: list[dict] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    listeners: set = field(default_factory=set)

    def _emit(self, **changes) -> None:
        for k, v in changes.items():
            setattr(self, k, v)
        self.updated = time.time()
        for q in list(self.listeners):
            try:
                q.put_nowait(self.public())
            except Exception:
                pass

    def progress(self, done: int, total: int | None) -> None:
        self._emit(bytes_done=done, bytes_total=total or 0)

    def public(self) -> dict:
        return {
            "id": self.id, "status": self.status, "source_url": self.url, "kind": self.kind,
            "bytes_done": self.bytes_done, "bytes_total": self.bytes_total,
            "files_done": self.files_done, "files_total": self.files_total,
            "releases": self.releases, "error": self.error,
            "created_at": self.created, "updated_at": self.updated,
            "cancellable": self.status not in TERMINAL,
        }


@dataclass
class Env:
    library: str
    temp_root: str
    work_lock: asyncio.Lock
    expand: Callable[[str], None]                          # nested-zip expander (from app)
    scan: Callable[[dict], Awaitable[str | None]]          # Navidrome rescan (from app)


class Store:
    def __init__(self, env: Env):
        self.env = env
        self.jobs: dict[str, Job] = {}
        self.queue: asyncio.Queue = asyncio.Queue()
        self.sema = asyncio.Semaphore(security.MAX_ACTIVE_JOBS)
        self.path = os.path.join(env.temp_root, "jobs.json")

    def active(self) -> int:
        return sum(1 for j in self.jobs.values() if j.status not in TERMINAL)

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def recent(self, limit: int = 50) -> list[dict]:
        jobs = sorted(self.jobs.values(), key=lambda j: j.created, reverse=True)[:limit]
        return [j.public() for j in jobs]

    def add(self, url: str, mode: str, user: str, creds: dict) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], url=url, user=user, creds=creds)
        self.jobs[job.id] = job
        self.queue.put_nowait(job.id)
        self.save()
        return job

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.status in TERMINAL:
            return False
        job.cancel.set()
        return True

    def save(self) -> None:
        payload = [j.public() for j in self.jobs.values()]
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, self.path)
        except OSError:
            log.warning("could not persist job state", exc_info=True)

    def restore(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        for row in saved:
            if row["status"] not in TERMINAL:
                row = {**row, "status": "failed",
                       "error": "the import was interrupted by a restart; files may be partly in the library"}
            self.jobs[row["id"]] = Job(
                id=row["id"], url=row["source_url"], user=row.get("user", "?"), creds={},
                status=row["status"], kind=row.get("kind"), error=row.get("error"),
                releases=row.get("releases", []), created=row.get("created_at", 0), updated=row.get("updated_at", 0))
        log.info("restored %d url jobs", len(self.jobs))


def _pinned_connector() -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(resolver=ssrf.PinnedResolver(), ttl_dns_cache=0, force_close=True)


def _leaf(url: str) -> str:
    return os.path.basename(urlparse(url).path) or "download"


def _safe_name(name: str) -> str:
    name = os.path.basename(name) or "files"
    name = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name).strip().rstrip(".") or "files"
    return name[:150]


async def _worker(env: Env, store: Store) -> None:
    while True:
        job_id = await store.queue.get()
        job = store.jobs.get(job_id)
        if job is None:
            store.queue.task_done()
            continue
        await store.sema.acquire()
        try:
            await _run(env, store, job)
        finally:
            store.sema.release()
            store.queue.task_done()
            _cleanup(env, job)


async def _run(env: Env, store: Store, job: Job) -> None:
    work = os.path.join(env.temp_root, job.id)
    os.makedirs(work, exist_ok=True)
    try:
        job._emit(status="validating")
        if streaming.match(job.url):
            await _run_streaming(env, store, job, work)
        else:
            await _run_direct(env, store, job, work)

        job._emit(status="scanning")
        store.save()
        async with env.work_lock:
            releases = await asyncio.to_thread(organize_bridge.ingest, work, env.library)
        job._emit(status="organizing", releases=releases)

        job._emit(status="rescanning")
        store.save()
        warn = await env.scan(job.creds)
        job._emit(status="done", error=warn)
    except fetch.Canceled:
        job._emit(status="canceled")
    except (ssrf.Reject, archive.ZipError, html_listing.ListingError, ValueError, riper_client.RipperError) as e:
        job._emit(status="failed", error=str(e))
    except Exception as e:
        log.exception("url job %s failed", job.id)
        job._emit(status="failed", error=f"the import failed: {e}")
    finally:
        store.save()


async def _run_direct(env: Env, store: Store, job: Job, work: str) -> None:
    ssrf.validate(job.url)
    job._emit(status="downloading")
    store.save()
    async with aiohttp.ClientSession(connector=_pinned_connector(),
                                     timeout=aiohttp.ClientTimeout(connect=CONNECT_S, sock_read=30)) as http:
        top, ctype = await fetch.download(http, job.url, work, job.cancel, job.progress, MAX_FILE_BYTES)
        kind = detect.detect(ctype, os.path.basename(top), top)
        job.kind = kind
        if kind == detect.HTML:
            await _collect_listing(http, job, work, top)
        elif kind == detect.ARCHIVE:
            _collect_archive(env, job, work, top)
        # detect.AUDIO: the single file is already in work.


async def _run_streaming(env: Env, store: Store, job: Job, work: str) -> None:
    job.kind = "streaming"
    job._emit(status="downloading", files_total=1)
    store.save()
    st = await riper_client.rip(job.url, work, job.cancel)
    if st.get("status") == "canceled" or job.cancel.is_set():
        raise fetch.Canceled()
    if st.get("status") != "done":
        raise ValueError(st.get("error") or "the download did not finish")
    job._emit(files_done=1)
    _collect_archive(env, job, work, st["file"])


async def _collect_listing(http, job: Job, work: str, listing_path: str) -> None:
    with open(listing_path, encoding="utf-8", errors="ignore") as f:
        html = f.read()
    links = html_listing.extract(job.url, html)
    if not links:
        raise html_listing.ListingError("that page did not list any audio files")
    os.remove(listing_path)
    job._emit(files_total=len(links))
    for i, link in enumerate(links):
        ssrf.validate(link)
        sub = os.path.join(work, _safe_name(_leaf(link)))
        os.makedirs(sub, exist_ok=True)
        await fetch.download(http, link, sub, job.cancel, job.progress, MAX_FILE_BYTES)
        job._emit(files_done=i + 1)


def _collect_archive(env: Env, job: Job, work: str, zip_path: str) -> None:
    job._emit(status="extracting")
    archive.safe_extract(zip_path, work)
    os.remove(zip_path)
    env.expand(work)  # nested zips, same as a manual drop


def _cleanup(env: Env, job: Job) -> None:
    shutil.rmtree(os.path.join(env.temp_root, job.id), ignore_errors=True)


def worker_task(env: Env, store: Store) -> asyncio.Task:
    """Restore persisted jobs and start the background worker for this loop."""
    store.restore()
    return asyncio.create_task(_worker(env, store))
