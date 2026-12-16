"""End-to-end check of the importer's library routes against a stub Navidrome.

Runs the real app.py on a local port, backed by temp library/trash dirs, and a
fake Navidrome that records the calls it gets. Verifies auth, delete, restore,
purge, and the targeted missing-files purge.
"""
import asyncio, json, os, shutil, sys, tempfile

ROOT = tempfile.mkdtemp(prefix="ndtest-")
LIB = os.path.join(ROOT, "music")
TRASH = os.path.join(ROOT, "trash")
BUFFER = os.path.join(ROOT, "buffer")
os.makedirs(LIB); os.makedirs(TRASH); os.makedirs(BUFFER)

sys.path.insert(0, r"F:\Nathan\Server\navidrome\importer")
os.environ.update(LIBRARY=LIB, TRASH=TRASH, BUFFER=BUFFER, PORT="4599",
                  NAVIDROME_URL="http://127.0.0.1:4598", BATCH_QUIET_S="1")

from aiohttp import ClientSession, web

calls = {"missing_get": 0, "missing_delete": [], "scans": 0}

async def nd_login(req):
    body = await req.json()
    if body.get("username") == "nathan" and body.get("password") == "pw":
        return web.json_response({"id": "1", "username": "nathan", "isAdmin": True,
                                  "token": "jwt-token", "subsonicToken": "st", "subsonicSalt": "sa"})
    return web.json_response({"error": "bad"}, status=401)

async def nd_scan(req):
    calls["scans"] += 1
    return web.json_response({"subsonic-response": {"status": "ok"}})

async def nd_scanstatus(req):
    return web.json_response({"subsonic-response": {"status": "ok", "scanStatus": {"scanning": False}}})

async def nd_missing_get(req):
    calls["missing_get"] += 1
    # Pretend Navidrome already noticed the removed files, plus one unrelated album.
    rows = [
        {"id": "m1", "path": "Bewitched - Laufey/01. Song.flac"},
        {"id": "m2", "path": "Bewitched - Laufey/02. Song.flac"},
        {"id": "m3", "path": "Other Artist/01. Untouched.flac"},
    ]
    start = int(req.query.get("_start", 0))
    end = int(req.query.get("_end", 500))
    return web.json_response(rows[start:end])

async def nd_missing_delete(req):
    calls["missing_delete"].append(sorted(req.query.getall("id", [])))
    return web.json_response({"ok": True})

