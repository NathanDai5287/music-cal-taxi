"""music.cal.taxi/import — drop folders, they land in a buffer, get batched
into the Navidrome library in the canonical layout, then one scan runs.

Auth: Navidrome's own login (admin only). The browser packs each drop into a
single tar and streams it in <100 MB pieces (Cloudflare's per-request cap);
the server only ever sees whole drops.
"""
from __future__ import annotations

import asyncio
import gzip
import ipaddress
import json
import logging
import os
import secrets
import shutil
import sys
import tarfile
import time
import uuid

import aiohttp
from aiohttp import web

import library
import organize
import url_import.api as url_api
from url_import import archive as url_archive
from url_import import jobs as url_jobs
from url_import import navidrome

LIBRARY = os.environ.get("LIBRARY", "/music")
TRASH = os.environ.get("TRASH", "/trash")
TRASH_DAYS = int(os.environ.get("TRASH_DAYS", "3"))
BUFFER = os.environ.get("BUFFER", "/buffer")
NAVIDROME = os.environ.get("NAVIDROME_URL", "http://navidrome:4533").rstrip("/")
PREFIX = "/import"
BATCH_QUIET_S = int(os.environ.get("BATCH_QUIET_S", "20"))  # wait for more drops before a batch
STALE_UPLOAD_S = 5 * 60  # an upload idle this long (tab closed) no longer holds back the batch
PAUSED_KEEP_S = 3 * 24 * 3600  # how long a paused partial upload waits to be resumed
MAX_CHUNK = 96 * 1024 * 1024
MAX_DROP = 50 * 1024**3
SESSION_TTL = 7 * 24 * 3600
COOKIE = "nd_import"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("importer")

sessions: dict[str, dict] = {}
drops: dict[str, dict] = {}
login_attempts: dict[str, list[float]] = {}
wake = asyncio.Event()

STATE = os.path.join(BUFFER, "state.json")


def save_state() -> None:
    """Persist drops to disk, stripping Subsonic credentials."""
    tmp = STATE + ".tmp"
    safe = {k: public(v) for k, v in drops.items()}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(safe, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, STATE)


def load_state() -> None:
    if not os.path.exists(STATE):
        return
    with open(STATE, encoding="utf-8") as f:
        drops.update(json.load(f))
    for d in list(drops.values()):
        d.setdefault("creds", {})
        if d["status"] == "processing":  # crashed mid-batch: redo it (moves are idempotent)
            d["status"] = "queued"
        elif d["status"] == "scanning":  # files are already in the library
            d["status"], d["error"] = "done", "scan interrupted by a restart; the hourly scan will pick it up"
        elif d["status"] == "uploading":
            # received is only persisted at create/commit; the bytes on disk are the truth
            try:
                d["received"] = min(os.path.getsize(tar_path(d["id"])), d["size"])
            except OSError:
                drops.pop(d["id"])
    save_state()
    log.info("restored %d drops", len(drops))


def tar_path(did: str) -> str:
    return os.path.join(BUFFER, did + ".tar")


def public(d: dict) -> dict:
    return {k: v for k, v in d.items() if k not in ("creds",)}


# ---------- auth ----------

def _is_trusted_proxy(remote: str | None) -> bool:
    if not remote:
        return False
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private


def client_ip(req: web.Request) -> str:
    if _is_trusted_proxy(req.remote):
        cf = req.headers.get("CF-Connecting-IP")
        if cf:
            return cf.strip()
    return req.remote or "?"


def session_of(req: web.Request) -> dict | None:
    s = sessions.get(req.cookies.get(COOKIE, ""))
    if s and s["expires"] > time.time():
        return s
    return None


@web.middleware
async def guard(req: web.Request, handler):
    path = req.path
    if path.startswith(PREFIX + "/api/") and path not in (PREFIX + "/api/login", PREFIX + "/api/me"):
        if not session_of(req):
            raise web.HTTPUnauthorized(text="login required")
        if req.method != "GET" and req.headers.get("X-Importer") != "1":
            raise web.HTTPForbidden(text="missing X-Importer header")  # CSRF guard
    resp = await handler(req)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


