"""Private atomic `0600` durable local receipt index for explicit persistent stage directories."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows uses msvcrt locking below.
    fcntl = None  # type: ignore[assignment]

from ._contracts import MANIFEST_SCHEMA_VERSION

RECEIPTS_SCHEMA_VERSION = 1
RECEIPTS_FILENAME = ".statement-fetch-receipts.json"
RECEIPTS_LOCK_FILENAME = ".statement-fetch-receipts.lock"
RESERVED_RECEIPT_NAMES = frozenset({
    RECEIPTS_FILENAME,
    RECEIPTS_LOCK_FILENAME,
    "statement-fetch-receipts.json",
    "statement-fetch-receipts.lock",
})
RESERVED_RECEIPT_PREFIXES = (
    ".statement-fetch-receipts",
    "statement-fetch-receipts.",
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ENTRY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}$")
_OPTIONAL_STRING_FIELDS = (
    "currency",
    "observed_start",
    "observed_end",
    "title",
    "doc_type",
    "category",
    "scope",
    "account_ref",
    "mask",
    "product",
    "rel",
)


def _is_valid_entry_name(name: str) -> bool:
    if not _SAFE_ENTRY_NAME_RE.fullmatch(name):
        return False
    low = name.lower()
    if low == "manifest.json" or low in RESERVED_RECEIPT_NAMES:
        return False
    if low.startswith(".manifest") or low.startswith(RESERVED_RECEIPT_PREFIXES):
        return False
    return True


def _validate_entry(
    raw: Any,
    *,
    expected_name: str | None = None,
    expected_provider: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize a single verified receipt entry, stripping non-manifest fields."""
    if not isinstance(raw, Mapping):
        raise ValueError("Receipt entry must be an object")

    name = raw.get("name")
    if not isinstance(name, str) or not _is_valid_entry_name(name):
        raise ValueError(f"Invalid receipt entry name: {name!r}")
    if expected_name is not None and name != expected_name:
        raise ValueError(f"Receipt entry key {expected_name!r} does not match name {name!r}")

    path = raw.get("path")
    if path != name:
        raise ValueError(f"Receipt entry path {path!r} must equal name {name!r}")

    provider = raw.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError(f"Invalid receipt entry provider for {name!r}")
    if expected_provider is not None and provider != expected_provider:
        raise ValueError(f"Receipt entry provider {provider!r} does not match {expected_provider!r}")

    artifact_id = raw.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id.strip():
        raise ValueError(f"Invalid receipt entry artifact_id for {name!r}")

    kind = raw.get("kind")
    if not isinstance(kind, str):
        raise ValueError(f"Invalid receipt entry kind for {name!r}")

    period = raw.get("period")
    if not isinstance(period, str):
        raise ValueError(f"Invalid receipt entry period for {name!r}")

    digest = raw.get("sha256")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ValueError(f"Invalid receipt entry sha256 for {name!r}")

    size = raw.get("bytes")
    if type(size) is not int or size < 0:
        raise ValueError(f"Invalid receipt entry bytes for {name!r}")

    if raw.get("valid") is not True:
        raise ValueError(f"Receipt entry for {name!r} is not marked valid")

    entry: dict[str, Any] = {
        "artifact_id": artifact_id,
        "name": name,
        "path": name,
        "sha256": digest,
        "bytes": size,
        "provider": provider,
        "kind": kind,
        "period": period,
        "valid": True,
    }

    for field_name in _OPTIONAL_STRING_FIELDS:
        if field_name in raw and raw[field_name] is not None:
            val = raw[field_name]
            if not isinstance(val, str):
                raise ValueError(f"Invalid receipt entry field {field_name!r} for {name!r}")
            if val:
                entry[field_name] = val

    if "facts_missing" in raw and raw["facts_missing"] is not None:
        fm = raw["facts_missing"]
        if not isinstance(fm, list) or not all(isinstance(item, str) for item in fm):
            raise ValueError(f"Invalid receipt entry facts_missing for {name!r}")
        if fm:
            entry["facts_missing"] = list(fm)

    if "content_addressed" in raw and raw["content_addressed"] is not None:
        ca = raw["content_addressed"]
        if not isinstance(ca, bool):
            raise ValueError(f"Invalid receipt entry content_addressed for {name!r}")
        entry["content_addressed"] = ca

    if "rows" in raw and raw["rows"] is not None:
        rows = raw["rows"]
        if type(rows) is not int or rows < 0:
            raise ValueError(f"Invalid receipt entry rows for {name!r}")
        entry["rows"] = rows

    if "meta" in raw and raw["meta"] is not None:
        meta = raw["meta"]
        if not isinstance(meta, Mapping):
            raise ValueError(f"Invalid receipt entry meta for {name!r}")
        clean_meta: dict[str, str] = {}
        for mk, mv in meta.items():
            if not isinstance(mk, str) or not isinstance(mv, str):
                raise ValueError(f"Invalid receipt entry meta pair for {name!r}")
            if mv:
                clean_meta[mk] = mv
        if clean_meta:
            entry["meta"] = clean_meta

    return entry


