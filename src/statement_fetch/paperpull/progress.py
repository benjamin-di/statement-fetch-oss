"""Read-only structured progress.json parsing and O(1) lookup indexing."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

MAX_PROGRESS_BYTES = 32 * 1024 * 1024
MAX_PROGRESS_RECORDS = 100_000
MAX_PROGRESS_FILES_PER_RECORD = 256

_PART_RE = re.compile(r"^\s*\d+\s+of\s+(\d+)\s*$", re.IGNORECASE)
_PATH_SPLIT_RE = re.compile(r"[/\\]+")


@dataclass(frozen=True)
class ProgressFile:
    component: str
    raw_path: str
    size: int | None = None
    pages: int | None = None


@dataclass(frozen=True)
class ProgressRecord:
    key: str
    key_digest: str
    document_id_digest: str
    state: str
    downloaded_ok: bool | None
    imported: bool
    account: str
    purchase_type: str
    order_number: str
    purchase_date: str
    category: str
    date: str
    title: str
    period: str
    retained_files: tuple[ProgressFile, ...]
    excluded_paths: frozenset[str]
    has_omitted_companions: bool
    expected_companion_count: int | None
    notes: str = ""
    account_id: str = field(default="", repr=False)


@dataclass(frozen=True)
class ProgressSnapshot:
    records: tuple[ProgressRecord, ...]
    by_key: dict[str, ProgressRecord]
    by_digest: dict[str, ProgressRecord | None]
    by_path: dict[str, ProgressRecord | None]
    excluded_paths: frozenset[str]
    warnings: tuple[str, ...] = ()
    digest_collisions: dict[str, frozenset[str]] = field(default_factory=dict)
    path_collisions: dict[str, frozenset[str]] = field(default_factory=dict)


def document_key_digest(raw_key: str) -> str:
    """Compute the SHA-256 document key digest used by PaperPull CSV indexes."""
    if not raw_key:
        return ""
    payload = ("paperpull document id\0" + raw_key).encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()


def named_document_id_digest(document_id: str) -> str:
    """Compute the SHA-256 digest of a provider document_id."""
    if not document_id:
        return ""
    return document_key_digest("id\0" + document_id)


def normalize_raw_path(raw: str) -> str:
    """Normalize a raw archive path string for O(1) equality matching."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    return cleaned.replace("\\", "/").casefold()


def stable_path_component(prefix: str, norm_path: str) -> str:
    """Return a deterministic, order-independent component key derived from norm_path."""
    digest = hashlib.sha256(norm_path.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}:{digest}"


def is_manual_review_path(raw: str) -> bool:
    """Return True if any directory segment of raw_path is 'Manual Review'."""
    cleaned = raw.strip()
    if not cleaned:
        return False
    parts = [p for p in _PATH_SPLIT_RE.split(cleaned) if p]
    if len(parts) <= 1:
        return False
    return any(seg.casefold() == "manual review" for seg in parts[:-1])


def is_pdf_path(raw: str) -> bool:
    """Return True if raw_path has a .pdf filename suffix (case-insensitive)."""
    cleaned = raw.strip()
    if not cleaned:
        return False
    parts = [p for p in _PATH_SPLIT_RE.split(cleaned) if p]
    if not parts:
        return False
    return parts[-1].casefold().endswith(".pdf")