async def login(req: web.Request) -> web.Response:
    ip = client_ip(req)
    now = time.time()
    recent = [t for t in login_attempts.get(ip, []) if now - t < 300]
    if len(recent) >= 10:
        raise web.HTTPTooManyRequests(text="too many attempts, wait a few minutes")
    login_attempts[ip] = recent + [now]
    try:
        body = await req.json()
        assert isinstance(body, dict)
    except Exception:
        raise web.HTTPBadRequest(text="bad request")
    async with aiohttp.ClientSession() as http:
        async with http.post(f"{NAVIDROME}/auth/login",
                             json={"username": body.get("username", ""), "password": body.get("password", "")}) as r:
            if r.status != 200:
                raise web.HTTPUnauthorized(text="wrong username or password")
            nd = await r.json()
    if not nd.get("isAdmin"):
        raise web.HTTPForbidden(text="only Navidrome admins can import")
    sid = secrets.token_urlsafe(32)
    sessions[sid] = {
        "user": nd["username"],
        "creds": {"u": nd["username"], "t": nd.get("subsonicToken"), "s": nd.get("subsonicSalt")},
        "jwt": nd.get("token"),
        "expires": now + SESSION_TTL,
    }
    login_attempts.pop(ip, None)
    resp = web.json_response({"user": nd["username"]})
    resp.set_cookie(COOKIE, sid, max_age=SESSION_TTL, path=PREFIX, httponly=True,
                    secure=req.headers.get("X-Forwarded-Proto", req.scheme) == "https", samesite="Strict")
    return resp


async def logout(req: web.Request) -> web.Response:
    sessions.pop(req.cookies.get(COOKIE, ""), None)
    resp = web.json_response({})
    resp.del_cookie(COOKIE, path=PREFIX)
    return resp


async def me(req: web.Request) -> web.Response:
    s = session_of(req)
    return web.json_response({"user": s["user"] if s else None})


# ---------- uploads into the buffer ----------

async def create_drop(req: web.Request) -> web.Response:
    s = session_of(req)
    body = await req.json()
    size = int(body.get("size", 0))
    if not 0 < size <= MAX_DROP:
        raise web.HTTPBadRequest(text="bad size")
    fp = str(body.get("fingerprint", ""))[:128]
    if fp:  # same files dropped again after a reload / closed tab: continue that upload
        for d in drops.values():
            if d["status"] == "uploading" and d.get("fingerprint") == fp and d["size"] == size and d["user"] == s["user"]:
                d["touched"] = time.time()
                log.info("resuming drop %s at %d/%d", d["id"], d["received"], size)
                return web.json_response({**public(d), "resumed": True})
    free = shutil.disk_usage(BUFFER).free
    if size * 2.2 > free:  # tar + extracted copy
        raise web.HTTPInsufficientStorage(text="not enough space in the import buffer")
    did = uuid.uuid4().hex[:12]
    drops[did] = {
        "id": did, "name": str(body.get("name", "drop"))[:200], "size": size, "received": 0,
        "status": "uploading", "user": s["user"], "creds": s["creds"], "fingerprint": fp,
        "created": time.time(), "touched": time.time(), "releases": [], "error": None,
    }
    open(tar_path(did), "wb").close()
    save_state()
    return web.json_response(public(drops[did]))


async def put_chunk(req: web.Request) -> web.Response:
    d = drops.get(req.match_info["id"])
    if not d or d["status"] != "uploading":
        raise web.HTTPNotFound()
    offset = int(req.query.get("offset", "-1"))
    length = int(req.headers.get("Content-Length", "-1"))
    if length < 0 or length > MAX_CHUNK:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_CHUNK, actual_size=length)
    if offset + length <= d["received"]:  # client retried a piece we already have
        async for _ in req.content.iter_chunked(1 << 20):  # drain; req.read() caps at 1 MB
            pass
        return web.json_response({"received": d["received"]})
    if offset != d["received"] or offset + length > d["size"]:
        raise web.HTTPConflict(text=json.dumps({"received": d["received"]}), content_type="application/json")
    got = 0
    with open(tar_path(d["id"]), "r+b") as f:
        f.seek(offset)
        async for block in req.content.iter_chunked(1 << 20):
            f.write(block)
            got += len(block)
        f.truncate()
    if got != length:
        raise web.HTTPBadRequest(text="short body")
    d["received"] = offset + got
    d["touched"] = time.time()
    return web.json_response({"received": d["received"]})


