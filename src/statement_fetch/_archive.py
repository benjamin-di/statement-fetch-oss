"""Read-only verification of a local archive, independent of provider plugins."""
from __future__ import annotations

import stat
from collections import Counter
from pathlib import Path
from typing import Any

from ._receipts import _import_legacy_manifest, read_receipts
from ._staging import sha256_file
from ._validators import inspect_generic_file


def _file_status(path: Path, entry: dict[str, Any]) -> str:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return "unsafe"
        if info.st_size != entry["bytes"] or sha256_file(path) != entry["sha256"]:
            return "modified"
        if not info.st_size:
            return "invalid"
        check = inspect_generic_file(path)
        if not check.valid:
            return "invalid"
        if check.restricted:
            return "restricted"
        return "digest_only" if check.kind in {"other", "image"} else "verified"
    except FileNotFoundError:
        return "missing"
    except (ValueError, OSError, RuntimeError):
        return "unreadable"


def verify_archive(root: Path) -> dict[str, Any]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Expected a local archive directory")
    try:
        entries = read_receipts(root)
        source = "receipts"
    except FileNotFoundError:
        entries = list(_import_legacy_manifest(root, strict=True).values())
        source = "last_manifest"
    if not entries:
        raise ValueError("No receipts available to verify")
    rows = [{"name": e["name"], "status": _file_status(root / e["name"], e)} for e in entries]
    counts = Counter(row["status"] for row in rows)
    return {
        "ok": not (counts.keys() - {"verified", "restricted", "digest_only"}),
        "source": source, "files": rows, "counts": dict(counts),
    }
