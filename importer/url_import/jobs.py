"""URL import jobs: the record, the queue, the workers, and the pipeline.

A job is one pasted link. It moves through
    queued -> validating -> downloading -> extracting
           -> scanning -> organizing -> rescanning -> done
           (or failed / canceled)
Up to MAX_ACTIVE_JOBS run concurrently for network/extraction work; the
file-moving steps (scanning + organizing) hold the same work_lock a manual drop
uses, so a URL import can never interleave its moves with a delete or another
import.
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
from urllib.parse import unquote, urlparse

import aiohttp

import organize
from . import archive, detect, fetch, html_listing, organize_bridge, riper_client, security, ssrf, streaming

log = logging.getLogger("urljobs")

MAX_FILE_BYTES = int(os.environ.get("IMPORTER_MAX_FILE_BYTES", 5 * 1024**3))
MAX_TOTAL_BYTES = int(os.environ.get("IMPORTER_MAX_TOTAL_BYTES", 20 * 1024**3))
CONNECT_S = 5

TERMINAL = ("done", "failed", "canceled")
_NON_CANCELLABLE = (*TERMINAL, "organizing", "rescanning")


@dataclass
class Job:
    id: str
    url: str              # redacted URL (safe to persist and expose)
    user: str
    creds: dict
    raw_url: str = ""     # full URL kept in memory only while active
    mode: str = "auto"
    status: str = "queued"
    kind: str | None = None
    service: str | None = None
    title: str | None = None
    detail: str | None = None
    error: str | None = None
    bytes_done: int = 0
    bytes_total: int = 0
    files_done: int = 0
    files_total: int = 0
    canceling: bool = False
    releases: list[dict] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    listeners: set = field(default_factory=set)

    def _emit(self, **changes) -> None:
        for k, v in changes.items():
            setattr(self, k, v)
        self.updated = time.time()
        snap = self.public()
        for q in list(self.listeners):
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(snap)
            except Exception:
                pass

    def progress(self, done: int, total: int | None) -> None:
        self._emit(bytes_done=int(done or 0), bytes_total=int(total or 0))

    def public(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "source_url": self.url,
            "title": self.title,
            "detail": self.detail,
            "kind": self.kind,
            "service": self.service,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "files_done": self.files_done,
            "files_total": self.files_total,
            "releases": self.releases,
            "error": self.error,
            "created_at": self.created,
            "updated_at": self.updated,
            "canceling": self.canceling,
            "cancellable": self.status not in _NON_CANCELLABLE and not self.canceling,
        }

    def to_disk(self) -> dict:
        return {**self.public(), "user": self.user}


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

    def active(self, user: str | None = None) -> int:
        return sum(
            1 for j in self.jobs.values()
            if j.status not in TERMINAL and (user is None or j.user == user)
        )

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def recent(self, limit: int = 50, user: str | None = None) -> list[dict]:
        rows = [
            j for j in self.jobs.values()
            if user is None or j.user == user or j.user == "?"
        ]
        rows.sort(key=lambda j: j.created, reverse=True)
        return [j.public() for j in rows[:limit]]

    def add(self, url: str, mode: str, user: str, creds: dict) -> Job:
        job = Job(
            id=uuid.uuid4().hex[:12],
            url=security.redact(url),
            raw_url=url,
            mode=mode,
            user=user,
            creds=dict(creds or {}),
        )
        self.jobs[job.id] = job
        self.queue.put_nowait(job.id)
        self.save()
        return job

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.status in _NON_CANCELLABLE:
            return False
        job.cancel.set()
        if job.status == "queued":
            job.raw_url = ""
            job.creds = {}
            job._emit(status="canceled", canceling=False, detail=None)
            self.save()
        else:
            job._emit(canceling=True)
        return True

    def dismiss(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.status not in TERMINAL:
            return False
        self.jobs.pop(job_id, None)
        self.save()
        return True

    def prune(self, max_age_s: float = 14 * 24 * 3600) -> int:
        now = time.time()
        removed = 0
        for jid, j in list(self.jobs.items()):
            if j.status in TERMINAL and now - j.updated > max_age_s:
                self.jobs.pop(jid, None)
                removed += 1
        if removed:
            self.save()
        return removed

    def save(self) -> None:
        payload = [j.to_disk() for j in self.jobs.values()]
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except OSError:
            log.warning("could not persist job state", exc_info=True)

    def restore(self) -> None:
        changed = False
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    saved = json.load(f)
            except (OSError, ValueError):
                saved = []
            for row in saved:
                if not isinstance(row, dict) or "id" not in row:
                    continue
                if row.get("status") not in TERMINAL:
                    row = {
                        **row,
                        "status": "failed",
                        "error": "the import was interrupted by a restart; files may be partly in the library",
                    }
                    changed = True
                self.jobs[row["id"]] = Job(
                    id=row["id"],
                    url=security.redact(row.get("source_url", "")),
                    user=row.get("user", "?"),
                    creds={},
                    status=row["status"],
                    kind=row.get("kind"),
                    service=row.get("service"),
                    title=row.get("title"),
                    error=row.get("error"),
                    bytes_done=int(row.get("bytes_done") or 0),
                    bytes_total=int(row.get("bytes_total") or 0),
                    releases=row.get("releases", []),
                    created=row.get("created_at", 0),
                    updated=row.get("updated_at", 0),
                )
        # Remove any orphaned temp workdirs left behind by a crash/restart.
        if os.path.isdir(self.env.temp_root):
            for entry in os.listdir(self.env.temp_root):
                p = os.path.join(self.env.temp_root, entry)
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
        if changed:
            self.save()
        log.info("restored %d url jobs", len(self.jobs))


def _pinned_connector() -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(
        resolver=ssrf.PinnedResolver(),
        use_dns_cache=False,
        ttl_dns_cache=0,
        force_close=True,
    )


def _safe_name(name: str) -> str:
    name = os.path.basename(name) or "files"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(".") or "files"
    return name[:150]


def _ensure_audio_ext(path: str, ctype: str) -> str:
    """If a detected audio file lacks a recognized audio extension, append the inferred one."""
    ext = os.path.splitext(path)[1].lower()
    if ext in organize.AUDIO_EXT:
        return path
    inferred = detect.infer_ext(ctype, path, os.path.basename(path))
    if not inferred or inferred not in organize.AUDIO_EXT:
        return path
    stem = os.path.splitext(path)[0] if ext == ".bin" else path
    new_path = stem + inferred
    if new_path != path:
        os.replace(path, new_path)
    return new_path


def _check_cancel(job: Job) -> None:
    if job.cancel.is_set():
        raise fetch.Canceled()


async def _worker(env: Env, store: Store) -> None:
    while True:
        job_id = await store.queue.get()
        job = store.jobs.get(job_id)
        if job is None or job.status in TERMINAL:
            store.queue.task_done()
            continue
        await store.sema.acquire()
        try:
            await _run(env, store, job)
        finally:
            store.sema.release()
            store.queue.task_done()
            await asyncio.to_thread(_cleanup, env, job)


async def _run(env: Env, store: Store, job: Job) -> None:
    work = os.path.join(env.temp_root, job.id)
    os.makedirs(work, exist_ok=True)
    loop = asyncio.get_running_loop()
    try:
        _check_cancel(job)
        job._emit(status="validating")
        raw_url = job.raw_url or job.url
        is_streaming = (
            job.mode == "streaming"
            or (job.mode == "auto" and bool(streaming.match(raw_url)))
        )
        rip_warn: str | None = None
        if is_streaming:
            if not streaming.match(raw_url):
                raise ValueError("that link is not from a supported streaming service")
            rip_warn = await _run_streaming(env, store, job, work, raw_url)
        else:
            await _run_direct(env, store, job, work, raw_url)

        _check_cancel(job)
        job._emit(status="scanning", detail=None)
        store.save()

        def _on_stage(stage: str) -> None:
            loop.call_soon_threadsafe(lambda s=stage: job._emit(status=s))

        async with env.work_lock:
            _check_cancel(job)
            releases = await asyncio.to_thread(organize_bridge.ingest, work, env.library, _on_stage)

        job._emit(status="rescanning", releases=releases, detail=None)
        store.save()
        scan_warn = await env.scan(job.creds)
        warnings = [w for w in (rip_warn, scan_warn) if w]
        job._emit(status="done", error="; ".join(warnings) if warnings else None, canceling=False, detail=None)
    except fetch.Canceled:
        job._emit(status="canceled", canceling=False, detail=None)
    except (ssrf.Reject, archive.ZipError, html_listing.ListingError, ValueError, riper_client.RipperError) as e:
        job._emit(status="failed", error=str(e), canceling=False, detail=None)
    except Exception:
        log.exception("url job %s failed", job.id)
        job._emit(status="failed", error="the import failed; check the importer logs", canceling=False, detail=None)
    finally:
        job.raw_url = ""
        job.creds = {}
        store.save()


async def _run_direct(env: Env, store: Store, job: Job, work: str, raw_url: str) -> None:
    await ssrf.validate_async(raw_url)
    _check_cancel(job)
    job._emit(status="downloading")
    store.save()
    async with aiohttp.ClientSession(
        connector=_pinned_connector(),
        timeout=aiohttp.ClientTimeout(connect=CONNECT_S, sock_read=30),
    ) as http:
        top, ctype, final_url = await fetch.download(
            http, raw_url, work, job.cancel, job.progress, MAX_FILE_BYTES
        )
        _check_cancel(job)
        kind = detect.detect(ctype, os.path.basename(top), top)
        job._emit(kind=kind)
        if kind == detect.HTML:
            await _collect_listing(http, job, work, top, final_url)
        elif kind == detect.ARCHIVE:
            await _collect_archive(job, work, top)
        elif kind == detect.AUDIO:
            _ensure_audio_ext(top, ctype)
        else:
            raise ValueError("that link did not point to an audio file, zip archive, or file listing")


async def _run_streaming(env: Env, store: Store, job: Job, work: str, raw_url: str) -> str | None:
    svc = streaming.match(raw_url)
    job._emit(kind="streaming", service=svc, status="downloading", files_total=1, detail="Starting ripper")
    store.save()

    def _on_rip_progress(st: dict) -> None:
        changes: dict = {}
        if st.get("name"):
            artist = st.get("artist")
            changes["title"] = f"{artist} — {st['name']}" if artist else st["name"]
        if st.get("detail"):
            changes["detail"] = str(st["detail"])[:120]
        if "bytesDone" in st and st.get("bytesDone") is not None:
            changes["bytes_done"] = int(st["bytesDone"])
        if "bytesTotal" in st and st.get("bytesTotal") is not None:
            changes["bytes_total"] = int(st["bytesTotal"])
        if st.get("filesTotal"):
            changes["files_total"] = int(st["filesTotal"])
        if "filesDone" in st and st.get("filesDone") is not None:
            changes["files_done"] = int(st["filesDone"])
        if changes:
            job._emit(**changes)

    st = await riper_client.rip(raw_url, work, job.cancel, on_progress=_on_rip_progress)
    if st.get("status") == "canceled" or job.cancel.is_set():
        raise fetch.Canceled()
    if st.get("status") != "done":
        raise ValueError(st.get("error") or "the download did not finish")

    raw_files = st.get("files")
    if isinstance(raw_files, list) and raw_files:
        candidates = [f for f in raw_files if isinstance(f, str)]
    elif isinstance(st.get("file"), str):
        candidates = [st["file"]]
    else:
        candidates = []
    if not candidates:
        raise ValueError("the ripper did not return a downloaded file")

    real_work = os.path.realpath(work)
    valid_files: list[str] = []
    for ripped in candidates:
        real_file = os.path.realpath(ripped)
        if not real_file.startswith(real_work + os.sep) or not os.path.isfile(real_file):
            raise ValueError("the ripper returned an invalid file path")
        valid_files.append(real_file)

    total_sz = sum(os.path.getsize(f) for f in valid_files)
    job._emit(
        files_done=len(valid_files),
        files_total=max(job.files_total, len(valid_files)),
        bytes_done=max(job.bytes_done, total_sz),
        bytes_total=max(job.bytes_total, total_sz),
        detail=None,
    )
    extracted_any = False
    for real_file in valid_files:
        _check_cancel(job)
        kind = detect.detect("", os.path.basename(real_file), real_file)
        if kind == detect.ARCHIVE:
            await _collect_archive(job, os.path.dirname(real_file), real_file)
            extracted_any = True
        elif kind == detect.AUDIO:
            _ensure_audio_ext(real_file, "")
            extracted_any = True
    if not extracted_any:
        raise ValueError("the ripper did not produce a valid audio file or zip archive")
    warning = st.get("warning")
    return str(warning) if warning else None


async def _collect_listing(http, job: Job, work: str, listing_path: str, base_url: str) -> None:
    if os.path.getsize(listing_path) > html_listing.MAX_LISTING_BYTES:
        raise html_listing.ListingError("that page is too large to read as a listing")
    with open(listing_path, encoding="utf-8", errors="ignore") as f:
        html = f.read()
    links = await asyncio.to_thread(html_listing.extract, base_url, html)
    if not links:
        raise html_listing.ListingError("that page did not list any audio files")
    os.remove(listing_path)

    # Group all downloaded listing tracks into a single album directory named
    # after the listing path so untagged tracks stay together as one album.
    path_parts = [p for p in urlparse(base_url).path.split("/") if p]
    album_dir = _safe_name(unquote(path_parts[-1])) if path_parts else "listing"
    dest_dir = os.path.join(work, album_dir)
    os.makedirs(dest_dir, exist_ok=True)

    job._emit(files_total=len(links), files_done=0)
    total_bytes = 0
    for i, link in enumerate(links):
        _check_cancel(job)
        await ssrf.validate_async(link)
        remaining = MAX_TOTAL_BYTES - total_bytes
        if remaining <= 0:
            raise ValueError(f"listing exceeds the {MAX_TOTAL_BYTES / 1e9:.0f} GB total import limit")
        dl_path, ctype, _ = await fetch.download(
            http, link, dest_dir, job.cancel, job.progress, min(MAX_FILE_BYTES, remaining)
        )
        total_bytes += os.path.getsize(dl_path)
        _ensure_audio_ext(dl_path, ctype)
        job._emit(files_done=i + 1)


async def _collect_archive(job: Job, work: str, zip_path: str) -> None:
    _check_cancel(job)
    job._emit(status="extracting", detail=None)
    await asyncio.to_thread(
        archive.extract_recursive,
        zip_path,
        work,
        check_cancel=lambda: _check_cancel(job),
    )


def _cleanup(env: Env, job: Job) -> None:
    shutil.rmtree(os.path.join(env.temp_root, job.id), ignore_errors=True)


def worker_tasks(env: Env, store: Store, count: int = security.MAX_ACTIVE_JOBS) -> list[asyncio.Task]:
    """Restore persisted jobs and start background worker tasks for this loop."""
    store.restore()
    return [asyncio.create_task(_worker(env, store)) for _ in range(max(1, count))]


def worker_task(env: Env, store: Store) -> asyncio.Task:
    """Backwards-compatible single-task entry point."""
    store.restore()
    return asyncio.create_task(_worker(env, store))
