"""Bounded reads of untrusted archive references. Never search by basename."""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from .models import ArchiveSource


def _approved(path: Path, roots: tuple[Path, ...]) -> None:
    if (
        not path.is_absolute()
        or ".." in path.parts
        or not any(root.is_absolute() and path.is_relative_to(root) for root in roots)
    ):
        raise ValueError("outside_approved_roots")


def resolve_file(source: ArchiveSource, raw: str) -> Path:
    if not raw or len(raw) > 4096 or any(ord(c) < 32 for c in raw):
        raise ValueError("invalid_path")
    win = PureWindowsPath(raw)
    if raw.startswith(("\\", "//")) or (win.drive and not win.is_absolute()):
        raise ValueError("invalid_drive")
    origin: PurePath = win if win.drive or "\\" in raw else PurePosixPath(raw)
    parts = origin.parts[1:] if origin.anchor else origin.parts
    if not parts or any(
        p in {".", ".."}
        or ":" in p
        or p.endswith((".", " "))
        or p.casefold() in {"manual review", "logs", "diagnostics", "backups"}
        for p in parts
    ):
        raise ValueError("reserved_path")
    targets = set()
    for prefix, destination in source.path_maps:
        start = type(origin)(prefix)
        if start.is_absolute() and origin.is_relative_to(start):
            targets.add(destination.joinpath(*origin.relative_to(start).parts))
    if len(targets) > 1:
        raise ValueError("ambiguous_path_map")
    if targets:
        path = targets.pop()
    elif origin.is_absolute():
        path = Path(raw)
        if not path.is_absolute() or bool(win.drive) != (os.name == "nt"):
            raise ValueError("path_map_required")
    else:
        path = source.index.parent.joinpath(*parts)
    _approved(path, source.roots)
    return path


def _plain_stat(path: Path) -> os.stat_result:
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("link_in_path")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not_regular_file")
    return info


def _open_fd(path: Path) -> int:
    if os.name == "nt":
        # Check file identity against the non-reparse path before reading.
        return os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags, dir_fd=parent)
    finally:
        os.close(parent)


def _version(info: os.stat_result, *, cross_api: bool = False) -> tuple[int, ...]:
    common = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    # Windows can expose different ctime values via lstat and fstat.
    # Still compare each API's full version before and after the read.
    if cross_api and os.name == "nt":
        return common
    return (*common, info.st_ctime_ns)


def read_file(path: Path, roots: tuple[Path, ...], limit: int) -> bytes:
    """Read exactly one version, detecting replacement, growth and truncation."""
    _approved(path, roots)
    initial = _plain_stat(path)
    if initial.st_size > limit:
        raise ValueError("size_limit")
    fd = _open_fd(path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or _version(
            info, cross_api=True
        ) != _version(initial, cross_api=True):
            raise ValueError("source_changed")
        buf = bytearray()
        while len(buf) <= info.st_size:
            block = os.read(fd, min(1024 * 1024, info.st_size + 1 - len(buf)))
            if not block:
                break
            buf.extend(block)
        if (
            len(buf) != info.st_size
            or _version(os.fstat(fd)) != _version(info)
            or _version(_plain_stat(path)) != _version(initial)
        ):
            raise ValueError("source_changed")
        return bytes(buf)
    finally:
        os.close(fd)


def fingerprint(path: Path) -> str:
    """Cheap local hint only. Never sufficient for acceptance or transmission."""
    return repr(_version(_plain_stat(path)))