async def commit_drop(req: web.Request) -> web.Response:
    d = drops.get(req.match_info["id"])
    if not d or d["status"] != "uploading":
        raise web.HTTPNotFound()
    if d["received"] != d["size"]:
        raise web.HTTPConflict(text=f"have {d['received']} of {d['size']} bytes")
    d["status"] = "queued"
    d["touched"] = time.time()
    save_state()
    wake.set()
    return web.json_response(public(d))


async def cancel_drop(req: web.Request) -> web.Response:
    d = drops.get(req.match_info["id"])
    if d and d["status"] in ("uploading", "queued", "done", "error"):
        drops.pop(d["id"])
        if os.path.exists(tar_path(d["id"])):
            os.remove(tar_path(d["id"]))
        save_state()
    return web.json_response({})


def status_payload(user: str | None = None) -> dict:
    items = sorted(drops.values(), key=lambda d: d["created"], reverse=True)[:50]
    return {
        "drops": [public(d) for d in items],
        "jobs": URL_STORE.recent(user=user),
        "batch_quiet_s": BATCH_QUIET_S,
        "now": time.time(),
    }


async def status(req: web.Request) -> web.Response:
    s = session_of(req)
    return web.json_response(status_payload(user=s["user"] if s else None))


# ---------- library: browse, soft-delete, restore ----------
#
# Deletes move files to TRASH (a sibling volume of the library) rather than
# unlinking them, then ask Navidrome to rescan and drop the rows it can no
# longer find. work_lock serializes that against the import batch worker so a
# delete can never run while a drop is being filed.

work_lock = asyncio.Lock()


def _bad(reason: str, status: int = 400) -> web.Response:
    return web.json_response({"error": reason}, status=status)


async def _body(req: web.Request) -> dict:
    try:
        body = await req.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad request")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="bad request")
    return body


async def library_list(req: web.Request) -> web.Response:
    async with work_lock:
        rows = await asyncio.to_thread(library.albums, LIBRARY)
        trashed = await asyncio.to_thread(library.trash_list, TRASH, TRASH_DAYS)
    return web.json_response({"albums": rows, "trash": trashed, "trash_days": TRASH_DAYS})


async def library_album(req: web.Request) -> web.Response:
    name = req.query.get("name", "")
    try:
        detail = await asyncio.to_thread(library.album_detail, LIBRARY, name)
    except ValueError:
        raise web.HTTPNotFound(text="no such album")
    except OSError:  # deleted between the lookup and the listing
        raise web.HTTPNotFound(text="no such album")
    return web.json_response(detail)


async def library_cover(req: web.Request) -> web.Response:
    name = req.query.get("album", "")
    try:
        path = await asyncio.to_thread(library.cover_path, LIBRARY, name)
    except (ValueError, OSError):
        raise web.HTTPNotFound()
    if not path:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=300"})


async def _settle(removed: list[str], s: dict) -> str | None:
    """Rescan, then drop the rows Navidrome can no longer see.

    Called after work_lock is released: a scan of a real library takes far
    longer than the move, and holding the lock across it would stall imports and
    every other library request.
    """
    err = await scan_library(s["creds"])
    if err:
        return f"{err}. It may stay listed until the next successful scan."
    return await purge_missing(s.get("jwt"), removed)


async def library_delete(req: web.Request) -> web.Response:
    s = session_of(req)
    body = await _body(req)
    album = str(body.get("album", ""))
    track = str(body.get("track", "") or "")
    async with work_lock:
        try:
            if track:
                meta = await asyncio.to_thread(library.trash_track, LIBRARY, TRASH, album, track, s["user"])
                note = f"Removed {track}"
                if meta.get("album_left_empty"):
                    note = f"Removed {track}, the album's last track; the whole album is in the trash"
            else:
                meta = await asyncio.to_thread(library.trash_album, LIBRARY, TRASH, album, s["user"])
                note = f"Moved {meta['name']} to the trash"
        except ValueError as e:
            return _bad(str(e), 404)
        except OSError as e:
            log.warning("trash move failed: %s", e)
            return _bad("could not move it to the trash; check the importer logs", 500)
    warn = await _settle(meta.get("removed") or [], s)
    return web.json_response({"ok": True, "note": note, "entry": meta, "warning": warn})


