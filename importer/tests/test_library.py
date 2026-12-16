"""Unit tests for library.py: browsing, path safety, and the trash lifecycle.

Every test runs in its own temp directory. Nothing here touches a real library.
Run: python importer/tests/test_library.py
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import library  # noqa: E402

fails = []


def check(label, cond):
    print(("PASS  " if cond else "FAIL  ") + label)
    if not cond:
        fails.append(label)


class Sandbox:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="libtest-")
        self.lib = os.path.join(self.root, "music")
        self.trash = os.path.join(self.root, "trash")
        os.makedirs(self.lib)

    def album(self, name, tracks=3, lyrics=True, cover=True, sub=None):
        d = os.path.join(self.lib, name)
        target = os.path.join(d, sub) if sub else d
        os.makedirs(target, exist_ok=True)
        for i in range(1, tracks + 1):
            open(os.path.join(target, f"0{i}. Song.flac"), "wb").write(b"x" * 100)
            if lyrics:
                open(os.path.join(target, f"0{i}. Song.lrc"), "w").write(f"lyrics {i}")
        if cover:
            open(os.path.join(d, "cover.jpg"), "wb").write(b"img")
        return d

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)


s = Sandbox()
A = "Bewitched - Laufey"
d_a = s.album(A)
B = "Time Out - Dave Brubeck"
d_b = s.album(B, tracks=1, cover=False)

# ---------- listing ----------
check("lists both albums", len(library.albums(s.lib)) == 2)
check("recursive track count", library.albums(s.lib)[0]["tracks"] == 3 or
      [a for a in library.albums(s.lib) if a["name"] == A][0]["tracks"] == 3)

detail = library.album_detail(s.lib, A)
check("detail lists 3 tracks", len(detail["tracks"]) == 3)
check("detail flags lyrics", all(t["lyrics"] for t in detail["tracks"]))
check("detail names are album-relative", all("/" not in t["name"] for t in detail["tracks"]))

# nested (box-set) layout: counts and listings must agree
s.album("Box Set - Someone", tracks=1, sub="CD 1")
s.album("Box Set - Someone", tracks=1, sub="CD 2")
box = [a for a in library.albums(s.lib) if a["name"] == "Box Set - Someone"][0]
box_detail = library.album_detail(s.lib, "Box Set - Someone")
check("nested album count matches detail", box["tracks"] == len(box_detail["tracks"]) == 2)
check("nested detail keeps subfolder", all("/" in t["name"] for t in box_detail["tracks"]))

# ---------- path safety ----------
bad = ["../music", "..", "", ".", "...", "/etc", "A/B", "A\\B", A + "/../..",
       A + " ", A + ".", "CON", "nul", "COM1", "\x00"]
for name in bad:
    try:
        library.album_dir(s.lib, name)
        check(f"rejects album {name!r}", False)
    except ValueError:
        check(f"rejects album {name!r}", True)

for tl in ["../../etc/passwd", "../" + A, "/abs.flac", "sub/../../x", ""]:
    try:
        library.track_path(s.lib, A, tl)
        check(f"rejects track {tl!r}", False)
    except ValueError:
        check(f"rejects track {tl!r}", True)

# a symlink pointing out of the album is not a valid cover or track
secret = os.path.join(s.root, "secret.txt")
open(secret, "w").write("TOP SECRET DATA")
saved = os.path.join(d_a, "cover.jpg")
shutil.move(saved, os.path.join(s.root, "cover.jpg"))
os.symlink(secret, os.path.join(d_a, "cover.jpg"))
check("cover symlink out of the album refused", library.cover_path(s.lib, A) is None)
os.unlink(os.path.join(d_a, "cover.jpg"))
shutil.move(os.path.join(s.root, "cover.jpg"), saved)
check("real cover still served", library.cover_path(s.lib, A) is not None)

# ---------- delete a track ----------
m = library.trash_track(s.lib, s.trash, A, "01. Song.flac", "nathan")
check("track left the album", not os.path.exists(os.path.join(d_a, "01. Song.flac")))
check("its lyrics went with it", not os.path.exists(os.path.join(d_a, "01. Song.lrc")))
check("trash entry has both files", m["files"] == 2)
check("entry state is ready", m["state"] == "ready")
check("removed lists both paths", len(m["removed"]) == 2)
check("album still listed", len(library.albums(s.lib)) == 3)
check("orphan .lrc never left behind",
      not any(f.endswith(".lrc") for f in os.listdir(d_a) if f.startswith("01.")))

# ---------- restore a track ----------
library.restore(s.trash, s.lib, m["id"])
check("track restored", os.path.exists(os.path.join(d_a, "01. Song.flac")))
check("lyrics restored", os.path.exists(os.path.join(d_a, "01. Song.lrc")))
check("trash empty after restore", library.trash_list(s.trash) == [])

# ---------- restore keeps audio and lyrics paired on a name collision ----------
m = library.trash_track(s.lib, s.trash, A, "01. Song.flac", "nathan")
# something else now occupies the original audio name, without lyrics
open(os.path.join(d_a, "01. Song.flac"), "wb").write(b"new audio")
library.restore(s.trash, s.lib, m["id"])
names = sorted(os.listdir(d_a))
restored_audio = [f for f in names if "restored" in f and f.endswith(".flac")]
check("a restored audio file exists", len(restored_audio) == 1)
stem = os.path.splitext(restored_audio[0])[0] if restored_audio else "?"
check("its lyrics share the restored stem", os.path.exists(os.path.join(d_a, stem + ".lrc")))
old_lrc = os.path.join(d_a, "01. Song.lrc")
check("the occupied stem did not gain a second lyrics file",
      not os.path.exists(old_lrc) or open(old_lrc).read() == "lyrics 1")

# ---------- delete + restore a dotted album name ----------
dotted = "Vol. 2 - Laufey"
s.album(dotted, tracks=1)
dm = library.trash_album(s.lib, s.trash, dotted, "nathan")
library.restore(s.trash, s.lib, dm["id"])
check("dotted album name restored intact", os.path.isdir(os.path.join(s.lib, dotted)))
check("no '(restored)' inside the album name",
      not any("(restored)" in n for n in os.listdir(s.lib)))

# ---------- whole album ----------
m2 = library.trash_album(s.lib, s.trash, A, "nathan")
check("album folder gone", not os.path.exists(d_a))
check("trash holds the album", library.trash_list(s.trash)[0]["kind"] == "album")
check("days_left counts up", library.trash_list(s.trash)[0]["days_left"] == 3)
library.restore(s.trash, s.lib, m2["id"])
check("album restored", os.path.isdir(d_a))
# The collision test above left an extra "(restored)" pair: 3 originals + 1 copy.
flacs = sorted(f for f in os.listdir(d_a) if f.endswith(".flac"))
check("every original track came back", len([f for f in flacs if "(restored)" not in f]) == 3)
check("the collision copy came back too", len(flacs) == 4)
check("the restored copy kept its own lyrics",
      os.path.exists(os.path.join(d_a, "01. Song (restored).lrc")))
check("and those lyrics are still the ones that travelled with it",
      open(os.path.join(d_a, "01. Song (restored).lrc")).read() == "lyrics 1")

# ---------- last track takes the album folder with it ----------
m3 = library.trash_track(s.lib, s.trash, B, "01. Song.flac", "nathan")
check("last-track delete removes the empty album", not os.path.exists(d_b))
check("flagged album_left_empty", m3.get("album_left_empty") is True)
check("swept files recorded", len(m3["removed"]) >= 1)
library.restore(s.trash, s.lib, m3["id"])
check("restoring the last track recreates its album folder", os.path.isdir(d_b))
check("the swept cover came back too", os.path.exists(os.path.join(d_b, "01. Song.flac")))

# ---------- a track restored while its album is also trashed rejoins the album ----
# Delete one track from a 3-track album, then the album itself, then restore the
# track: it must go back inside the trashed album, not create a stub folder.
s.album("Split - Test", tracks=3)
t = library.trash_track(s.lib, s.trash, "Split - Test", "01. Song.flac", "nathan")
a2 = library.trash_album(s.lib, s.trash, "Split - Test", "nathan")
check("album folder gone after both deletes", not os.path.exists(os.path.join(s.lib, "Split - Test")))
library.restore(s.trash, s.lib, t["id"])
check("track rejoined the trashed album, not a new folder",
      not os.path.exists(os.path.join(s.lib, "Split - Test")))
library.restore(s.trash, s.lib, a2["id"])
check("album restored with every track",
      len([f for f in os.listdir(os.path.join(s.lib, "Split - Test")) if f.endswith(".flac")]) == 3)
check("no split album folders", not any("(restored)" in n for n in os.listdir(s.lib)))

# ---------- interrupted delete is still visible and restorable ----------
tid = "20260101-000000-abcdef"
pending = os.path.join(s.trash, tid)
os.makedirs(os.path.join(pending, "payload", "Half - Album"))
open(os.path.join(pending, "payload", "Half - Album", "01. x.flac"), "wb").write(b"z")
json.dump({"id": tid, "kind": "album", "name": "Half - Album", "deleted_at": 0,
           "state": "moving"}, open(os.path.join(pending, "meta.json"), "w"))
listed = {e["id"]: e for e in library.trash_list(s.trash)}
check("meta-less/age-less entry is listed", tid in listed)
check("unknown age is not treated as expired", library.expired(s.trash, 3) == [])
check("nothing purged by the janitor for unknown age",
      all(e["id"] != tid for e in library.expired(s.trash, 0)))
library.restore(s.trash, s.lib, tid)
check("an interrupted delete can be restored",
      os.path.isdir(os.path.join(s.lib, "Half - Album")))

# ---------- purge ----------
m5 = library.trash_album(s.lib, s.trash, A, "nathan")
library.restore(s.trash, s.lib, m5["id"])          # put A back before testing purge
m6 = library.trash_album(s.lib, s.trash, A, "nathan")
tid = library.trash_list(s.trash)[0]["id"]
library.purge(s.trash, tid)
check("purge removes the entry", library.trash_list(s.trash) == [])
check("purge removed the files", not os.path.exists(os.path.join(s.trash, tid)))
try:
    library.purge(s.trash, tid)
    check("double purge rejected", False)
except ValueError:
    check("double purge rejected", True)
try:
    library.purge(s.trash, "../music")
    check("purge traversal rejected", False)
except ValueError:
    check("purge traversal rejected", True)
check("the purged album is really gone from the library", not os.path.isdir(d_a))

# ---------- expiry ----------
s.album("Expiring - Test", tracks=1)               # A was purged above
e = library.trash_album(s.lib, s.trash, "Expiring - Test", "nathan")
metap = os.path.join(s.trash, e["id"], "meta.json")
meta = json.load(open(metap))
meta["deleted_at"] -= 4 * 86400
json.dump(meta, open(metap, "w"))
check("expired finds a 4-day-old entry", len(library.expired(s.trash, 3)) == 1)
check("not expired at 30 days", library.expired(s.trash, 30) == [])
library.restore(s.trash, s.lib, e["id"])
check("restored before the window closed", os.path.isdir(os.path.join(s.lib, "Expiring - Test")))

s.close()
print("\n" + (f"FAILURES: {len(fails)}\n  " + "\n  ".join(fails) if fails else "ALL PASS"))
sys.exit(1 if fails else 0)