def parse_non_negative_int(value: Any) -> int | None:
    """Parse a non-negative integer from CSV/JSON values, rejecting bools."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
            return None
        return int(cleaned)
    return None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_part_total(part_value: Any) -> int | None:
    if not isinstance(part_value, str):
        return None
    match = _PART_RE.match(part_value)
    if match is None:
        return None
    total = int(match.group(1))
    return total if total > 0 else None


def _extract_record(
    key: str,
    raw: dict[str, Any],
    *,
    max_files: int,
) -> tuple[ProgressRecord, bool]:
    """Extract structured file references from one progress.json entry (never Notes)."""
    imported = "imported_at" in raw and raw["imported_at"] not in (None, False, "")
    state = _text(raw.get("state"))
    raw_downloaded_ok = raw.get("downloaded_ok")
    downloaded_ok: bool | None = raw_downloaded_ok if isinstance(raw_downloaded_ok, bool) else None
    doc_id = _text(raw.get("document_id"))

    excluded_paths: set[str] = set()
    has_omitted = False
    truncated_files = False

    # Collect set_aside paths first so they are always excluded from eligible files.
    set_aside = raw.get("set_aside")
    if isinstance(set_aside, list) and set_aside:
        has_omitted = True
        for entry in set_aside[:max_files]:
            if isinstance(entry, str) and entry.strip():
                excluded_paths.add(normalize_raw_path(entry))
            elif isinstance(entry, dict):
                f_path = _text(entry.get("file") or entry.get("path"))
                if f_path:
                    excluded_paths.add(normalize_raw_path(f_path))

    # Inspect invoices list for kept=False exclusions and expected part counts.
    invoices = raw.get("invoices")
    expected_total = parse_non_negative_int(raw.get("receipt_count"))
    if isinstance(invoices, list):
        if len(invoices) > max_files:
            truncated_files = True
        for entry in invoices[:max_files]:
            if not isinstance(entry, dict):
                continue
            part_total = _parse_part_total(entry.get("part"))
            if part_total is not None:
                expected_total = max(expected_total or 0, part_total)
            if entry.get("kept", True) is False:
                has_omitted = True
                f_path = _text(entry.get("file") or entry.get("pdf_path"))
                if f_path:
                    excluded_paths.add(normalize_raw_path(f_path))

    retained: list[ProgressFile] = []
    seen_paths: set[str] = set()

    def _add_retained(
        component: str,
        raw_path: str,
        size: int | None = None,
        pages: int | None = None,
    ) -> None:
        nonlocal truncated_files
        cleaned = raw_path.strip()
        if not cleaned:
            return
        norm = normalize_raw_path(cleaned)
        if norm in excluded_paths or is_manual_review_path(cleaned):
            excluded_paths.add(norm)
            return
        if norm in seen_paths:
            return
        if len(retained) >= max_files:
            truncated_files = True
            return
        seen_paths.add(norm)
        retained.append(
            ProgressFile(
                component=component,
                raw_path=cleaned,
                size=size,
                pages=pages,
            )
        )

    # 1. Primary pdf_path
    primary_path = _text(raw.get("pdf_path"))
    if primary_path:
        _add_retained(
            "primary",
            primary_path,
            size=parse_non_negative_int(raw.get("pdf_size")),
            pages=parse_non_negative_int(raw.get("pdf_pages")),
        )

    # 2. Retained invoices (kept != False)
    if isinstance(invoices, list):
        for entry in invoices[:max_files]:
            if not isinstance(entry, dict):
                continue
            if entry.get("kept", True) is False:
                continue
            f_path = _text(entry.get("file") or entry.get("pdf_path"))
            if not f_path:
                continue
            comp = stable_path_component("invoice", normalize_raw_path(f_path))
            _add_retained(
                comp,
                f_path,
                size=parse_non_negative_int(entry.get("size")),
                pages=parse_non_negative_int(entry.get("pages")),
            )

    # 3. Structured additional files lists (never parsed from Notes)
    for field_name in ("additional_files", "additional_paths", "files"):
        extra_list = raw.get(field_name)
        if not isinstance(extra_list, list):
            continue
        if len(extra_list) > max_files:
            truncated_files = True
        for entry in extra_list[:max_files]:
            if isinstance(entry, str):
                f_path = entry.strip()
                if not f_path:
                    continue
                _add_retained(stable_path_component("additional", normalize_raw_path(f_path)), f_path)
            elif isinstance(entry, dict):
                if entry.get("kept", True) is False:
                    has_omitted = True
                    f_path = _text(entry.get("file") or entry.get("path"))
                    if f_path:
                        excluded_paths.add(normalize_raw_path(f_path))
                    continue
                f_path = _text(entry.get("file") or entry.get("path"))
                if not f_path:
                    continue
                _add_retained(
                    stable_path_component("additional", normalize_raw_path(f_path)),
                    f_path,
                    size=parse_non_negative_int(entry.get("size")),
                    pages=parse_non_negative_int(entry.get("pages")),
                )

    # 4. Companion csv_path (e.g. monthly statement CSV beside PDF)
    csv_path = _text(raw.get("csv_path"))
    if csv_path:
        _add_retained("csv", csv_path)

    rec = ProgressRecord(
        key=key,
        key_digest=document_key_digest(key),
        document_id_digest=named_document_id_digest(doc_id) if doc_id else "",
        state=state,
        downloaded_ok=downloaded_ok,
        imported=imported,
        account=_text(raw.get("account")),
        account_id=_text(raw.get("account_id")),
        purchase_type=_text(raw.get("purchase_type")),
        order_number=_text(raw.get("order_number")),
        purchase_date=_text(raw.get("purchase_date")),
        category=_text(raw.get("category")),
        date=_text(raw.get("date")),
        title=_text(raw.get("title")),
        period=_text(raw.get("period")),
        retained_files=tuple(retained),
        excluded_paths=frozenset(excluded_paths),
        has_omitted_companions=has_omitted,
        expected_companion_count=expected_total,
        notes=_text(raw.get("notes")),
    )
    return rec, truncated_files


def parse_progress_json(
    data: bytes,
    *,
    max_records: int = MAX_PROGRESS_RECORDS,
    max_files_per_record: int = MAX_PROGRESS_FILES_PER_RECORD,
) -> ProgressSnapshot:
    """Parse progress.json into O(1) lookup tables without leaking raw errors."""
    try:
        text = data.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
        payload = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        return ProgressSnapshot(
            records=(),
            by_key={},
            by_digest={},
            by_path={},
            excluded_paths=frozenset(),
            warnings=("progress_invalid",),
        )

    if not isinstance(payload, dict):
        return ProgressSnapshot(
            records=(),
            by_key={},
            by_digest={},
            by_path={},
            excluded_paths=frozenset(),
            warnings=("progress_invalid",),
        )

    warnings: list[str] = []

    def _warn(code: str) -> None:
        if code not in warnings:
            warnings.append(code)

    items = list(payload.items())
    if len(items) > max_records:
        items = items[:max_records]
        _warn("progress_record_limit")

    records: list[ProgressRecord] = []
    by_key: dict[str, ProgressRecord] = {}
    by_digest: dict[str, ProgressRecord | None] = {}
    by_path: dict[str, ProgressRecord | None] = {}
    digest_collisions_mut: dict[str, set[str]] = {}
    path_collisions_mut: dict[str, set[str]] = {}
    all_excluded: set[str] = set()

    def _index_unique(
        table: dict[str, ProgressRecord | None],
        collisions: dict[str, set[str]],
        lookup: str,
        rec: ProgressRecord,
    ) -> None:
        if not lookup:
            return
        if lookup in table:
            prev = table[lookup]
            if prev is rec:
                return
            bucket = collisions.setdefault(lookup, set())
            if prev is not None:
                bucket.add(prev.key)
            bucket.add(rec.key)
            table[lookup] = None
        else:
            table[lookup] = rec

    for raw_key, raw_val in items:
        if not isinstance(raw_key, str) or not isinstance(raw_val, dict):
            _warn("progress_entry_invalid")
            continue
        rec, truncated = _extract_record(raw_key, raw_val, max_files=max_files_per_record)
        if truncated:
            _warn("progress_file_limit")
        records.append(rec)
        all_excluded.update(rec.excluded_paths)
        if rec.imported:
            continue
        by_key[rec.key] = rec
        _index_unique(by_digest, digest_collisions_mut, rec.key_digest, rec)
        if rec.document_id_digest:
            _index_unique(by_digest, digest_collisions_mut, rec.document_id_digest, rec)
        for pf in rec.retained_files:
            _index_unique(by_path, path_collisions_mut, normalize_raw_path(pf.raw_path), rec)

    return ProgressSnapshot(
        records=tuple(records),
        by_key=by_key,
        by_digest=by_digest,
        by_path=by_path,
        excluded_paths=frozenset(all_excluded),
        warnings=tuple(warnings),
        digest_collisions={k: frozenset(v) for k, v in digest_collisions_mut.items()},
        path_collisions={k: frozenset(v) for k, v in path_collisions_mut.items()},
    )
