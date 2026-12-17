"""Comprehensive tests for URL import modules, API, SSE, ripper client, and organizer fixes."""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
import zipfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Set isolated temp dirs before importing app.
_TMP = tempfile.mkdtemp(prefix="urltest-")
os.environ["LIBRARY"] = os.path.join(_TMP, "music")
os.environ["TRASH"] = os.path.join(_TMP, "trash")
os.environ["BUFFER"] = os.path.join(_TMP, "buffer")
os.makedirs(os.environ["LIBRARY"], exist_ok=True)
os.makedirs(os.environ["TRASH"], exist_ok=True)
os.makedirs(os.environ["BUFFER"], exist_ok=True)

from aiohttp import ClientSession, web

import organize
from url_import import (
    archive,
    detect,
    fetch,
    html_listing,
    jobs,
    organize_bridge,
    riper_client,
    security,
    ssrf,
    streaming,
)


def _fake_flac_bytes(
    title: str = "Song",
    artist: str = "Artist",
    album: str = "Album",
    track: str = "1",
    disc: str = "",
) -> bytes:
    """Minimal valid FLAC header (magic + STREAMINFO + VORBIS_COMMENT) readable by mutagen."""
    # STREAMINFO block (34 bytes): min/max blocksize, framesize, sample rate 44100, 2ch, 16bps, 44100 samples
    streaminfo = bytearray(34)
    streaminfo[0:2] = (4096).to_bytes(2, "big")
    streaminfo[2:4] = (4096).to_bytes(2, "big")
    # 20-bit sample rate (44100) | 3-bit channels-1 (1) | 5-bit bps-1 (15) | 36-bit samples (44100)
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
    streaminfo[10:18] = packed.to_bytes(8, "big")

    vendor = b"test"
    comments = [
        f"TITLE={title}".encode(),
        f"ARTIST={artist}".encode(),
        f"ALBUMARTIST={artist}".encode(),
        f"ALBUM={album}".encode(),
        f"TRACKNUMBER={track}".encode(),
        b"ISRC=USRC17607839",
    ]
    if disc:
        comments.append(f"DISCNUMBER={disc}".encode())
    vc = bytearray()
    vc += len(vendor).to_bytes(4, "little") + vendor
    vc += len(comments).to_bytes(4, "little")
    for c in comments:
        vc += len(c).to_bytes(4, "little") + c

    out = bytearray(b"fLaC")
    out += bytes([0x00]) + len(streaminfo).to_bytes(3, "big") + streaminfo
    out += bytes([0x84]) + len(vc).to_bytes(3, "big") + vc  # last-metadata-block=1, type=4 (VORBIS_COMMENT)
    return bytes(out)


class TestSSRF(unittest.TestCase):
    def test_usable_blocks_private_multicast_nat64_and_mapped(self):
        self.assertTrue(ssrf._usable("93.184.216.34"))
        self.assertTrue(ssrf._usable("2606:2800:220:1:248:1893:25c8:1946"))
        for bad in (
            "127.0.0.1",
            "0.0.0.0",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "224.0.0.1",
            "239.255.255.250",
            "::1",
            "::",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "ff02::1",
            "fe80::1",
            "fc00::1",
            "64:ff9b::127.0.0.1",
            "64:ff9b::169.254.169.254",
            "::ffff:0:127.0.0.1",
            "::127.0.0.1",
        ):
            self.assertFalse(ssrf._usable(bad), f"should reject {bad}")

    def test_parse_rejects_bad_scheme_userinfo_and_ports(self):
        self.assertEqual(ssrf.parse("https://example.com/a.flac"), "example.com")
        self.assertEqual(ssrf.parse("http://example.com:8080/a.flac"), "example.com")
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com/a.flac",
            "https://user:pass@example.com/a.flac",
            "https://@example.com/a.flac",
            "https://example.com:4533/rest/ping",
            "https://example.com:4535/rip",
            "https://example.com:22/",
        ):
            with self.assertRaises(ssrf.Reject, msg=bad):
                ssrf.parse(bad)

    def test_follow_blocks_https_downgrade(self):
        self.assertEqual(ssrf.follow("https://a.com/x", "/y"), "https://a.com/y")
        self.assertEqual(ssrf.follow("http://a.com/x", "https://a.com/y"), "https://a.com/y")
        with self.assertRaises(ssrf.Reject):
            ssrf.follow("https://a.com/x", "http://a.com/y")


