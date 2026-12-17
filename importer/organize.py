"""Library layout rules, shared by the web importer and the one-off reorganize.

Canonical layout (flat, one folder per release):

    /music/<Album> - <AlbumArtist>/<NN>. <Title>.<ext>       single-disc
    /music/<Album> - <AlbumArtist>/<D>-<NN>. <Title>.<ext>   multi-disc
    /music/<Album> - <AlbumArtist>/<same stem>.lrc           synced lyrics
    /music/<Album> - <AlbumArtist>/cover.<jpg|png>

Everything else (DoubleDouble .txt notes, random-id wrapper dirs, CD 1/CD 2
subfolders) is dropped. Names come from the files' tags, not folder names.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field

import mutagen

log = logging.getLogger("organize")

AUDIO_EXT = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".wma", ".alac", ".dsf"}
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
COVER_NAMES = ("cover", "folder", "front", "album", "albumart")
DISC_DIR = re.compile(r"^(cd|disc|disk)\s*\d+$", re.I)
ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NTFS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize(name: str, limit: int = 150) -> str:
    """Make a string safe as a single NTFS path component."""
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r"\s*:\s*", " - ", name)  # "Bach: Sonatas" -> "Bach - Sonatas"
    name = ILLEGAL.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name[:limit].rstrip(" .")  # NTFS forbids trailing dots/spaces
    if not name:
        return "_"
    stem = name.split(".", 1)[0].upper()
    if stem in RESERVED_NTFS:
        name = f"{name}_"
    return name


def _is_safe_regular(path: str, real_root: str) -> bool:
    if os.path.islink(path):
        return False
    try:
        real = os.path.realpath(path)
    except OSError:
        return False
    return real == real_root or real.startswith(real_root + os.sep)


def _first(tags, key: str) -> str:
    try:
        v = tags.get(key)
    except Exception:
        return ""
    if not v:
        return ""
    return str(v[0]).strip()


def _num(s: str) -> tuple[int, int]:
    """'3/12' -> (3, 12); '' -> (0, 0)."""
    m = re.match(r"\s*(\d+)(?:\s*/\s*(\d+))?", s or "")
    if not m:
        return 0, 0
    return int(m.group(1)), int(m.group(2) or 0)


@dataclass
class Track:
    src: str
    album: str
    album_artist: str
    title: str
    disc: int
    disc_total: int
    track: int


@dataclass
class Release:
    folder: str  # sanitized "<Album> - <AlbumArtist>"
    tracks: list[Track] = field(default_factory=list)
    cover: str | None = None


@dataclass
class Move:
    src: str
    dest: str  # relative to library root


def read_track(path: str, fallback_album: str) -> Track:
    try:
        tags = mutagen.File(path, easy=True) or {}
    except Exception as e:  # unreadable/corrupt tags: still import it
        log.warning("cannot read tags of %s: %s", path, e)
        tags = {}
    disc, disc_total = _num(_first(tags, "discnumber"))
    track, _ = _num(_first(tags, "tracknumber"))
    artist = _first(tags, "albumartist") or _first(tags, "artist") or "Unknown Artist"
    return Track(
        src=path,
        album=_first(tags, "album") or fallback_album,
        album_artist=artist,
        title=_first(tags, "title") or os.path.splitext(os.path.basename(path))[0],
        disc=disc,
        disc_total=disc_total,
        track=track,
    )


def _fallback_album(path: str, root: str) -> str:
    d = os.path.dirname(path)
    while DISC_DIR.match(os.path.basename(d)) and os.path.normpath(d) != os.path.normpath(root):
        d = os.path.dirname(d)
    return os.path.basename(d) or "Unknown Album"


def _find_cover(audio_path: str, root: str, real_root: str) -> str | None:
    """Image next to the audio file, or in a parent dir up to root."""
    d = os.path.dirname(audio_path)
    root = os.path.normpath(root)
    while True:
        try:
            imgs = sorted(
                f for f in os.listdir(d)
                if os.path.splitext(f)[1].lower() in IMAGE_EXT
                and _is_safe_regular(os.path.join(d, f), real_root)
            )
        except OSError:
            imgs = []
        if imgs:
            named = [f for f in imgs if os.path.splitext(f)[0].lower() in COVER_NAMES]
            return os.path.join(d, (named or imgs)[0])
        if os.path.normpath(d) == root or os.path.dirname(d) == d:
            return None
        d = os.path.dirname(d)


def scan(root: str) -> list[Release]:
    """Group every audio file under root into releases by (album, album artist)."""
    real_root = os.path.realpath(root)
    releases: dict[str, Release] = {}
    for dp, _, files in os.walk(root):
        for f in sorted(files):
            if os.path.splitext(f)[1].lower() not in AUDIO_EXT:
                continue
            p = os.path.join(dp, f)
            if not _is_safe_regular(p, real_root):
                continue
            t = read_track(p, _fallback_album(p, root))
            folder = sanitize(f"{t.album} - {t.album_artist}")
            rel = releases.setdefault(folder.lower(), Release(folder=folder))
            rel.tracks.append(t)
            if rel.cover is None:
                rel.cover = _find_cover(p, root, real_root)
    out = list(releases.values())
    owners: dict[str, int] = {}
    for r in out:
        if r.cover:
            owners[r.cover] = owners.get(r.cover, 0) + 1
    for r in out:  # an image shared by several releases belongs to none of them
        if r.cover and owners[r.cover] > 1:
            r.cover = None
    return out


_MULTI_DISC_FILE = re.compile(r"^\d+-\d+\.\s")


def _existing_is_multidisc(library: str | None, folder: str) -> bool:
    if not library:
        return False
    album_dir = os.path.join(library, folder)
    if not os.path.isdir(album_dir):
        return False
    try:
        return any(
            _MULTI_DISC_FILE.match(f) and os.path.splitext(f)[1].lower() in AUDIO_EXT
            for f in os.listdir(album_dir)
        )
    except OSError:
        return False


def plan(releases: list[Release], library: str | None = None) -> list[Move]:
    moves: list[Move] = []
    for rel in releases:
        discs = {t.disc for t in rel.tracks if t.disc}
        multi = (
            len(discs) > 1
            or any(t.disc_total > 1 or t.disc > 1 for t in rel.tracks)
            or _existing_is_multidisc(library, rel.folder)
        )
        used: set[str] = set()
        for t in sorted(rel.tracks, key=lambda t: (t.disc, t.track, t.title.lower())):
            ext = os.path.splitext(t.src)[1].lower()
            if multi and t.track:
                stem = f"{t.disc or 1}-{t.track:02d}. {t.title}"
            elif t.track:
                stem = f"{t.track:02d}. {t.title}"
            else:
                stem = t.title
            stem = sanitize(stem)
            base, n = stem, 2
            while stem.lower() in used:
                stem, n = f"{base} ({n})", n + 1
            used.add(stem.lower())
            moves.append(Move(t.src, os.path.join(rel.folder, stem + ext)))
            lrc = os.path.splitext(t.src)[0] + ".lrc"
            if os.path.exists(lrc) and not os.path.islink(lrc):
                moves.append(Move(lrc, os.path.join(rel.folder, stem + ".lrc")))
        if rel.cover and not os.path.islink(rel.cover):
            moves.append(Move(rel.cover, os.path.join(rel.folder, "cover" + os.path.splitext(rel.cover)[1].lower().replace(".jpeg", ".jpg"))))
    return moves


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _cleanup_alt_siblings(dest: str, planned_dests: set[str]) -> None:
    """Keep re-imports idempotent across format upgrades (e.g. .mp3 -> .flac or cover.png -> cover.jpg)."""
    parent = os.path.dirname(dest)
    base = os.path.basename(dest)
    stem, ext = os.path.splitext(base)
    ext_l = ext.lower()
    if ext_l in AUDIO_EXT:
        siblings = AUDIO_EXT
    elif stem.lower() == "cover" and ext_l in IMAGE_EXT:
        siblings = IMAGE_EXT
    else:
        return
    try:
        entries = os.listdir(parent)
    except OSError:
        return
    for entry in entries:
        e_stem, e_ext = os.path.splitext(entry)
        if e_stem.lower() == stem.lower() and e_ext.lower() != ext_l and e_ext.lower() in siblings:
            cand = os.path.join(parent, entry)
            if os.path.normcase(os.path.abspath(cand)) not in planned_dests and not os.path.islink(cand):
                try:
                    os.remove(cand)
                except OSError:
                    pass


def apply(moves: list[Move], library: str, dry_run: bool = False) -> list[str]:
    """Move files into the library. An existing file at the destination is
    replaced atomically once the staged copy is complete. Returns dest paths."""
    done = []
    remaining: dict[str, int] = {}
    planned_dests = {os.path.normcase(os.path.abspath(os.path.join(library, m.dest))) for m in moves}
    for m in moves:  # a cover can serve several releases: copy until its last use
        remaining[m.src] = remaining.get(m.src, 0) + 1
    for m in moves:
        remaining[m.src] -= 1
        dest = os.path.join(library, m.dest)
        if os.path.normcase(os.path.abspath(m.src)) == os.path.normcase(os.path.abspath(dest)):
            done.append(m.dest)
            continue
        log.info("%s %s -> %s", "would move" if dry_run else "move", m.src, m.dest)
        if dry_run:
            done.append(m.dest)
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest) and not _same_file(m.src, dest):
            key = os.path.normcase(os.path.abspath(dest))
            later = [x for x in moves if os.path.normcase(os.path.abspath(x.src)) == key and remaining.get(x.src)]
            if later:  # dest is a file we still have to move: park it, don't overwrite it
                parked = dest + ".parked"
                os.replace(dest, parked)
                remaining[parked] = remaining.pop(later[0].src)
                for x in later:
                    x.src = parked
        tmp = dest + ".importing"
        try:
            if remaining[m.src]:
                shutil.copy2(m.src, tmp)
            else:
                shutil.move(m.src, tmp)  # rename on same fs, copy+delete across fs
            os.replace(tmp, dest)
        except BaseException:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise
        _cleanup_alt_siblings(dest, planned_dests)
        done.append(m.dest)
    return done


JUNK = {".txt", ".nfo", ".ini", ".db", ".url", ".log", ".m3u", ".m3u8", ".cue", ".sfv", ".md5"}


def prune(root: str, keep_root: bool = True, dry_run: bool = False) -> list[str]:
    """Delete dirs under root that hold only junk files. Returns what remains
    unexpectedly (non-junk files left behind) so the caller can report it."""
    leftovers = []
    for dp, dirs, files in os.walk(root, topdown=False):
        real = [f for f in files if os.path.splitext(f)[1].lower() not in JUNK and f.lower() != "thumbs.db"]
        if real:
            leftovers += [os.path.join(dp, f) for f in real]
            continue
        if os.listdir(dp) and any(os.path.isdir(os.path.join(dp, d)) for d in os.listdir(dp)):
            continue  # still has a non-empty subdir
        if keep_root and os.path.normpath(dp) == os.path.normpath(root):
            continue
        log.info("%s %s", "would remove" if dry_run else "remove", dp)
        if not dry_run:
            shutil.rmtree(dp)
    return leftovers