async def library_restore(req: web.Request) -> web.Response:
    s = session_of(req)
    body = await _body(req)
    tid = str(body.get("id", ""))
    async with work_lock:
        try:
            meta = await asyncio.to_thread(library.restore, TRASH, LIBRARY, tid)
        except ValueError as e:
            return _bad(str(e), 404)
        except OSError as e:
            log.warning("restore failed: %s", e)
            return _bad("could not restore it; check the importer logs", 500)
    err = await scan_library(s["creds"])
    return web.json_response({"ok": True, "note": f"Restored {meta.get('name', 'it')}",
                              "warning": err})


async def library_purge(req: web.Request) -> web.Response:
    body = await _body(req)
    tid = str(body.get("id", ""))
    async with work_lock:
        try:
            meta = await asyncio.to_thread(library.purge, TRASH, tid)
        except ValueError as e:
            return _bad(str(e), 404)
    return web.json_response({"ok": True, "note": f"Deleted {meta.get('name', 'it')} for good"})


# ---------- batch worker ----------

def expand_zips(root: str) -> None:
    """Safely unpack every .zip in the drop (nested zips too) next to where it was."""
    url_archive.expand_nested(root, max_depth=3, budget=url_archive.Budget(max_total=MAX_DROP))


def import_drop(d: dict) -> list[dict]:
    """Extract one drop and move its releases into the library (blocking)."""
    work = os.path.join(BUFFER, "work", d["id"])
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    try:
        with tarfile.open(tar_path(d["id"])) as tf:
            tf.extractall(work, filter="data")  # refuses ../ paths, links out, devices
        expand_zips(work)
        releases = organize.scan(work)
        if not releases:
            raise ValueError("no audio files found in this drop")
        summary = [
            {
                "folder": r.folder,
                "album": r.tracks[0].album if r.tracks else r.folder,
                "artist": r.tracks[0].album_artist if r.tracks else "",
                "tracks": len(r.tracks),
                "track_title": r.tracks[0].title if len(r.tracks) == 1 else "",
            }
            for r in releases
        ]
        moves = organize.plan(releases, library=LIBRARY)
        organize.apply(moves, LIBRARY)
        return summary
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def scan_library(creds: dict) -> str | None:
    """Ask Navidrome to scan and wait for it. Delegates to the shared client."""
    return await navidrome.scan(creds)


def _norm(path: str) -> str:
    """A music-folder-relative path with forward slashes.

    Navidrome reports media_file.path relative to ND_MUSICFOLDER (verified
    against the live DB), but tolerate an absolute form or a Windows drive
    prefix so a config change can't silently break the match.
    """
    p = str(path or "").replace("\\", "/").strip()
    root = "/" + LIBRARY.strip("/") + "/"
    # Match the music-folder prefix case-insensitively: the container root is
    # /music, but a path may come back as .../Music/... from the host side.
    at = p.lower().find(root.lower())
    if at >= 0:
        p = p[at + len(root):]
    return p.strip("/")


async def purge_missing(jwt: str | None, removed: list[str]) -> str | None:
    """Drop Navidrome's rows for exactly the files that just left the library.

    A rescan flags moved files as missing but keeps their rows, so without this
    the album stays listed. `removed` is the exact set of paths (relative to the
    music folder) that this delete took, so rows for anything else - other
    albums, or files that went missing earlier for unrelated reasons - are left
    alone. Matching on an exact set also means a mis-mounted /music can never
    turn into a purge of the whole index.
    """
    if not jwt:
        return "signed in without a Navidrome token; it will clear next time you sign in and remove something"
    wanted = {_norm(p) for p in removed if p}
    if not wanted:
        return None
    headers = {"X-ND-Authorization": f"Bearer {jwt}"}
    purged = 0
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
            ids: list[str] = []
            start = 0
            while True:  # page through the missing list rather than assume it fits
                async with http.get(f"{NAVIDROME}/api/missing", headers=headers,
                                    params={"_start": str(start), "_end": str(start + 500),
                                            "_sort": "id", "_order": "ASC"}) as r:
                    if r.status == 401:
                        return "Navidrome rejected the saved token; sign in again and remove it once more to clear it"
                    if r.status != 200:
                        return f"could not list missing files ({r.status})"
                    rows = await r.json(content_type=None)
                if not isinstance(rows, list) or not rows:
                    break
                for m in rows:
                    if isinstance(m, dict) and "id" in m and _norm(m.get("path")) in wanted:
                        ids.append(m["id"])
                if len(rows) < 500:
                    break
                start += 500
                if start > 50000:  # a runaway guard, not an expected path
                    break
            if not ids:
                return None
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                async with http.delete(f"{NAVIDROME}/api/missing", headers=headers,
                                       params=[("id", x) for x in chunk]) as r:
                    if r.status == 401:
                        return "Navidrome rejected the saved token; sign in again and remove it once more to clear it"
                    if r.status >= 400:
                        return f"could not clear it from Navidrome ({r.status})"
                purged += len(chunk)
            log.info("purged %d missing rows", purged)
            return None
    except Exception as e:
        return f"clearing it from Navidrome failed: {e}"


