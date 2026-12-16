"""Library browsing and soft-delete for the web importer.

Releases live flat in the library root as "<Album> - <AlbumArtist>/". Deleting
an album or a track moves it to the trash folder instead of unlinking it, so a
mistake stays reversible for TRASH_DAYS days; the janitor in app.py purges
anything older. Nothing here rewrites tags or filenames, so a restore is only a
move back.

The trash must sit on the same filesystem as the library (docker-compose mounts
it as a sibling of /music). On another volume every delete would become a full
copy, and a trash folder inside /music would get re-indexed by Navidrome.

Two invariants worth keeping in mind when editing this file:

* An entry is written to disk *before* anything is moved into it, so an
  interrupted delete leaves a visible, restorable entry rather than files
  stranded in a folder nothing lists.
* Names arriving from the browser are only ever used after an exact match
  against the real directory listing. Normalising them instead (NFC, trimming)
  would let two different spellings address the same folder, and a delete
  could then hit the wrong album.
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import time
import unicodedata
import uuid

import mutagen

import organize

log = logging.getLogger("library")

TRASH_DAYS = 3
LYRIC_EXT = ".lrc"
# NTFS treats these as device names, so a folder by that name is unusable.
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
MAX_DEPTH = 8

# Reading tags is the slow part of listing; the library changes rarely, so cache
# by (path, mtime) and rebuild wholesale when it grows.
_tags_cache: dict[tuple[str, float], dict] = {}


def _first(tags, key: str) -> str:
    try:
        v = tags.get(key)
    except Exception:
        return ""
    if not v:
        return ""
    return str(v[0]).strip()


def tags(path: str) -> dict:
    if not path:
        return {}
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (path, st.st_mtime)
    hit = _tags_cache.get(key)
    if hit is not None:
        return hit
    try:
        t = mutagen.File(path, easy=True) or {}
    except Exception as e:
        log.warning("cannot read tags of %s: %s", path, e)
        t = {}
    info = getattr(t, "info", None)
    out = {
        "title": _first(t, "title"),
        "album": _first(t, "album"),
        "artist": _first(t, "artist"),
        "albumartist": _first(t, "albumartist"),
        "disc": _first(t, "discnumber"),
        "track": _first(t, "tracknumber"),
        "length": round(float(getattr(info, "length", 0) or 0), 1),
    }
    if len(_tags_cache) > 5000:
        _tags_cache.clear()
    _tags_cache[key] = out
    return out


# ---------- path safety ----------

def _component(name: str) -> str:
    """One path segment, as it exists on disk.

    Deliberately does not normalise: the caller must pass the exact spelling,
    and callers below confirm it against a real directory listing.
    """
    name = str(name or "")
    if not name or name in (".", "..") or not name.strip("."):
        raise ValueError("bad name")
    if name != os.path.basename(name) or "/" in name or "\\" in name or "\x00" in name:
        raise ValueError("bad name")
    if name != name.rstrip(" ."):  # NTFS silently drops a trailing dot or space
        raise ValueError("bad name")
    if name.split(".")[0].upper() in RESERVED:
        raise ValueError("bad name")
    return name


def _parts(name: str) -> list[str]:
    """A relative path inside an album, as validated segments."""
    raw = str(name or "").replace("\\", "/").split("/")
    if not raw or len(raw) > MAX_DEPTH or any(p in ("", ".", "..") for p in raw):
        raise ValueError("bad name")
    return [_component(p) for p in raw]


def _inside(path: str, root: str) -> bool:
    """True when `path` really sits under `root`, following symlinks."""
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)
    except (ValueError, OSError):
        return False


def _exact(root: str, name: str) -> str:
    """The real path of `name` directly under `root`, only if it exists verbatim."""
    name = _component(name)
    try:
        entries = os.listdir(root)
    except OSError:
        raise ValueError("no such entry")
    if name not in entries:
        raise ValueError("no such entry")
    path = os.path.join(root, name)
    if not _inside(path, root) or not os.path.isdir(path):
        raise ValueError("no such entry")
    return os.path.realpath(path)


def album_dir(library: str, album: str) -> str:
    return _exact(library, album)


def track_path(library: str, album: str, name: str) -> str:
    d = album_dir(library, album)
    path = os.path.join(d, *_parts(name))
    if not _inside(path, d) or not os.path.isfile(path):
        raise ValueError("no such track")
    return path


def _split_folder(name: str) -> tuple[str, str]:
    """"Album - Artist" -> ("Album", "Artist"). The importer writes this shape."""
    if " - " in name:
        album, _, artist = name.rpartition(" - ")
        return album, artist
    return name, ""


def _measure(path: str) -> tuple[int, int]:
    """Bytes and file count under a path."""
    if os.path.isfile(path):
        try:
            return os.path.getsize(path), 1
        except OSError:
            return 0, 1
    total = count = 0
    for dp, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
            count += 1
    return total, count


def audio_files(root: str) -> list[str]:
    """Every audio file under root, recursively (box sets use CD1/ subfolders)."""
    out = []
    for dp, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if not f.startswith(".") and os.path.splitext(f)[1].lower() in organize.AUDIO_EXT:
                out.append(os.path.join(dp, f))
    return out


def _rel(path: str, root: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


# ---------- browsing ----------

def albums(library: str) -> list[dict]:
    """Every release folder in the library, with what the UI needs to show it."""
    try:
        names = sorted(os.listdir(library))
    except OSError as e:
        log.warning("cannot list library %s: %s", library, e)
        return []
    out = []
    for name in names:
        if name.startswith("."):
            continue
        d = os.path.join(library, name)
        if not os.path.isdir(d) or os.path.islink(d):
            continue
        audio, cover, size = [], None, 0
        for dp, dirs, files in os.walk(d):
            dirs[:] = [x for x in dirs if not x.startswith(".")]
            for f in sorted(files):
                if f.startswith("."):
                    continue
                p = os.path.join(dp, f)
                ext = os.path.splitext(f)[1].lower()
                if ext in organize.AUDIO_EXT:
                    audio.append(p)
                elif ext in organize.IMAGE_EXT and os.path.splitext(f)[0].lower() in organize.COVER_NAMES:
                    cover = cover or p
                try:
                    size += os.path.getsize(p)
                except OSError:
                    pass
        t = tags(audio[0]) if audio else {}
        fallback_album, fallback_artist = _split_folder(name)
        try:
            modified = int(os.path.getmtime(d))
        except OSError:
            modified = 0
        out.append({
            "name": name,
            "album": t.get("album") or fallback_album,
            "artist": t.get("albumartist") or t.get("artist") or fallback_artist,
            "tracks": len(audio),
            "size": size,
            "cover": bool(cover),
            "modified": modified,
            "formats": sorted({os.path.splitext(p)[1].lstrip(".").upper() for p in audio if p}),
        })
    out.sort(key=lambda a: (a["artist"].casefold(), a["album"].casefold(), a["name"].casefold()))
    return out


def album_detail(library: str, album: str) -> dict:
    """One album's tracks in play order. Names are relative to the album folder."""
    d = album_dir(library, album)
    rows = []
    for p in audio_files(d):
        f = _rel(p, d)
        t = tags(p)
        disc = organize._num(t.get("disc", ""))[0] or 1
        number = organize._num(t.get("track", ""))[0] or 0
        try:
            size = os.path.getsize(p)
        except OSError:
            size = 0
        rows.append({
            "name": f,
            "title": t.get("title") or os.path.splitext(os.path.basename(f))[0],
            "disc": disc,
            "track": number,
            "length": t.get("length") or 0,
            "size": size,
            "lyrics": os.path.exists(os.path.splitext(p)[0] + LYRIC_EXT),
        })
    rows.sort(key=lambda r: (r["disc"], r["track"] or 10**6, r["name"].casefold()))
    fallback_album, fallback_artist = _split_folder(album)
    first = tags(os.path.join(d, *_parts(rows[0]["name"]))) if rows else {}
    meta = {
        "name": album,
        "album": first.get("album") or fallback_album,
        "artist": first.get("albumartist") or first.get("artist") or fallback_artist,
        "tracks": len(rows),
    }
    return {"album": meta, "tracks": rows}