class TestSecurityAndStreaming(unittest.TestCase):
    def test_redact_strips_userinfo_query_and_fragment(self):
        self.assertEqual(
            security.redact("https://user:secret@cdn.example.com:8443/a/b.flac?token=xyz#top"),
            "https://cdn.example.com:8443/a/b.flac",
        )

    def test_streaming_matches_and_avoids_false_positives(self):
        for url, svc in (
            ("https://open.spotify.com/track/123", "spotify"),
            ("https://open.spotify.com./track/123", "spotify"),
            ("https://spotify.link/abc", "spotify"),
            ("https://spoti.fi/abc", "spotify"),
            ("https://music.apple.com/us/album/123", "applemusic"),
            ("https://itunes.apple.com/us/album/123", "applemusic"),
            ("https://apple.co/abc", "applemusic"),
            ("https://music.amazon.com/albums/B001", "amazon"),
            ("https://music.amazon.com.br/albums/B001", "amazon"),
            ("https://m.deezer.fr/track/123", "deezer"),
            ("https://deezer.co.uk/track/123", "deezer"),
            ("https://dzr.page.link/abc", "deezer"),
            ("https://on.soundcloud.com/abc", "soundcloud"),
            ("https://listen.tidal.com/album/123", "tidal"),
            ("https://music.yandex.ru/album/1", "yandex"),
        ):
            self.assertEqual(streaming.match(url), svc, url)

        for non_match in (
            "ftp://open.spotify.com/track/123",
            "https://evil-spotify.com/track/123",
            "https://www.apple.com/mac/",
            "https://www.amazon.com/dp/B001",
            "https://disk.yandex.ru/d/abc123",
            "https://example.com/album.zip",
        ):
            self.assertIsNone(streaming.match(non_match), non_match)


