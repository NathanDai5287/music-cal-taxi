"""Safe zip extraction with the defenses a plain extractall() skips.

The two real risks are a zip that unpacks to absurd size (a zip bomb) and an
entry whose name walks outside the extract directory. We cap entry count,
total and per-file size, and the compression ratio, and we confirm every
destination lands inside the tree we told it to unpack into.
"""
from __future__ import annotations

import os
import zipfile

MAX_ENTRIES = 10_000
MAX_TOTAL = 20 * 1024**3          # 20 GB uncompressed
MAX_FILE = 5 * 1024**3            # 5 GB single entry
MAX_RATIO = 100.0                 # uncompressed / compressed

SYMLINK_FLAG = 0o120000
_SKIP = ("__MACOSX/", ".DS_Store")


class ZipError(ValueError):
    """The archive is fine to reject; the reason is safe to show a user."""


def _dest_inside(root: str, name: str) -> str:
    """Join name under root and prove the result is really under root."""
    root = os.path.realpath(root)
    dest = os.path.realpath(os.path.join(root, name))
    if dest != root and not dest.startswith(root + os.sep):
        raise ZipError("archive entry escapes the import folder")
    return dest


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == SYMLINK_FLAG


def safe_extract(zip_path: str, dest_dir: str) -> list[str]:
    """Unpack every file in the archive under dest_dir. Returns file paths."""
    os.makedirs(dest_dir, exist_ok=True)
    out: list[str] = []
    total = 0
    with zipfile.ZipFile(zip_path) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_ENTRIES:
            raise ZipError(f"archive has too many files ({len(infos)})")
        for i in infos:
            if any(i.filename.startswith(s) or i.filename.endswith(s) for s in _SKIP):
                continue
            if _is_symlink(i):
                raise ZipError(f"{i.filename}: symlinks are not allowed in an archive")
            total += i.file_size
            if i.file_size > MAX_FILE:
                raise ZipError(f"{i.filename} is {i.file_size / 1e9:.1f} GB, too large")
            if total > MAX_TOTAL:
                raise ZipError("archive unpacks to more than 20 GB")
            if i.compress_size and i.file_size / i.compress_size > MAX_RATIO:
                raise ZipError(f"{i.filename} is suspiciously compressed")
            dest = _dest_inside(dest_dir, i.filename)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(i) as src, open(dest, "wb") as dst:
                for chunk in iter(lambda: src.read(1 << 20), b""):
                    dst.write(chunk)
            out.append(dest)
    return out