def cover_path(library: str, album: str) -> str | None:
    d = album_dir(library, album)
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return None
    for f in names:
        stem, ext = os.path.splitext(f)
        if ext.lower() not in organize.IMAGE_EXT or stem.lower() not in organize.COVER_NAMES:
            continue
        p = os.path.join(d, f)
        # Same check as track_path: a cover symlinked out of the album isn't ours.
        if _inside(p, d) and os.path.isfile(p):
            return p
    return None


# ---------- trash ----------

def _entry(library_root: str, tid: str) -> str:
    return _exact(library_root, tid)


def _write_meta(d: str, meta: dict) -> None:
    tmp = os.path.join(d, "meta.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    os.replace(tmp, os.path.join(d, "meta.json"))


def _new_entry(root: str, kind: str, name: str, album: str | None, user: str) -> tuple[str, dict]:
    """Create the entry and its meta BEFORE anything moves into it.

    If the move then fails or the process dies, the entry still exists with a
    state of "moving", so it shows up in the trash (restorable) instead of
    hiding the files in a folder nothing lists.
    """
    os.makedirs(root, exist_ok=True)
    tid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    d = os.path.join(root, tid)
    os.makedirs(os.path.join(d, "payload"))
    meta = {
        "id": tid,
        "kind": kind,
        "name": name,
        "album": album,
        "deleted_at": time.time(),
        "user": user,
        "state": "moving",
        "files": 0,
        "size": 0,
        "removed": [],
    }
    _write_meta(d, meta)
    return d, meta


def _finish(d: str, meta: dict) -> dict:
    meta["size"], meta["files"] = _measure(os.path.join(d, "payload"))
    meta["state"] = "ready"
    _write_meta(d, meta)
    return meta


def trash_album(library: str, root: str, album: str, user: str) -> dict:
    src = album_dir(library, album)
    name = os.path.basename(src)
    removed = [_rel(p, library) for p in audio_files(src)]
    d, meta = _new_entry(root, "album", name, None, user)
    shutil.move(src, os.path.join(d, "payload", name))
    meta["removed"] = removed
    meta = _finish(d, meta)
    log.info("trashed album %s (%d files, %d bytes)", name, meta["files"], meta["size"])
    return meta


def trash_track(library: str, root: str, album: str, name: str, user: str) -> dict:
    src = track_path(library, album, name)
    d = album_dir(library, album)
    album_name = os.path.basename(d)
    removed = [_rel(src, library)]
    entry, meta = _new_entry(root, "track", _rel(src, d), album_name, user)
    payload = os.path.join(entry, "payload")
    # Keep the .lrc beside its audio, and mirror any subfolder of a box set.
    rel_dir = os.path.dirname(_rel(src, d))
    if rel_dir:
        os.makedirs(os.path.join(payload, *rel_dir.split("/")), exist_ok=True)
    shutil.move(src, os.path.join(payload, *_rel(src, d).split("/")))
    lrc = os.path.splitext(src)[0] + LYRIC_EXT
    if os.path.exists(lrc):
        shutil.move(lrc, os.path.join(payload, *_rel(lrc, d).split("/")))
        removed.append(_rel(lrc, library))
    # An album folder left holding nothing but a cover isn't worth keeping.
    if not audio_files(d):
        leftover = os.path.join(payload, album_name)
        os.makedirs(os.path.dirname(leftover), exist_ok=True)
        removed += [_rel(p, library) for p in _walk_files(d)]
        shutil.move(d, leftover)
        meta["album_left_empty"] = True
        log.info("track %s was the last one; filed the album folder with it", name)
    meta["removed"] = removed
    meta = _finish(entry, meta)
    log.info("trashed track %s from %s", name, album_name)
    return meta


def _walk_files(root: str) -> list[str]:
    out = []
    for dp, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        out += [os.path.join(dp, f) for f in files if not f.startswith(".")]
    return out


def trash_list(root: str, days: int = TRASH_DAYS) -> list[dict]:
    """Every entry in the trash, including ones with no readable meta.

    A meta-less folder is what an interrupted delete or an older entry looks
    like. Reporting it (rather than skipping it) keeps its files recoverable and
    lets the janitor eventually collect it.
    """
    out = []
    try:
        ids = sorted(os.listdir(root))
    except OSError:
        return out
    now = time.time()
    for tid in ids:
        if tid.startswith("."):
            continue
        d = os.path.join(root, tid)
        if not os.path.isdir(d):
            continue
        meta: dict = {}
        meta_path = os.path.join(d, "meta.json")
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    meta = loaded
            except Exception as e:
                log.warning("unreadable trash entry %s: %s", tid, e)
        if not meta:
            payload = os.path.join(d, "payload")
            try:
                deleted = os.path.getmtime(d)
            except OSError:
                deleted = 0
            meta = {"kind": "orphan", "name": tid, "album": None, "deleted_at": deleted, "state": "orphan"}
            meta["size"], meta["files"] = _measure(payload if os.path.isdir(payload) else d)
        meta["id"] = tid
        meta.setdefault("state", "ready")
        deleted = float(meta.get("deleted_at") or 0)
        meta["expires_at"] = deleted + days * 86400 if deleted else 0
        # Round up: an entry with 71 hours left should read "3 days", not "2".
        left = (meta["expires_at"] - now) / 86400 if deleted else 0
        meta["days_left"] = max(0, math.ceil(left))
        out.append(meta)
    out.sort(key=lambda m: m.get("deleted_at") or 0, reverse=True)
    return out


RESTORED = " (restored)"


def _suffix(path: str) -> str:
    """path, or "path (restored)", "path (restored 2)", ... if taken."""
    if not os.path.exists(path):
        return path
    parent, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    n = 2
    while True:
        cand = os.path.join(parent, f"{stem}{RESTORED if n == 2 else f'{RESTORED} {n}'}{ext}")
        if not os.path.exists(cand):
            return cand
        n += 1


def _suffix_dir(path: str) -> str:
    """Like _suffix but for a folder: the whole name is the stem, dots included."""
    if not os.path.exists(path):
        return path
    parent, name = os.path.split(path)
    n = 2
    while True:
        cand = os.path.join(parent, f"{name}{RESTORED if n == 2 else f'{RESTORED} {n}'}")
        if not os.path.exists(cand):
            return cand
        n += 1


def _album_entry_for(root: str, album: str, skip: str) -> dict | None:
    """A trashed album folder with this name, so a track can rejoin it."""
    for e in trash_list(root):
        if e["id"] != skip and e.get("kind") == "album" and e.get("name") == album:
            return e
    return None


def _restore_track(payload: str, library: str, meta: dict, root: str) -> dict:
    album = str(meta.get("album") or "")
    if not album:
        raise ValueError("that entry has no album to restore into")
    items = _walk_files(payload)
    if not items:
        raise ValueError("that trash entry is empty")

    # If the whole album is also in the trash, put the track back inside that
    # entry instead of recreating a stub album folder, which would split it.
    sibling = _album_entry_for(root, album, meta["id"])
    if sibling:
        target = os.path.join(root, sibling["id"], "payload", album)
        for src in items:
            rel = _rel(src, payload)
            dest = os.path.join(target, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(src, _suffix(dest) if os.path.exists(dest) else dest)
        sibling["size"], sibling["files"] = _measure(os.path.join(root, sibling["id"], "payload"))
        _write_meta(os.path.join(root, sibling["id"]), sibling)
        log.info("restored track %s into trashed album %s", meta.get("name"), album)
        return meta

    home = _exact_album(library, album)
    created = not os.path.exists(home)
    os.makedirs(home, exist_ok=True)
    try:
        # Rename per stem so an audio file and its lyrics never separate.
        audio = [p for p in items if os.path.splitext(p)[1].lower() in organize.AUDIO_EXT]
        moved: set[str] = set()
        for src in sorted(audio):
            stem = os.path.splitext(src)[0]
            rel = _rel(src, payload)
            dest = _suffix(os.path.join(home, *rel.split("/")))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(src, dest)
            moved.add(src)
            new_stem = os.path.splitext(dest)[0]
            for sib in items:
                if sib in moved or os.path.splitext(sib)[0] != stem:
                    continue
                if os.path.isdir(sib):
                    continue
                shutil.move(sib, new_stem + os.path.splitext(sib)[1])
                moved.add(sib)
        for src in items:
            if src in moved:
                continue
            rel = _rel(src, payload)
            dest = os.path.join(home, *rel.split("/"))
            if os.path.isdir(src):
                shutil.move(src, _suffix_dir(dest))
            else:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(src, _suffix(dest))
    except Exception:
        if created:
            try:
                if not _walk_files(home) and not os.listdir(home):
                    os.rmdir(home)
            except OSError:
                pass
        raise
    return meta


def _exact_album(library: str, album: str) -> str:
    """The album folder's path, which may not exist yet (for a restore target)."""
    album = _component(album)
    path = os.path.join(library, album)
    if not _inside(path, library):
        raise ValueError("bad album")
    return path


def restore(root: str, library: str, tid: str) -> dict:
    d = _entry(root, tid)
    meta: dict = {}
    meta_path = os.path.join(d, "meta.json")
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            meta = {}
    payload = os.path.join(d, "payload")
    if not os.path.isdir(payload):
        raise ValueError("that trash entry is empty")
    kind = meta.get("kind")

    if kind == "track":
        _restore_track(payload, library, meta, root)
    else:
        # album (or an orphan entry with no meta): put the payload back at the root
        items = [f for f in sorted(os.listdir(payload)) if not f.startswith(".")]
        if not items:
            raise ValueError("that trash entry is empty")
        for f in items:
            src = os.path.join(payload, f)
            dest = os.path.join(library, f)
            shutil.move(src, _suffix_dir(dest) if os.path.isdir(src) else _suffix(dest))

    log.info("restored %s %s", kind or "entry", meta.get("name"))
    shutil.rmtree(d)
    return meta


def purge(root: str, tid: str) -> dict:
    d = _entry(root, tid)
    meta: dict = {}
    meta_path = os.path.join(d, "meta.json")
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            pass
    shutil.rmtree(d)  # let a failure surface: reporting success would strand the files
    if os.path.exists(d):
        raise OSError(f"could not remove {tid}")
    log.info("purged trash entry %s", tid)
    return meta


def expired(root: str, days: int = TRASH_DAYS) -> list[dict]:
    """Entries old enough to purge. An entry of unknown age is kept."""
    cutoff = time.time() - days * 86400
    out = []
    for e in trash_list(root, days):
        deleted = float(e.get("deleted_at") or 0)
        if deleted and deleted < cutoff:  # 0 means unknown: never guess and delete
            out.append(e)
    return out