class TestDetect(unittest.TestCase):
    def test_magic_and_infer_ext(self):
        td = tempfile.mkdtemp(dir=_TMP)
        cases = [
            ("a.bin", b"fLaC" + b"\x00" * 16, detect.AUDIO, ".flac"),
            ("b.bin", b"PK\x03\x04" + b"\x00" * 16, detect.ARCHIVE, ".zip"),
            ("c.bin", b"RIFF\x00\x00\x00\x00WAVEfmt ", detect.AUDIO, ".wav"),
            ("d.bin", b"FORM\x00\x00\x00\x00AIFFCOMM", detect.AUDIO, ".aiff"),
            ("e.bin", b"DSD " + b"\x00" * 16, detect.AUDIO, ".dsf"),
            ("f.bin", b"\xff\xfa" + b"\x00" * 16, detect.AUDIO, ".mp3"),
            ("g.bin", b"\xff\xf1" + b"\x00" * 16, detect.AUDIO, ".aac"),
            ("h.bin", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00", detect.AUDIO, ".m4a"),
            # MP4 video / HEIC must NOT be detected as audio!
            ("v.mp4", b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00", detect.UNKNOWN, ""),
            ("i.heic", b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00", detect.UNKNOWN, ""),
        ]
        for fname, data, expected_kind, expected_ext in cases:
            p = os.path.join(td, fname)
            with open(p, "wb") as f:
                f.write(data)
            self.assertEqual(detect.detect("application/octet-stream", fname, p), expected_kind, fname)
            self.assertEqual(detect.infer_ext("application/octet-stream", p, fname), expected_ext, fname)


class TestArchive(unittest.TestCase):
    def test_rejects_traversal_dot_symlink_and_corrupt(self):
        td = tempfile.mkdtemp(dir=_TMP)
        # Traversal
        z1 = os.path.join(td, "trav.zip")
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("../escape.txt", b"nope")
        with self.assertRaises(archive.ZipError):
            archive.safe_extract(z1, os.path.join(td, "out1"))

        # Dot entry
        z2 = os.path.join(td, "dot.zip")
        with zipfile.ZipFile(z2, "w") as zf:
            zf.writestr(".", b"nope")
        with self.assertRaises(archive.ZipError):
            archive.safe_extract(z2, os.path.join(td, "out2"))

        # Symlink
        z3 = os.path.join(td, "sym.zip")
        with zipfile.ZipFile(z3, "w") as zf:
            zi = zipfile.ZipInfo("link.flac")
            zi.external_attr = (archive.SYMLINK_FLAG | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaises(archive.ZipError):
            archive.safe_extract(z3, os.path.join(td, "out3"))

        # Corrupt
        z4 = os.path.join(td, "bad.zip")
        with open(z4, "wb") as f:
            f.write(b"not a zip at all")
        with self.assertRaises(archive.ZipError):
            archive.safe_extract(z4, os.path.join(td, "out4"))

    def test_skips_macos_junk_and_enforces_streaming_budget_across_nested_zips(self):
        td = tempfile.mkdtemp(dir=_TMP)
        inner_buf = io.BytesIO()
        with zipfile.ZipFile(inner_buf, "w") as zf:
            zf.writestr("Album/._01.flac", b"appledouble")
            zf.writestr("Album/__MACOSX/junk.flac", b"junk")
            zf.writestr("Album/01.flac", b"x" * 2048)

        outer = os.path.join(td, "outer.zip")
        with zipfile.ZipFile(outer, "w") as zf:
            zf.writestr("inner.zip", inner_buf.getvalue())

        # Budget smaller than inner decompressed content must fail on nested zip!
        out_fail = os.path.join(td, "out_fail")
        with self.assertRaises(archive.ZipError):
            archive.extract_recursive(
                outer,
                out_fail,
                budget=archive.Budget(max_total=1024, max_file=1024),
            )

        # Recreate outer and extract with ample budget -> skips junk, keeps 01.flac
        with zipfile.ZipFile(outer, "w") as zf:
            zf.writestr("inner.zip", inner_buf.getvalue())
        out_ok = os.path.join(td, "out_ok")
        archive.extract_recursive(outer, out_ok)
        found = []
        for dp, _, files in os.walk(out_ok):
            for f in files:
                found.append(f)
        self.assertEqual(found, ["01.flac"])


class TestHtmlListing(unittest.TestCase):
    def test_origin_normalization_relative_links_and_dedup(self):
        html = """
        <a href="01.flac">Track 1</a>
        <a href="01.flac">Track 1 dup</a>
        <a href="https://EXAMPLE.COM:443/dir/02.mp3">Track 2</a>
        <a href="https://other.com/03.flac">Cross origin</a>
        <a href="readme.txt">Text</a>
        """
        links = html_listing.extract("https://example.com/dir/", html)
        self.assertEqual(links, [
            "https://example.com/dir/01.flac",
            "https://EXAMPLE.COM:443/dir/02.mp3",
        ])


class TestOrganizeAndBridge(unittest.TestCase):
    def test_sanitize_guards_ntfs_reserved(self):
        self.assertEqual(organize.sanitize("CON"), "CON_")
        self.assertEqual(organize.sanitize("nul.flac"), "nul.flac_")
        self.assertEqual(organize.sanitize("COM1"), "COM1_")
        self.assertEqual(organize.sanitize("Normal Title"), "Normal Title")

    def test_ingest_preserves_metadata_before_move(self):
        td = tempfile.mkdtemp(dir=_TMP)
        work = os.path.join(td, "work")
        lib = os.path.join(td, "lib")
        os.makedirs(work)
        os.makedirs(lib)
        flac = os.path.join(work, "track.flac")
        with open(flac, "wb") as f:
            f.write(_fake_flac_bytes(title="Fly Me", artist="Frank Sinatra", album="Nothing But The Best"))

        stages = []
        rows = organize_bridge.ingest(work, lib, on_stage=stages.append)
        self.assertEqual(stages, ["organizing"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["folder"], "Nothing But The Best - Frank Sinatra")
        self.assertEqual(rows[0]["album"], "Nothing But The Best")
        self.assertEqual(rows[0]["title"], "Nothing But The Best")
        self.assertEqual(rows[0]["track_title"], "Fly Me")
        self.assertEqual(rows[0]["artist"], "Frank Sinatra")
        self.assertEqual(rows[0]["isrc"], "USRC17607839")
        self.assertTrue(os.path.exists(os.path.join(lib, "Nothing But The Best - Frank Sinatra", "01. Fly Me.flac")))

    def test_idempotent_reimport_incremental_add_format_upgrade_and_multidisc(self):
        td = tempfile.mkdtemp(dir=_TMP)
        lib = os.path.join(td, "lib")
        os.makedirs(lib)

        # 1. Initial album import with Track 1 (.flac) and cover.png
        w1 = os.path.join(td, "w1")
        os.makedirs(w1)
        with open(os.path.join(w1, "t1.flac"), "wb") as f:
            f.write(_fake_flac_bytes(title="Opening", artist="Artist", album="My Album", track="1"))
        with open(os.path.join(w1, "cover.png"), "wb") as f:
            f.write(b"pngdata")
        organize_bridge.ingest(w1, lib)
        album_dir = os.path.join(lib, "My Album - Artist")
        self.assertEqual(sorted(os.listdir(album_dir)), ["01. Opening.flac", "cover.png"])

        # 2. Re-import same Track 1 + add new Track 2 + cover.jpg -> idempotent (no dupes, old cover.png removed)
        w2 = os.path.join(td, "w2")
        os.makedirs(w2)
        with open(os.path.join(w2, "t1.flac"), "wb") as f:
            f.write(_fake_flac_bytes(title="Opening", artist="Artist", album="My Album", track="1"))
        with open(os.path.join(w2, "t2.flac"), "wb") as f:
            f.write(_fake_flac_bytes(title="Finale", artist="Artist", album="My Album", track="2"))
        with open(os.path.join(w2, "cover.jpg"), "wb") as f:
            f.write(b"jpgdata")
        organize_bridge.ingest(w2, lib)
        self.assertEqual(sorted(os.listdir(album_dir)), ["01. Opening.flac", "02. Finale.flac", "cover.jpg"])

        # 3. Format upgrade: seed stale .mp3 of same track, then import .flac -> removes stale .mp3
        with open(os.path.join(album_dir, "01. Opening.mp3"), "wb") as f:
            f.write(b"old-mp3")
        w3 = os.path.join(td, "w3")
        os.makedirs(w3)
        with open(os.path.join(w3, "t1.flac"), "wb") as f:
            f.write(_fake_flac_bytes(title="Opening", artist="Artist", album="My Album", track="1"))
        organize_bridge.ingest(w3, lib)
        self.assertEqual(sorted(os.listdir(album_dir)), ["01. Opening.flac", "02. Finale.flac", "cover.jpg"])

        # 4. Adding a single track (without disc_total) into an existing multi-disc album keeps D-NN naming
        multi_dir = os.path.join(lib, "Double - Artist")
        os.makedirs(multi_dir)
        with open(os.path.join(multi_dir, "1-01. Part One.flac"), "wb") as f:
            f.write(b"existing-d1")
        with open(os.path.join(multi_dir, "2-01. Part Two.flac"), "wb") as f:
            f.write(b"existing-d2")
        w4 = os.path.join(td, "w4")
        os.makedirs(w4)
        with open(os.path.join(w4, "t1.flac"), "wb") as f:
            f.write(_fake_flac_bytes(title="Part One", artist="Artist", album="Double", track="1", disc="1"))
        with open(os.path.join(w4, "t2.flac"), "wb") as f:
            f.write(_fake_flac_bytes(title="Bonus", artist="Artist", album="Double", track="2", disc="1"))
        organize_bridge.ingest(w4, lib)
        self.assertEqual(
            sorted(os.listdir(multi_dir)),
            ["1-01. Part One.flac", "1-02. Bonus.flac", "2-01. Part Two.flac"],
        )


class TestEndToEndAsync(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_filename_and_206_and_progress_types(self):
        # Local HTTP server serving audio with application/octet-stream (no Content-Disposition)
        payload = _fake_flac_bytes(title="Direct", artist="Tester", album="Direct Album")
        app = web.Application()

        async def get_track(req):
            if req.headers.get("Range") == "bytes=10-":
                # Simulate a misbehaving server sending a mismatched 206 range
                return web.Response(
                    status=206,
                    body=payload[5:],
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Range": f"bytes 5-{len(payload)-1}/{len(payload)}",
                    },
                )
            return web.Response(
                body=payload,
                headers={"Content-Type": "application/octet-stream", "Content-Length": str(len(payload))},
            )

        app.router.add_get("/files/My%20Track.flac", get_track)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        orig_validate = ssrf.validate_async
        async def _allow_local(u):
            return "127.0.0.1"
        ssrf.validate_async = _allow_local
        try:
            td = tempfile.mkdtemp(dir=_TMP)
            part = os.path.join(td, "resume.part")
            with open(part, "wb") as f:
                f.write(b"0" * 10)
            progress_calls = []

            async with ClientSession() as http:
                final, ctype, final_url = await fetch.download(
                    http,
                    f"http://127.0.0.1:{port}/files/My%20Track.flac",
                    td,
                    asyncio.Event(),
                    lambda d, t: progress_calls.append((d, t)),
                    1024 * 1024,
                    resume_path=part,
                )
            self.assertEqual(os.path.basename(final), "My Track.flac")
            with open(final, "rb") as f:
                self.assertEqual(f.read(), payload)
            self.assertTrue(all(isinstance(d, int) and (t is None or isinstance(t, int)) for d, t in progress_calls))
        finally:
            ssrf.validate_async = orig_validate
            await runner.cleanup()

    async def test_api_boot_sse_streaming_single_flac_cancel_and_restore(self):
        # Stub Navidrome + Stub Ripper
        scans = 0
        nd_app = web.Application()

        async def nd_login(req):
            return web.json_response({
                "id": "1", "username": "nathan", "isAdmin": True,
                "token": "jwt", "subsonicToken": "st", "subsonicSalt": "sa",
            })

        async def nd_scan(req):
            nonlocal scans
            scans += 1
            return web.json_response({"subsonic-response": {"status": "ok"}})

        async def nd_status(req):
            return web.json_response({"subsonic-response": {"status": "ok", "scanStatus": {"scanning": False}}})

        nd_app.add_routes([
            web.post("/auth/login", nd_login),
            web.get("/rest/startScan", nd_scan),
            web.get("/rest/getScanStatus", nd_status),
        ])
        nd_runner = web.AppRunner(nd_app)
        await nd_runner.setup()
        nd_site = web.TCPSite(nd_runner, "127.0.0.1", 0)
        await nd_site.start()
        nd_port = nd_site._server.sockets[0].getsockname()[1]

        rip_jobs = {}
        rip_deleted = []
        rip_token = "secret-test-token"
        rip_app = web.Application()

        async def rip_post(req):
            if req.headers.get("Authorization") != f"Bearer {rip_token}":
                return web.json_response({"error": "unauthorized"}, status=401)
            body = await req.json()
            jid = f"r{len(rip_jobs) + 1}"
            out_dir = body["outDir"]
            os.makedirs(out_dir, exist_ok=True)
            if "slow" in body["url"]:
                rip_jobs[jid] = {"status": "running", "detail": "Waiting for bot check"}
            elif "multi" in body["url"]:
                # Simulate track-by-track album fallback returning multiple files + partial warning
                t1_dir = os.path.join(out_dir, "track_001")
                t2_dir = os.path.join(out_dir, "track_002")
                os.makedirs(t1_dir, exist_ok=True)
                os.makedirs(t2_dir, exist_ok=True)
                f1 = os.path.join(t1_dir, "t1.flac")
                f2 = os.path.join(t2_dir, "t2.flac")
                with open(f1, "wb") as f:
                    f.write(_fake_flac_bytes(title="Track One", artist="Hurwitz", album="La La Land"))
                with open(f2, "wb") as f:
                    f.write(_fake_flac_bytes(title="Track Two", artist="Hurwitz", album="La La Land"))
                rip_jobs[jid] = {
                    "status": "done",
                    "file": f1,
                    "files": [f1, f2],
                    "filesDone": 3,
                    "filesTotal": 3,
                    "warning": "Skipped 1 failed track: City Of Stars (Humming)",
                    "service": "amazon",
                }
            else:
                # Single-track raw FLAC (not a zip!) to verify non-zip rip handling
                fp = os.path.join(out_dir, "ripped.flac")
                with open(fp, "wb") as f:
                    f.write(_fake_flac_bytes(title="Single Rip", artist="Sinatra", album="Singles"))
                rip_jobs[jid] = {
                    "status": "done",
                    "file": fp,
                    "name": "Single Rip",
                    "artist": "Sinatra",
                    "service": "spotify",
                }
            return web.json_response({"id": jid})

        async def rip_get(req):
            return web.json_response(rip_jobs[req.match_info["id"]])

        async def rip_del(req):
            jid = req.match_info["id"]
            rip_deleted.append(jid)
            rip_jobs[jid] = {"status": "canceled"}
            return web.json_response({"status": "canceled"})

        rip_app.add_routes([
            web.post("/rip", rip_post),
            web.get("/rip/{id}", rip_get),
            web.delete("/rip/{id}", rip_del),
        ])
        rip_runner = web.AppRunner(rip_app)
        await rip_runner.setup()
        rip_site = web.TCPSite(rip_runner, "127.0.0.1", 0)
        await rip_site.start()
        rip_port = rip_site._server.sockets[0].getsockname()[1]

        os.environ["NAVIDROME_URL"] = f"http://127.0.0.1:{nd_port}"
        os.environ["RIPPER_URL"] = f"http://127.0.0.1:{rip_port}"
        os.environ["RIPPER_TOKEN"] = rip_token

        import app as importer
        from url_import import navidrome as nd_mod

        importer.NAVIDROME = os.environ["NAVIDROME_URL"]
        nd_mod.NAVIDROME = os.environ["NAVIDROME_URL"]

        orig_validate = ssrf.validate_async
        async def _mock_validate(u):
            ssrf.parse(u)
            return "open.spotify.com"
        ssrf.validate_async = _mock_validate

        # Create an orphaned directory under temp_root before startup to test restore() sweep.
        orphan = os.path.join(importer.URL_ENV.temp_root, "orphan123")
        os.makedirs(orphan, exist_ok=True)
        with open(os.path.join(orphan, "leftover.part"), "wb") as f:
            f.write(b"stale")

        app_runner = web.AppRunner(importer.make_app())
        await app_runner.setup()
        app_site = web.TCPSite(app_runner, "127.0.0.1", 0)
        await app_site.start()
        app_port = app_site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{app_port}/import/"

        try:
            self.assertFalse(os.path.exists(orphan), "restore() should delete orphaned workdirs")

            async with ClientSession() as s:
                # Login
                r = await s.post(base + "api/login", json={"username": "nathan", "password": "pw"})
                self.assertEqual(r.status, 200)
                cookie = r.cookies["nd_import"].value
                H = {"X-Importer": "1", "Cookie": f"nd_import={cookie}"}

                # Verify GET /import/ boot payload includes status.jobs (Critical #1!)
                r = await s.get(base, headers={"Cookie": f"nd_import={cookie}"})
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
                self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
                html = await r.text()
                m = re.search(r"window\.BOOT=(\{.*?\})</script>", html)
                self.assertIsNotNone(m)
                boot = json.loads(m.group(1))
                self.assertIn("jobs", boot["status"])
                self.assertIsInstance(boot["status"]["jobs"], list)

                # Reject non-string URL
                r = await s.post(base + "api/import/url", json={"url": None}, headers=H)
                self.assertEqual(r.status, 400)

                # Submit streaming single-track FLAC rip with query token (verify redaction!)
                r = await s.post(
                    base + "api/import/url",
                    json={"url": "https://open.spotify.com/track/abc?si=secret_token"},
                    headers=H,
                )
                self.assertEqual(r.status, 200)
                jid = (await r.json())["job_id"]

                # Stream SSE until done
                events = []
                async with s.get(base + f"api/jobs/{jid}/events", headers=H) as er:
                    self.assertEqual(er.status, 200)
                    async for raw_line in er.content:
                        line = raw_line.decode().strip()
                        if line.startswith("data: "):
                            events.append(json.loads(line[6:]))
                self.assertTrue(events)
                self.assertEqual(events[-1]["status"], "done")
                self.assertNotIn("secret_token", events[-1]["source_url"])
                self.assertEqual(events[-1]["title"], "Sinatra — Single Rip")
                self.assertTrue(
                    os.path.exists(os.path.join(os.environ["LIBRARY"], "Singles - Sinatra", "01. Single Rip.flac"))
                )

                # Connecting SSE to an ALREADY-terminal job must close immediately (not hang!)
                async def _read_terminal_sse():
                    got = []
                    async with s.get(base + f"api/jobs/{jid}/events", headers=H) as er:
                        async for raw_line in er.content:
                            line = raw_line.decode().strip()
                            if line.startswith("data: "):
                                got.append(json.loads(line[6:]))
                    return got

                term_events = await asyncio.wait_for(_read_terminal_sse(), timeout=3.0)
                self.assertEqual(len(term_events), 1)
                self.assertEqual(term_events[0]["status"], "done")

                # Dismiss finished job
                r = await s.delete(base + f"api/jobs/{jid}", headers=H)
                self.assertEqual(r.status, 200)
                r = await s.get(base + f"api/jobs/{jid}", headers=H)
                self.assertEqual(r.status, 404)

                # Multi-file streaming fallback returns multiple tracks + partial warning
                r = await s.post(
                    base + "api/import/url",
                    json={"url": "https://music.amazon.com/albums/multi123"},
                    headers=H,
                )
                self.assertEqual(r.status, 200)
                multi_id = (await r.json())["job_id"]
                multi_events = []
                async with s.get(base + f"api/jobs/{multi_id}/events", headers=H) as er:
                    async for raw_line in er.content:
                        line = raw_line.decode().strip()
                        if line.startswith("data: "):
                            multi_events.append(json.loads(line[6:]))
                self.assertEqual(multi_events[-1]["status"], "done")
                self.assertIn("Skipped 1 failed track", multi_events[-1]["error"])
                self.assertTrue(
                    os.path.exists(os.path.join(os.environ["LIBRARY"], "La La Land - Hurwitz", "01. Track One.flac"))
                )
                self.assertTrue(
                    os.path.exists(os.path.join(os.environ["LIBRARY"], "La La Land - Hurwitz", "01. Track Two.flac"))
                )

                # Submit slow streaming rip and cancel it -> must propagate DELETE to ripper!
                r = await s.post(
                    base + "api/import/url",
                    json={"url": "https://open.spotify.com/track/slow123"},
                    headers=H,
                )
                self.assertEqual(r.status, 200)
                slow_id = (await r.json())["job_id"]
                await asyncio.sleep(0.3)
                r = await s.post(base + f"api/jobs/{slow_id}/cancel", headers=H)
                self.assertEqual(r.status, 200)
                for _ in range(30):
                    r = await s.get(base + f"api/jobs/{slow_id}", headers=H)
                    st = await r.json()
                    if st["status"] == "canceled":
                        break
                    await asyncio.sleep(0.1)
                self.assertEqual(st["status"], "canceled")
                self.assertTrue(len(rip_deleted) >= 1, "cancel should send DELETE /rip/<id> to ripper")

                # Verify state.json never stores Subsonic credentials
                importer.drops["d1"] = {
                    "id": "d1", "name": "test", "size": 10, "received": 10, "status": "done",
                    "user": "nathan", "creds": {"u": "nathan", "t": "SECRET_SUBSONIC", "s": "SALT"},
                    "created": 1, "touched": 1, "releases": [], "error": None,
                }
                importer.save_state()
                with open(importer.STATE, encoding="utf-8") as f:
                    raw_state = f.read()
                self.assertNotIn("SECRET_SUBSONIC", raw_state)
        finally:
            ssrf.validate_async = orig_validate
            await app_runner.cleanup()
            await rip_runner.cleanup()
            await nd_runner.cleanup()


if __name__ == "__main__":
    try:
        res = unittest.main(exit=False)
        sys.exit(0 if res.result.wasSuccessful() else 1)
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