def _open_regular_readonly(path: Path) -> bytes:
    """Read a regular non-symlink file without following symlinks."""
    if path.is_symlink():
        raise ValueError(f"Refusing to read symlink receipt file: {path.name!r}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing to read symlink receipt file: {path.name!r}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Receipt path is not a regular file: {path.name!r}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _write_atomic_private(dest: Path, text: str) -> None:
    """Atomically write UTF-8 text to a non-symlink destination with `0o600` permissions."""
    if dest.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink receipt file: {dest.name!r}")
    if dest.exists() and not dest.is_file():
        raise ValueError(f"Receipt destination is not a regular file: {dest.name!r}")
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.part"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as wf:
            fd = -1
            wf.write(text.encode("utf-8"))
            wf.flush()
            os.fsync(wf.fileno())
        if dest.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink receipt file: {dest.name!r}")
        tmp.replace(dest)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _lock_receipts(root: Path) -> Iterator[None]:
    """Acquire an exclusive `0o600` advisory lock for receipt read-modify-write."""
    if root.is_symlink():
        raise ValueError(f"Refusing to lock symlink stage directory: {root}")
    lock_path = root / RECEIPTS_LOCK_FILENAME
    if lock_path.is_symlink():
        raise ValueError(f"Refusing to use symlink receipt lock: {lock_path.name!r}")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing to use symlink receipt lock: {lock_path.name!r}") from exc
        raise
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Receipt lock path is not a regular file: {lock_path.name!r}")
        if sys.platform == "win32":
            import msvcrt

            # Closing the descriptor releases this byte-range lock.
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        else:
            raise OSError("Receipt locking unavailable")
        yield
    finally:
        if locked and fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_receipt_map(root: Path) -> dict[str, dict[str, Any]]:
    """Read and strictly validate the durable receipt index in `root`."""
    if root.is_symlink():
        raise ValueError(f"Refusing to read receipts from symlink directory: {root}")
    receipt_path = root / RECEIPTS_FILENAME
    raw_bytes = _open_regular_readonly(receipt_path)
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Corrupt receipt index: {receipt_path}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Corrupt receipt index (expected JSON object): {receipt_path}")
    if type(payload.get("schema_version")) is not int or payload.get("schema_version") != RECEIPTS_SCHEMA_VERSION:
        raise ValueError(f"Unsupported receipt index schema_version: {payload.get('schema_version')!r}")
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, dict):
        raise ValueError(f"Corrupt receipt index (missing entries map): {receipt_path}")
    entries: dict[str, dict[str, Any]] = {}
    for key, val in raw_entries.items():
        if not isinstance(key, str):
            raise ValueError(f"Corrupt receipt index entry key: {key!r}")
        entries[key] = _validate_entry(val, expected_name=key)
    return entries