async def batch_worker() -> None:
    while True:
        await wake.wait()
        wake.clear()
        # Let the buffer fill: wait until no new commits for BATCH_QUIET_S and
        # nothing (recently active) is still uploading.
        while True:
            now = time.time()
            queued = [d for d in drops.values() if d["status"] == "queued"]
            uploading = [d for d in drops.values() if d["status"] == "uploading" and now - d["touched"] < STALE_UPLOAD_S]
            last = max((d["touched"] for d in queued), default=0)
            if queued and not uploading and now - last >= BATCH_QUIET_S:
                break
            if not queued:
                break
            await asyncio.sleep(2)
        batch = [d for d in drops.values() if d["status"] == "queued"]
        if not batch:
            continue
        log.info("batch of %d drops", len(batch))
        ok = []
        async with work_lock:  # never file imports while a delete/restore is moving files
            for d in batch:
                d["status"] = "processing"
            save_state()
            for d in batch:
                try:
                    d["releases"] = await asyncio.to_thread(import_drop, d)
                    ok.append(d)
                    os.remove(tar_path(d["id"]))
                except Exception as e:
                    log.exception("drop %s failed", d["id"])
                    d["status"], d["error"] = "error", str(e)
                save_state()
            if ok:
                for d in ok:
                    d["status"] = "scanning"
                save_state()
        # Release work_lock before awaiting the slow Navidrome rescan so
        # library browsing, deletes, and URL imports are not stalled.
        if ok:
            err = await scan_library(ok[-1].get("creds") or {})
            for d in ok:
                d["status"], d["error"], d["finished"] = "done", err, time.time()
            save_state()


async def janitor() -> None:
    """Drop abandoned uploads, old finished entries, stale login attempts, and expired trash."""
    while True:
        await asyncio.sleep(600)
        now = time.time()
        for d in list(drops.values()):
            dead_upload = d["status"] == "uploading" and now - d["touched"] > PAUSED_KEEP_S
            old = d["status"] in ("done", "error") and now - d["touched"] > 14 * 24 * 3600
            if dead_upload or old:
                drops.pop(d["id"])
                if os.path.exists(tar_path(d["id"])):
                    os.remove(tar_path(d["id"]))
        for sid, s in list(sessions.items()):
            if s["expires"] < now:
                sessions.pop(sid)
        for ip, times in list(login_attempts.items()):
            fresh = [t for t in times if now - t < 300]
            if fresh:
                login_attempts[ip] = fresh
            else:
                login_attempts.pop(ip, None)
        URL_STORE.prune()
        save_state()
        try:
            stale = await asyncio.to_thread(library.expired, TRASH, TRASH_DAYS)
        except Exception:
            log.exception("trash scan failed")
            continue
        for e in stale:
            try:
                async with work_lock:
                    await asyncio.to_thread(library.purge, TRASH, e["id"])
                log.info("auto-deleted %s after %d days in the trash", e.get("name"), TRASH_DAYS)
            except ValueError:
                continue  # restored, and purged, from under us
            except OSError:
                log.exception("could not purge trash entry %s", e["id"])


# ---------- app ----------

STATIC = os.path.join(os.path.dirname(__file__), "static")
with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as _f:
    PAGE = _f.read()
FONTS = {}
for _n in os.listdir(os.path.join(STATIC, "fonts")):
    with open(os.path.join(STATIC, "fonts", _n), "rb") as _f:
        FONTS[_n] = _f.read()