async def start_stub():
    app = web.Application()
    app.add_routes([
        web.post("/auth/login", nd_login),
        web.get("/rest/startScan", nd_scan),
        web.get("/rest/getScanStatus", nd_scanstatus),
        web.get("/api/missing", nd_missing_get),
        web.delete("/api/missing", nd_missing_delete),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 4598)
    await site.start()

results = []
def check(label, cond):
    results.append(cond)
    print(("PASS  " if cond else "FAIL  ") + label)

async def main():
    await start_stub()
    import app as importer

    # Seed a library the way organize.py would leave it.
    album = os.path.join(LIB, "Bewitched - Laufey"); os.makedirs(album)
    for i in (1, 2):
        open(os.path.join(album, f"0{i}. Song.flac"), "wb").write(b"x" * 1000)
        open(os.path.join(album, f"0{i}. Song.lrc"), "w").write("l")
    open(os.path.join(album, "cover.jpg"), "wb").write(b"img")
    other = os.path.join(LIB, "Other Artist"); os.makedirs(other)
    open(os.path.join(other, "01. Untouched.flac"), "wb").write(b"y" * 500)

    runner = web.AppRunner(importer.make_app()); await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 4599).start()
    base = "http://127.0.0.1:4599/import/api/"
    jar = {}

    async with ClientSession() as s:
        r = await s.get(base + "library")
        check("library requires login", r.status == 401)

        r = await s.post(base + "login", json={"username": "nathan", "password": "nope"})
        check("wrong password rejected", r.status == 401)

        r = await s.post(base + "login", json={"username": "nathan", "password": "pw"})
        check("admin login works", r.status == 200 and (await r.json())["user"] == "nathan")
        cookie = r.cookies.get("nd_import"); jar["Cookie"] = f"nd_import={cookie.value}"

        # CSRF guard: POST without the header must be refused.
        r = await s.post(base + "library/delete", json={"album": "Bewitched - Laufey"},
                         cookies={"nd_import": cookie.value})
        check("delete without X-Importer refused", r.status == 403)

        H = {"X-Importer": "1", "Cookie": f"nd_import={cookie.value}"}

        r = await s.get(base + "library", headers=H)
        d = await r.json()
        check("lists 2 albums", len(d["albums"]) == 2)
        check("empty trash", d["trash"] == [])
        check("trash_days is 3", d["trash_days"] == 3)
        check("cover reported", [a for a in d["albums"] if a["name"] == "Bewitched - Laufey"][0]["cover"] is True)

        r = await s.get(base + "library/album?name=Bewitched%20-%20Laufey", headers=H)
        d = await r.json()
        check("album detail lists 2 tracks", len(d["tracks"]) == 2)
        check("lyrics flag set", all(t["lyrics"] for t in d["tracks"]))

        r = await s.get(base + "library/album?name=../etc", headers=H)
        check("album traversal -> 404", r.status == 404)

        r = await s.get(base + "library/cover?album=Bewitched%20-%20Laufey", headers=H)
        check("cover image served", r.status == 200 and r.content_type == "image/jpeg")

        # --- delete a single track ---
        r = await s.post(base + "library/delete",
                         json={"album": "Bewitched - Laufey", "track": "01. Song.flac"}, headers=H)
        d = await r.json()
        check("track delete returns ok", r.status == 200 and d["ok"])
        check("track file gone", not os.path.exists(os.path.join(album, "01. Song.flac")))
        check("its lyrics went with it", not os.path.exists(os.path.join(album, "01. Song.lrc")))
        check("track shows in trash", d["entry"]["kind"] == "track")
        check("purged only the removed track's row", calls["missing_delete"][-1] == ["m1"])

        r = await s.get(base + "library", headers=H)
        d = await r.json()
        check("one trash entry", len(d["trash"]) == 1)
        tid = d["trash"][0]["id"]
        check("days_left present", d["trash"][0]["days_left"] in (2, 3))

        # --- restore it ---
        r = await s.post(base + "library/restore", json={"id": tid}, headers=H)
        check("restore returns ok", r.status == 200)
        check("track back", os.path.exists(os.path.join(album, "01. Song.flac")))
        check("lyrics back", os.path.exists(os.path.join(album, "01. Song.lrc")))
        check("no (restored) folder created",
              sorted(os.listdir(LIB)) == ["Bewitched - Laufey", "Other Artist"])

        # --- delete the whole album ---
        scans_before = calls["scans"]
        r = await s.post(base + "library/delete", json={"album": "Bewitched - Laufey"}, headers=H)
        d = await r.json()
        check("album delete ok", r.status == 200 and d["ok"])
        check("album folder gone", not os.path.exists(album))
        check("scan was requested", calls["scans"] == scans_before + 1)
        check("no warning on a clean delete", d["warning"] is None)
        r = await s.get(base + "library", headers=H)
        d = await r.json()
        check("1 album left", len(d["albums"]) == 1)
        tid = d["trash"][0]["id"]

        # --- purge permanently ---
        r = await s.post(base + "library/purge", json={"id": tid}, headers=H)
        check("purge ok", r.status == 200)
        check("trash dir empty", os.listdir(TRASH) == [])
        r = await s.post(base + "library/purge", json={"id": tid}, headers=H)
        check("purging it twice -> 404", r.status == 404)

        r = await s.post(base + "library/delete", json={"album": "Nope"}, headers=H)
        check("deleting a missing album -> 404", r.status == 404)

        r = await s.post(base + "library/delete", data=b"not json", headers=H)
        check("malformed body -> 400", r.status == 400)

        r = await s.post(base + "library/delete", json=["a", "list"], headers=H)
        check("non-object body -> 400", r.status == 400)

    await runner.cleanup()

asyncio.run(main())
shutil.rmtree(ROOT, ignore_errors=True)
print("\n" + ("FAILURES: %d" % results.count(False) if False in results else "ALL PASS"))
sys.exit(1 if False in results else 0)