def _import_legacy_manifest(root: Path, *, strict: bool) -> dict[str, dict[str, Any]]:
    """Import verified artifact entries from a compatible legacy `manifest.json`."""
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("Refusing to read symlink manifest.json")
    try:
        raw_bytes = _open_regular_readonly(manifest_path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise ValueError("Unable to read legacy manifest.json") from None
        return {}

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError("Corrupt legacy manifest.json") from exc
        return {}

    if (
        not isinstance(payload, dict)
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != MANIFEST_SCHEMA_VERSION
        or not isinstance(payload.get("artifacts"), list)
    ):
        if strict:
            raise ValueError("Unsupported or invalid legacy manifest.json")
        return {}

    provider = payload.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        if strict:
            raise ValueError("Legacy manifest.json missing provider")
        return {}

    entries: dict[str, dict[str, Any]] = {}
    seen_names: set[str] = set()
    for item in payload["artifacts"]:
        if not isinstance(item, dict):
            if strict:
                raise ValueError("Invalid artifact entry in legacy manifest.json")
            return {}
        name = item.get("name")
        if not isinstance(name, str) or name in seen_names:
            if strict:
                raise ValueError(f"Duplicate or invalid artifact name in legacy manifest.json: {name!r}")
            return {}
        seen_names.add(name)
        if item.get("valid") is not True:
            continue
        try:
            validated = _validate_entry(item, expected_provider=provider)
        except ValueError:
            if strict:
                raise
            return {}
        entries[validated["name"]] = validated
    return entries


def _merge_nonconflicting_legacy(
    target: Path,
    existing: Mapping[str, dict[str, Any]],
    legacy: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge compatible legacy manifest entries without overwriting verified index entries."""
    merged = dict(existing)
    for name, item in legacy.items():
        if name in merged:
            continue
        candidate = target / name
        if candidate.is_symlink() or not candidate.is_file():
            continue
        merged[name] = item
    return merged


def preflight_receipts(root: Path) -> None:
    """Validate receipt store integrity before publishing new artifacts into `root`."""
    target = Path(root)
    if target.is_symlink():
        raise ValueError(f"Refusing to write receipts into symlink directory: {target}")
    lock_path = target / RECEIPTS_LOCK_FILENAME
    if lock_path.is_symlink():
        raise ValueError(f"Refusing to use symlink receipt lock: {lock_path.name!r}")
    if lock_path.exists() and not lock_path.is_file():
        raise ValueError(f"Receipt lock path is not a regular file: {lock_path.name!r}")
    receipt_path = target / RECEIPTS_FILENAME
    if receipt_path.is_symlink() or receipt_path.exists():
        _read_receipt_map(target)
    manifest_path = target / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("Refusing to read symlink manifest.json")


def read_receipts(root: Path) -> list[dict[str, Any]]:
    """Read-only inspection of durable local receipts in `root` for offline archive verification.

    Returns verified receipt entries sorted by filename, each containing `provider` plus standard
    manifest artifact fields (`name`, `path`, `sha256`, `bytes`, `artifact_id`, `kind`, `period`,
    `valid`, and optional artifact metadata). Raises `FileNotFoundError` if the receipt index is
    absent, or `ValueError` if it is corrupt or unsafe.
    """
    entries = _read_receipt_map(Path(root))
    return [entries[name] for name in sorted(entries)]


def load_receipts_for_reuse(root: Path) -> dict[str, dict[str, Any]]:
    """Read-only load of durable receipts for local reuse, merging nonconflicting legacy entries."""
    target = Path(root)
    if target.is_symlink():
        raise ValueError(f"Refusing to read receipts from symlink directory: {target}")
    receipt_path = target / RECEIPTS_FILENAME
    if receipt_path.is_symlink() or receipt_path.exists():
        existing = _read_receipt_map(target)
        legacy = _import_legacy_manifest(target, strict=False)
        return _merge_nonconflicting_legacy(target, existing, legacy)
    return _import_legacy_manifest(target, strict=True)


def merge_receipts(
    root: Path,
    entries: Iterable[Mapping[str, Any]],
    *,
    remove_names: Iterable[str] = (),
    import_legacy: bool = True,
) -> bool:
    """Atomically merge verified receipt entries into `root` under an exclusive file lock.

    Imports compatible nonconflicting legacy `manifest.json` entries without overwriting verified
    index entries. Preserves previously verified entries for files not touched in this call. Never
    overwrites a corrupt receipt index. Returns True if the receipt index was written, False if
    unchanged.
    """
    target = Path(root)
    if target.is_symlink():
        raise ValueError(f"Refusing to write receipts into symlink directory: {target}")

    new_valid: list[dict[str, Any]] = []
    for raw in entries:
        if isinstance(raw, Mapping) and raw.get("valid") is True:
            new_valid.append(_validate_entry(raw))
    removals = [str(name) for name in remove_names if name]

    receipt_path = target / RECEIPTS_FILENAME
    manifest_path = target / "manifest.json"
    if (
        not new_valid
        and not removals
        and not receipt_path.is_symlink()
        and not receipt_path.exists()
        and (not import_legacy or (not manifest_path.is_symlink() and not manifest_path.exists()))
    ):
        return False

    with _lock_receipts(target):
        if receipt_path.is_symlink() or receipt_path.exists():
            existing = _read_receipt_map(target)
            existed = True
            legacy = _import_legacy_manifest(target, strict=False) if import_legacy else {}
            merged = _merge_nonconflicting_legacy(target, existing, legacy)
        else:
            existing = _import_legacy_manifest(target, strict=False) if import_legacy else {}
            existed = False
            merged = dict(existing)

        if not existed and not merged and not new_valid:
            return False

        for rname in removals:
            if rname in merged:
                rpath = target / rname
                if not rpath.exists() and not rpath.is_symlink():
                    merged.pop(rname, None)
        for item in new_valid:
            merged[item["name"]] = item

        if existed and merged == existing:
            return False

        payload = {
            "schema_version": RECEIPTS_SCHEMA_VERSION,
            "entries": {name: merged[name] for name in sorted(merged)},
        }
        _write_atomic_private(
            receipt_path,
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        return True
