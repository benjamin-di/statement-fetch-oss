"""Pilot windowing and persistent round-robin monthly batching for `statement-fetch`.

Reserved filenames inside the batch root directory:
- `.statement-fetch-batches.json`: owner-only (`0o600`) cursor state keyed by opaque SHA-256 scope digests.
- `.statement-fetch-batches.<pid>.<hex>.part`: transient atomic-write temp files (removed on completion).
"""
from __future__ import annotations

import calendar
import errno
import hashlib
import json
import os
import re
import secrets
import stat
from datetime import date, datetime
from pathlib import Path

from ._receipts import _lock_receipts
from ._staging import open_private_exclusive

CURSOR_FILENAME = ".statement-fetch-batches.json"
CURSOR_TEMP_PREFIX = ".statement-fetch-batches."
CURSOR_SCHEMA = "statement-fetch.batch-cursors.v1"
MAX_CURSORS = 256
MAX_CURSOR_BYTES = 65_536

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _month_index(d: date) -> int:
    return d.year * 12 + (d.month - 1)


def _month_first_day(idx: int) -> date:
    year, month0 = divmod(idx, 12)
    return date(year, month0 + 1, 1)


def _month_last_day(idx: int) -> date:
    year, month0 = divmod(idx, 12)
    month = month0 + 1
    return date(year, month, calendar.monthrange(year, month)[1])


def _slice_count(start: date, end: date, batch_months: int) -> int:
    total_months = _month_index(end) - _month_index(start) + 1
    return (total_months + batch_months - 1) // batch_months


def _slice_at(start: date, end: date, batch_months: int, index: int) -> tuple[date, date]:
    start_m = _month_index(start)
    end_m = _month_index(end)
    hi_m = end_m - index * batch_months
    lo_m = max(start_m, hi_m - batch_months + 1)
    return (max(start, _month_first_day(lo_m)), min(end, _month_last_day(hi_m)))


def _scope_key(
    *,
    provider: str,
    accounts: tuple[str, ...],
    artifacts: tuple[str, ...],
    start: date,
    end: date,
    batch_months: int,
) -> str:
    payload = {
        "schema": CURSOR_SCHEMA,
        "provider": provider.strip().lower(),
        "accounts": sorted({a.strip() for a in accounts if a.strip() and a.strip().lower() != "all"}),
        "artifacts": sorted({a.strip().lower() for a in artifacts if a.strip()}),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "batch_months": batch_months,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_root(root: Path) -> Path:
    raw = Path(root).expanduser()
    if raw.is_symlink():
        raise ValueError(f"Batch root symlink not allowed: {raw}")
    if raw.exists() and not raw.is_dir():
        raise ValueError(f"Batch root is not a directory: {raw}")
    return raw.resolve()


def _read_cursors(cursor_path: Path) -> dict[str, int]:
    if cursor_path.is_symlink():
        raise ValueError(f"Batch cursor symlink not allowed: {cursor_path}")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(cursor_path), flags)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Batch cursor symlink not allowed: {cursor_path}") from exc
        if exc.errno == errno.EISDIR:
            raise ValueError(f"Batch cursor path is not a regular file: {cursor_path}") from exc
        raise ValueError(f"Unable to read batch cursor file {cursor_path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Batch cursor path is not a regular file: {cursor_path}")
        if st.st_size > MAX_CURSOR_BYTES:
            raise ValueError(f"Batch cursor file exceeds maximum size ({MAX_CURSOR_BYTES} bytes): {cursor_path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read(MAX_CURSOR_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw_bytes) > MAX_CURSOR_BYTES:
        raise ValueError(f"Batch cursor file exceeds maximum size ({MAX_CURSOR_BYTES} bytes): {cursor_path}")
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Corrupt batch cursor file {cursor_path}: {exc}") from exc

    if not isinstance(parsed, dict) or set(parsed.keys()) != {"schema", "cursors"}:
        raise ValueError(f"Unrecognized batch cursor file format (refusing to overwrite): {cursor_path}")
    if parsed.get("schema") != CURSOR_SCHEMA:
        raise ValueError(f"Unsupported batch cursor schema (refusing to overwrite): {cursor_path}")
    raw_cursors = parsed.get("cursors")
    if not isinstance(raw_cursors, dict) or len(raw_cursors) > MAX_CURSORS:
        raise ValueError(f"Invalid batch cursor map in {cursor_path}")

    out: dict[str, int] = {}
    for k, v in raw_cursors.items():
        if not isinstance(k, str) or not _HEX64_RE.fullmatch(k):
            raise ValueError(f"Invalid batch cursor key in {cursor_path}")
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"Invalid batch cursor value in {cursor_path}")
        out[k] = v
    return out


