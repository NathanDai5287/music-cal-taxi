"""Independent checks of the specific bugs the reviewers reported.

Each case asserts the FIXED behavior directly, so a regression shows up as a
named failure rather than as a passing self-consistent test suite.

Run: python importer/tests/test_review_findings.py
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

IMPORTER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, IMPORTER)

fails = []


def check(label, cond):
    print(("PASS  " if cond else "FAIL  ") + label)
    if not cond:
        fails.append(label)


ROOT = tempfile.mkdtemp(prefix="review-")
LIB = os.path.join(ROOT, "music")
TRASH = os.path.join(ROOT, "trash")
BUFFER = os.path.join(ROOT, "buffer")
os.makedirs(LIB); os.makedirs(TRASH); os.makedirs(BUFFER)
os.environ.update(LIBRARY=LIB, TRASH=TRASH, BUFFER=BUFFER,
                  NAVIDROME_URL="http://127.0.0.1:4597", TRASH_DAYS="3")

import app as importer  # noqa: E402
import library  # noqa: E402
from aiohttp import web  # noqa: E402


def album(name, tracks=2, lyrics=True):
    d = os.path.join(LIB, name)
    os.makedirs(d, exist_ok=True)
    for i in range(1, tracks + 1):
        open(os.path.join(d, f"0{i}. Song.flac"), "wb").write(b"x" * 50)
        if lyrics:
            open(os.path.join(d, f"0{i}. Song.lrc"), "w").write(f"L{i}")
    return d


# ---------------------------------------------------------------- stub Navidrome
state = {"rows": [], "deleted": [], "pages": 0}


async def nd_login(req):
    body = await req.json()
    if body.get("password") == "pw":
        return web.json_response({"username": "nathan", "isAdmin": True, "token": "jwt",
                                  "subsonicToken": "t", "subsonicSalt": "s"})
    return web.json_response({}, status=401)


async def nd_ok(req):
    return web.json_response({"subsonic-response": {"status": "ok"}})


async def nd_idle(req):
    return web.json_response({"subsonic-response": {"status": "ok", "scanStatus": {"scanning": False}}})


async def nd_missing_get(req):
    state["pages"] += 1
    start = int(req.query.get("_start", 0))
    end = int(req.query.get("_end", 500))
    return web.json_response(state["rows"][start:end])


async def nd_missing_del(req):
    ids = req.query.getall("id", [])
    state["deleted"] += ids
    return web.json_response({"ok": True})


async def main():
    stub = web.Application()
    stub.add_routes([
        web.post("/auth/login", nd_login),
        web.get("/rest/startScan", nd_ok),
        web.get("/rest/getScanStatus", nd_idle),
        web.get("/api/missing", nd_missing_get),
        web.delete("/api/missing", nd_missing_del),
    ])
    runner = web.AppRunner(stub)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 4597).start()

    # ---- 1. purge_missing deletes ONLY the exact removed paths ----
    # Two rows for the album, only one of which we actually removed, plus an
    # unrelated album row. Only the removed one may be purged.
    state["rows"] = [
        {"id": "keep-existing-missing", "path": "Album - X/02. Still missing.flac"},
        {"id": "remove-me", "path": "Album - X/01. Gone.flac"},
        {"id": "other-album", "path": "Other - Y/01. Song.flac"},
    ]
    state["deleted"] = []
    await importer.purge_missing("jwt", ["Album - X/01. Gone.flac"])
    check("purges only the exact removed file", state["deleted"] == ["remove-me"])
    check("does not purge a pre-existing missing row in the same album",
          "keep-existing-missing" not in state["deleted"])
    check("does not purge another album", "other-album" not in state["deleted"])

    # ---- 2. paging: a target beyond the first 500 and beyond 2000 is still found ----
    state["rows"] = ([{"id": f"filler{i}", "path": f"Filler/pad{i}.flac"} for i in range(2600)]
                     + [{"id": "deep-target", "path": "Deep - Album/09. x.flac"}])
    state["deleted"] = []
    state["pages"] = 0
    await importer.purge_missing("jwt", ["Deep - Album/09. x.flac"])
    check("finds a row past the old 2000-row window", state["deleted"] == ["deep-target"])
    check("paged through the listing", state["pages"] > 1)

    # ---- 3. absolute / windows-style paths still match ----
    # Test against the real deployment root, which is what these forms look like.
    real_root = importer.LIBRARY
    importer.LIBRARY = "/music"
    check("/music-absolute normalises",
          importer._norm("/music/Abs - Album/01. a.flac") == "Abs - Album/01. a.flac")
    check("windows-style normalises",
          importer._norm("F:\\Nathan\\Music\\Abs - Album\\01. a.flac") == "Abs - Album/01. a.flac")
    check("already-relative is untouched",
          importer._norm("Abs - Album/01. a.flac") == "Abs - Album/01. a.flac")
    importer.LIBRARY = real_root

    # ---- 4. a missing/expired token is reported, never silently ignored ----
    state["rows"] = [{"id": "x", "path": "Album - X/01. Gone.flac"}]
    state["deleted"] = []
    msg = await importer.purge_missing(None, ["Album - X/01. Gone.flac"])
    check("no token -> a message, not silence", bool(msg) and state["deleted"] == [])
    check("message no longer promises an hourly scan will fix it",
          "hourly scan" not in (msg or ""))

    # ---- 5. an interrupted delete is listed and restorable (crash between move and meta) ----
    tid = "20250101-010101-crash1"
    pend = os.path.join(TRASH, tid)
    os.makedirs(os.path.join(pend, "payload", "Crash - Album"))
    open(os.path.join(pend, "payload", "Crash - Album", "01. z.flac"), "wb").write(b"z")
    # meta written but never finished (state still "moving", no files/size)
    json.dump({"id": tid, "kind": "album", "name": "Crash - Album", "deleted_at": 0,
               "state": "moving"}, open(os.path.join(pend, "meta.json"), "w"))
    listed = {e["id"]: e for e in library.trash_list(TRASH)}
    check("interrupted delete appears in the trash", tid in listed)
    check("interrupted delete is not auto-purged for unknown age",
          library.expired(TRASH, 3) == [])
    library.restore(TRASH, LIB, tid)
    check("interrupted delete restores its files",
          os.path.isdir(os.path.join(LIB, "Crash - Album")))

    # ---- 6. meta-less payload is also visible (nothing can hide there) ----
    tid2 = "20250101-020202-nometa"
    os.makedirs(os.path.join(TRASH, tid2, "payload", "NoMeta - Album"))
    open(os.path.join(TRASH, tid2, "payload", "NoMeta - Album", "01. q.flac"), "wb").write(b"q")
    ids = [e["id"] for e in library.trash_list(TRASH)]
    check("a meta-less payload is listed", tid2 in ids)

    # ---- 7. a dotted album name survives a trash/restore round trip ----
    album("Vol. 2 - Laufey", tracks=1)
    m = library.trash_album(LIB, TRASH, "Vol. 2 - Laufey", "nathan")
    library.restore(TRASH, LIB, m["id"])
    check("dotted album name unchanged after restore",
          os.path.isdir(os.path.join(LIB, "Vol. 2 - Laufey")))
    check("no '(restored)' inside a dotted album name",
          not any("(restored)" in n for n in os.listdir(LIB)))

    # ---- 8. NFC/NFD twins cannot make a delete hit the wrong folder ----
    nfc = "Beyonc\u00e9 - Live"
    nfd = "Beyonce\u0301 - Live"
    d_nfc = album(nfc, tracks=1)
    d_nfd = album(nfd, tracks=1)
    open(os.path.join(d_nfc, "NFC.flac"), "wb").write(b"n")
    open(os.path.join(d_nfd, "NFD.flac"), "wb").write(b"n")
    if d_nfc != d_nfd:
        m = library.trash_album(LIB, TRASH, nfd, "nathan")
        check("deleting the NFD spelling hits the NFD folder",
              os.path.isdir(d_nfc) and not os.path.isdir(d_nfd))
        library.restore(TRASH, LIB, m["id"])
    else:
        check("filesystem folds the two spellings; nothing to distinguish", True)

    # ---- 9. track delete + restore leaves no orphan .lrc and keeps pairing ----
    a = album("Pair - Test", tracks=2)
    m = library.trash_track(LIB, TRASH, "Pair - Test", "01. Song.flac", "nathan")
    check("no orphan .lrc after a track delete",
          not os.path.exists(os.path.join(a, "01. Song.lrc")))
    library.restore(TRASH, LIB, m["id"])
    check("restored track has its lyrics",
          os.path.exists(os.path.join(a, "01. Song.lrc")))
    check("restored lyrics are the right ones",
          open(os.path.join(a, "01. Song.lrc")).read() == "L1")

    # ---- 10. purge surfaces failure rather than claiming success ----
    m = library.trash_album(LIB, TRASH, "Pair - Test", "nathan")
    entry_dir = os.path.join(TRASH, m["id"])
    victim = os.path.join(entry_dir, "payload", "Pair - Test", "01. Song.flac")
    try:
        os.chmod(victim, 0o444)   # best effort; Windows may not enforce this
        os.chmod(os.path.dirname(victim), 0o555)
    except OSError:
        pass
    raised = False
    try:
        library.purge(TRASH, m["id"])
    except OSError:
        raised = True
    finally:
        try:
            os.chmod(os.path.dirname(victim), 0o777)
            os.chmod(victim, 0o666)
        except OSError:
            pass
    if raised:
        check("a purge that cannot delete reports failure instead of success", True)
        check("the failed entry is still there to retry", os.path.exists(entry_dir))
        library.purge(TRASH, m["id"])
    else:
        check("purge succeeded and removed the entry", not os.path.exists(entry_dir))

    await runner.cleanup()


asyncio.run(main())


def _force(func, path, exc):
    """Best-effort cleanup: read-only bits from the purge test can block rmtree."""
    try:
        os.chmod(path, 0o777)
        func(path)
    except OSError:
        pass


shutil.rmtree(ROOT, onerror=_force)
print("\n" + (f"FAILURES: {len(fails)}\n  " + "\n  ".join(fails) if fails else "ALL PASS"))
sys.exit(1 if fails else 0)
