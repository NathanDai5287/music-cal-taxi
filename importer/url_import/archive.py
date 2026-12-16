"""Safe zip extraction with the defenses a plain extractall() skips.

The two real risks are a zip that unpacks to absurd size (a zip bomb) and an
entry whose name walks outside the extract directory. We cap entry count,
total and per-file size (both header pre-check AND actual streamed bytes), free
disk space, and the compression ratio, reject symlinks, and confirm every
destination lands strictly inside the target directory — including nested zips.
"""
from __future__ import annotations

import os
import shutil
import zipfile
import zlib
from dataclasses import dataclass
from typing import Callable

MAX_ENTRIES = 10_000
MAX_TOTAL = 20 * 1024**3          # 20 GB uncompressed
MAX_FILE = 5 * 1024**3            # 5 GB single entry
MAX_RATIO = 100.0                 # uncompressed / compressed
RATIO_MIN_BYTES = 10 * 1024**2    # ignore ratio on tiny files (.cue/.lrc/.log)

SYMLINK_FLAG = 0o120000
CHUNK = 1 << 20


class ZipError(ValueError):
    """The archive is fine to reject; the reason is safe to show a user."""


@dataclass
class Budget:
    max_entries: int = MAX_ENTRIES
    max_total: int = MAX_TOTAL
    max_file: int = MAX_FILE
    max_ratio: float = MAX_RATIO
    entries: int = 0
    bytes: int = 0


def _is_junk(filename: str) -> bool:
    parts = [p for p in filename.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    if any(p == "__MACOSX" or p == ".DS_Store" for p in parts):
        return True
    if parts[-1].startswith("._"):
        return True
    return False


def _dest_inside(root: str, name: str) -> str:
    """Join name under root and prove the result is strictly inside root."""
    root = os.path.realpath(root)
    norm = name.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        raise ZipError("archive entry escapes the import folder")
    dest = os.path.realpath(os.path.join(root, norm))
    if dest == root or not dest.startswith(root + os.sep):
        raise ZipError("archive entry escapes the import folder")
    return dest


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == SYMLINK_FLAG


def safe_extract(
    zip_path: str,
    dest_dir: str,
    check_cancel: Callable[[], None] | None = None,
    budget: Budget | None = None,
) -> list[str]:
    """Unpack every file in the archive strictly under dest_dir. Returns file paths."""
    os.makedirs(dest_dir, exist_ok=True)
    b = budget or Budget()
    out: list[str] = []
    try:
        zf_ctx = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise ZipError("archive is corrupt or not a valid zip file") from e

    with zf_ctx as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if b.entries + len(infos) > b.max_entries:
            raise ZipError(f"archive has too many files ({b.entries + len(infos)})")
        try:
            free_bytes = shutil.disk_usage(dest_dir).free
        except OSError:
            free_bytes = None
        free_cap = int(free_bytes * 0.9) if free_bytes is not None else None
        written_this_call = 0

        for i in infos:
            if check_cancel:
                check_cancel()
            if _is_junk(i.filename):
                continue
            if _is_symlink(i):
                raise ZipError(f"{i.filename}: symlinks are not allowed in an archive")
            b.entries += 1
            if b.entries > b.max_entries:
                raise ZipError(f"archive has too many files ({b.entries})")

            # Fast pre-check against header values before opening stream.
            if i.file_size > b.max_file:
                raise ZipError(f"{i.filename} is {i.file_size / 1e9:.1f} GB, too large")
            if b.bytes + i.file_size > b.max_total:
                raise ZipError("archive unpacks to more than 20 GB")
            if i.compress_size == 0 and i.file_size > 0 and i.compress_type != zipfile.ZIP_STORED:
                raise ZipError(f"{i.filename} has invalid compression metadata")
            if i.file_size >= RATIO_MIN_BYTES and i.compress_size and (i.file_size / i.compress_size) > b.max_ratio:
                raise ZipError(f"{i.filename} is suspiciously compressed")

            dest = _dest_inside(dest_dir, i.filename)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            entry_written = 0
            try:
                with zf.open(i) as src, open(dest, "wb") as dst:
                    while True:
                        if check_cancel:
                            check_cancel()
                        chunk = src.read(CHUNK)
                        if not chunk:
                            break
                        entry_written += len(chunk)
                        b.bytes += len(chunk)
                        written_this_call += len(chunk)
                        if entry_written > b.max_file:
                            raise ZipError(f"{i.filename} exceeds the single-file size limit")
                        if b.bytes > b.max_total:
                            raise ZipError("archive unpacks to more than 20 GB")
                        if free_cap is not None and written_this_call > free_cap:
                            raise ZipError("not enough free disk space to unpack archive")
                        if (
                            entry_written >= RATIO_MIN_BYTES
                            and i.compress_type != zipfile.ZIP_STORED
                            and entry_written / max(i.compress_size, 1) > b.max_ratio
                        ):
                            raise ZipError(f"{i.filename} is suspiciously compressed")
                        dst.write(chunk)
            except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as e:
                _unlink_quiet(dest)
                raise ZipError("archive is corrupt or encrypted") from e
            except BaseException:
                _unlink_quiet(dest)
                raise
            out.append(dest)
    return out


def extract_recursive(
    zip_path: str,
    dest_dir: str,
    check_cancel: Callable[[], None] | None = None,
    max_depth: int = 3,
    budget: Budget | None = None,
) -> None:
    """Safely unpack zip_path into dest_dir and recursively unpack any nested .zip files."""
    b = budget or Budget()
    safe_extract(zip_path, dest_dir, check_cancel=check_cancel, budget=b)
    _unlink_quiet(zip_path)
    expand_nested(dest_dir, check_cancel=check_cancel, max_depth=max_depth, budget=b)


def expand_nested(
    root: str,
    check_cancel: Callable[[], None] | None = None,
    max_depth: int = 3,
    budget: Budget | None = None,
) -> None:
    """Unpack every .zip under root using safe_extract with a shared budget."""
    b = budget or Budget()
    for _ in range(max_depth):
        found = False
        for dp, _, files in os.walk(root):
            for f in sorted(files):
                if check_cancel:
                    check_cancel()
                if not f.lower().endswith(".zip"):
                    continue
                z = os.path.join(dp, f)
                if os.path.islink(z):
                    _unlink_quiet(z)
                    continue
                found = True
                dest = os.path.join(dp, os.path.splitext(f)[0])
                safe_extract(z, dest, check_cancel=check_cancel, budget=b)
                _unlink_quiet(z)
        if not found:
            return


def _unlink_quiet(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