async def index(req: web.Request) -> web.Response:
    """The page, with the session and import list baked in so the browser can
    draw the finished screen from this one response."""
    s = session_of(req)
    boot = {
        "user": s["user"] if s else None,
        "status": status_payload(user=s["user"]) if s else None,
        "t": time.time(),
    }
    js = json.dumps(boot).replace("<", chr(92) + "u003c")  # a name like "</script>" can't end the tag early
    html = PAGE.replace("<!--BOOT-->", f"<script>window.BOOT={js}</script>", 1).encode()
    headers = {
        "Cache-Control": "no-store",
        "Content-Type": "text/html; charset=utf-8",
        "Vary": "Accept-Encoding",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self'; connect-src 'self'; frame-ancestors 'none'"
        ),
    }
    if "gzip" in req.headers.get("Accept-Encoding", ""):
        html = gzip.compress(html, 6)
        headers["Content-Encoding"] = "gzip"
    return web.Response(body=html, headers=headers)


async def service_worker(req: web.Request) -> web.Response:
    return web.FileResponse(os.path.join(STATIC, "sw.js"), headers={"Cache-Control": "no-cache", "Content-Type": "text/javascript"})


async def font(req: web.Request) -> web.Response:
    data = FONTS.get(req.match_info["name"])
    if data is None:
        raise web.HTTPNotFound()
    return web.Response(body=data, headers={"Content-Type": "font/woff2", "Cache-Control": "public, max-age=31536000, immutable"})


async def to_slash(req: web.Request) -> web.Response:
    raise web.HTTPFound(PREFIX + "/")


URL_ENV = url_jobs.Env(library=LIBRARY, temp_root=os.path.join(BUFFER, "url"),
                       work_lock=work_lock, expand=expand_zips, scan=scan_library)
URL_STORE = url_jobs.Store(URL_ENV)


async def on_start(app: web.Application) -> None:
    os.makedirs(os.path.join(BUFFER, "work"), exist_ok=True)
    load_state()
    app["tasks"] = [
        asyncio.create_task(batch_worker()),
        asyncio.create_task(janitor()),
        *url_jobs.worker_tasks(URL_ENV, URL_STORE),
    ]
    if any(d["status"] == "queued" for d in drops.values()):
        wake.set()


async def on_cleanup(app: web.Application) -> None:
    tasks = app.get("tasks") or []
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def make_app() -> web.Application:
    app = web.Application(middlewares=[guard])
    app.add_routes([
        web.get(PREFIX, to_slash),
        web.get(PREFIX + "/", index),
        web.get(PREFIX + "/fonts/{name}", font),
        web.get(PREFIX + "/sw.js", service_worker),
        web.post(PREFIX + "/api/login", login),
        web.post(PREFIX + "/api/logout", logout),
        web.get(PREFIX + "/api/me", me),
        web.post(PREFIX + "/api/drops", create_drop),
        web.put(PREFIX + "/api/drops/{id}", put_chunk),
        web.post(PREFIX + "/api/drops/{id}/commit", commit_drop),
        web.delete(PREFIX + "/api/drops/{id}", cancel_drop),
        web.get(PREFIX + "/api/status", status),
        web.get(PREFIX + "/api/library", library_list),
        web.get(PREFIX + "/api/library/album", library_album),
        web.get(PREFIX + "/api/library/cover", library_cover),
        web.post(PREFIX + "/api/library/delete", library_delete),
        web.post(PREFIX + "/api/library/restore", library_restore),
        web.post(PREFIX + "/api/library/purge", library_purge),
    ])
    url_api.register(app, URL_ENV, URL_STORE, session_of)
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_cleanup)
    return app


def reorganize(library: str, dry_run: bool) -> None:
    """One-off: bring every existing release folder into the canonical layout."""
    releases = organize.scan(library)
    moves = organize.plan(releases)
    organize.apply(moves, library, dry_run=dry_run)
    canonical = {r.folder.lower() for r in releases}
    for name in sorted(os.listdir(library)):
        p = os.path.join(library, name)
        if os.path.isdir(p) and name.lower() not in canonical:
            left = organize.prune(p, keep_root=False, dry_run=dry_run)
            for f in left:
                log.warning("left behind (not audio/lyrics/cover): %s", f)
    print(f"{len(releases)} releases, {len(moves)} files {'checked (dry run)' if dry_run else 'in place'}")


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "reorganize":
        reorganize(LIBRARY if len(sys.argv) < 3 or sys.argv[2].startswith("--") else sys.argv[2],
                   dry_run="--apply" not in sys.argv)
    else:
        web.run_app(make_app(), port=int(os.environ.get("PORT", "4534")), access_log=None)