def _write_cursors_atomic(root_dir: Path, cursor_path: Path, cursors: dict[str, int]) -> None:
    if root_dir.is_symlink():
        raise ValueError(f"Batch root symlink not allowed: {root_dir}")
    if not root_dir.exists():
        root_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not root_dir.is_dir():
        raise ValueError(f"Batch root is not a directory: {root_dir}")

    if cursor_path.is_symlink():
        raise ValueError(f"Batch cursor symlink not allowed: {cursor_path}")
    if cursor_path.exists() and not cursor_path.is_file():
        raise ValueError(f"Batch cursor path is not a regular file: {cursor_path}")

    encoded = (json.dumps({"schema": CURSOR_SCHEMA, "cursors": cursors}, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    if len(encoded) > MAX_CURSOR_BYTES:
        raise ValueError(f"Batch cursor state exceeds maximum size ({MAX_CURSOR_BYTES} bytes).")

    tmp = root_dir / f"{CURSOR_TEMP_PREFIX}{os.getpid()}.{secrets.token_hex(6)}.part"
    try:
        with open_private_exclusive(tmp) as wf:
            wf.write(encoded)
            wf.flush()
            os.fsync(wf.fileno())
        os.replace(tmp, cursor_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def select_window(
    start: date,
    end: date,
    *,
    pilot: bool,
    batch_months: int | None,
    root: Path | None,
    provider: str,
    artifacts: tuple[str, ...],
    accounts: tuple[str, ...],
    advance: bool,
    expected: tuple[date, date] | None = None,
) -> tuple[date, date]:
    """Select the effective `(start, end)` window for pilot or round-robin monthly batching."""
    if isinstance(start, datetime) or isinstance(end, datetime) or not isinstance(start, date) or not isinstance(end, date):
        raise TypeError("start and end must be datetime.date instances.")
    if start > end:
        raise ValueError(f"start date ({start.isoformat()}) must not be after end date ({end.isoformat()}).")
    if pilot and batch_months is not None:
        raise ValueError("--pilot and --batch-months are mutually exclusive.")
    if pilot:
        return (max(start, date(end.year, end.month, 1)), end)
    if batch_months is None:
        return (start, end)
    if isinstance(batch_months, bool) or not isinstance(batch_months, int) or batch_months <= 0:
        raise ValueError("--batch-months must be a positive integer.")
    if root is None:
        raise ValueError("--batch-months requires an explicit persistent output directory.")

    root_dir = _validate_root(root)
    cursor_path = root_dir / CURSOR_FILENAME
    key = _scope_key(
        provider=provider,
        accounts=accounts,
        artifacts=artifacts,
        start=start,
        end=end,
        batch_months=batch_months,
    )
    count = _slice_count(start, end, batch_months)
    if not advance:
        cursors = _read_cursors(cursor_path) if root_dir.exists() else {}
        return _slice_at(start, end, batch_months, cursors.get(key, 0) % count)

    root_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    with _lock_receipts(root_dir):
        cursors = _read_cursors(cursor_path)
        current_idx = cursors.get(key, 0) % count
        window = _slice_at(start, end, batch_months, current_idx)
        if expected is not None and expected != window:
            raise ValueError("Batch window changed during planning. Retry this command.")
        cursors.pop(key, None)
        cursors[key] = (current_idx + 1) % count
        while len(cursors) > MAX_CURSORS:
            cursors.pop(next(iter(cursors)))
        _write_cursors_atomic(root_dir, cursor_path, cursors)

    return window
