"""Read-only PaperPull archive adapter: scan(source) -> Inventory."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from statement_fetch.archives.files import read_file
from statement_fetch.archives.models import ArchiveSource, DocumentCandidate, Inventory

from .catalog import get_provider, slug_for_filename
from .indexes import (
    DOCUMENT_KEY_COLUMN,
    MAX_INDEX_BYTES,
    MAX_SIDECAR_BYTES,
    IndexFormatError,
    ParsedIndex,
    SchemaKind,
    WaitingSidecar,
    parse_index_csv,
    parse_waiting_sidecar,
    waiting_sidecar_path,
)
from .progress import (
    MAX_PROGRESS_BYTES,
    ProgressRecord,
    ProgressSnapshot,
    document_key_digest,
    is_manual_review_path,
    is_pdf_path,
    normalize_raw_path,
    parse_non_negative_int,
    parse_progress_json,
    stable_path_component,
)

_ELIGIBLE_STATUSES = frozenset({"Completed", "PDF Verified"})
_ELIGIBLE_RECEIPT_STATUSES = frozenset({"downloaded", "verified"})
_MANUAL_REVIEW_STATUSES = frozenset({"Needs Manual Review", "Review Needed"})
_IN_PROGRESS_STATUSES = frozenset({
    "Discovered",
    "Details Extracted",
    "Receipt Located",
    "PDF Saved",
})
_STABLE_READ_CODES = frozenset({
    "outside_approved_roots",
    "link_in_path",
    "not_regular_file",
    "size_limit",
    "source_changed",
})


@dataclass(frozen=True)
class _OptionalRead:
    present: bool
    data: bytes | None
    digest: str
    error_code: str = ""


@dataclass
class _DraftCandidate:
    record: str
    component: str
    raw_path: str
    norm_path: str
    account: str
    size: int | None
    pages: int | None
    disposition: str
    reason: str
    from_csv: bool = True
    progress_key: str = ""
    reported_account_id: str = ""


def _safe_error_code(exc: Exception, fallback: str) -> str:
    if isinstance(exc, ValueError) and exc.args and isinstance(exc.args[0], str):
        code = exc.args[0]
        if code in _STABLE_READ_CODES:
            return code
    return fallback


def _read_required(path: Path, roots: tuple[Path, ...], limit: int) -> tuple[bytes, str]:
    try:
        data = read_file(path, roots, limit)
    except FileNotFoundError as exc:
        raise ValueError("index_not_found") from exc
    except (ValueError, OSError) as exc:
        code = _safe_error_code(exc, "index_unreadable")
        if code == "size_limit":
            raise ValueError("index_too_large") from exc
        if code == "source_changed":
            raise ValueError("inconsistent_source_scan") from exc
        raise ValueError(code) from exc
    return data, hashlib.sha256(data).hexdigest()


def _read_optional(
    path: Path,
    roots: tuple[Path, ...],
    limit: int,
    *,
    too_large_code: str,
    unreadable_code: str,
) -> _OptionalRead:
    try:
        data = read_file(path, roots, limit)
    except FileNotFoundError:
        return _OptionalRead(present=False, data=None, digest="")
    except (ValueError, OSError) as exc:
        code = _safe_error_code(exc, unreadable_code)
        if code == "source_changed":
            raise ValueError("inconsistent_source_scan") from exc
        if code == "size_limit":
            return _OptionalRead(present=True, data=None, digest="", error_code=too_large_code)
        return _OptionalRead(present=True, data=None, digest="", error_code=unreadable_code)
    return _OptionalRead(
        present=True,
        data=data,
        digest=hashlib.sha256(data).hexdigest(),
    )


def _read_consistent_inputs(
    source: ArchiveSource,
    *,
    index_limit: int,
    sidecar_limit: int,
    progress_limit: int,
) -> tuple[bytes, _OptionalRead, _OptionalRead]:
    """Read index, waiting sidecar, and progress.json with two-pass stability check."""
    wait_path = waiting_sidecar_path(source.index)
    prog_path = source.index.parent / "progress.json"

    idx1_bytes, idx1_digest = _read_required(source.index, source.roots, index_limit)
    wait1 = _read_optional(
        wait_path,
        source.roots,
        sidecar_limit,
        too_large_code="waiting_sidecar_too_large",
        unreadable_code="waiting_sidecar_unreadable",
    )
    prog1 = _read_optional(
        prog_path,
        source.roots,
        progress_limit,
        too_large_code="progress_too_large",
        unreadable_code="progress_unreadable",
    )

    _, idx2_digest = _read_required(source.index, source.roots, index_limit)
    wait2 = _read_optional(
        wait_path,
        source.roots,
        sidecar_limit,
        too_large_code="waiting_sidecar_too_large",
        unreadable_code="waiting_sidecar_unreadable",
    )
    prog2 = _read_optional(
        prog_path,
        source.roots,
        progress_limit,
        too_large_code="progress_too_large",
        unreadable_code="progress_unreadable",
    )

    if (
        idx1_digest != idx2_digest
        or wait1.present != wait2.present
        or wait1.digest != wait2.digest
        or wait1.error_code != wait2.error_code
        or prog1.present != prog2.present
        or prog1.digest != prog2.digest
        or prog1.error_code != prog2.error_code
    ):
        raise ValueError("inconsistent_source_scan")

    return idx1_bytes, wait1, prog1


def _progress_is_eligible(prog: ProgressRecord) -> tuple[bool, bool]:
    """Return (is_eligible, is_contradictory) for a progress.json record."""
    state_eligible = prog.state in _ELIGIBLE_STATUSES
    state_present = bool(prog.state)
    if prog.downloaded_ok is False and state_eligible:
        return False, True
    if prog.downloaded_ok is True and state_present and not state_eligible:
        return False, True
    if (state_eligible and prog.downloaded_ok is not False) or (
        prog.downloaded_ok is True and not state_present
    ):
        return True, False
    return False, False


def _no_path_reference_reason(notes: str) -> str:
    notes_cf = notes.casefold()
    if "combined" in notes_cf:
        return "combined_statement_no_path"
    if "saved under another account" in notes_cf:
        return "saved_under_another_account_no_path"
    return ""


def _match_progress(
    row: dict[str, str],
    schema: SchemaKind,
    progress: ProgressSnapshot,
) -> tuple[ProgressRecord | None, bool, frozenset[str]]:
    """Match a CSV or waiting row to progress.json in O(1), returning (record, is_ambiguous, implicated_keys)."""
    key_hit: ProgressRecord | None = None
    key_collided = False
    has_explicit_key = False

    doc_key = row.get(DOCUMENT_KEY_COLUMN, "").strip()
    if doc_key:
        has_explicit_key = True
        if doc_key in progress.by_key:
            key_hit = progress.by_key[doc_key]
        elif doc_key in progress.by_digest:
            hit_d = progress.by_digest[doc_key]
            if hit_d is None:
                key_collided = True
            else:
                key_hit = hit_d
        else:
            hd = document_key_digest(doc_key)
            if hd in progress.by_digest:
                hit_hd = progress.by_digest[hd]
                if hit_hd is None:
                    key_collided = True
                else:
                    key_hit = hit_hd

    if key_hit is None and not key_collided and schema == "receipt":
        order_id = row.get("Order or Receipt Number", "").strip()
        ptype = row.get("Purchase Type", "").strip()
        if order_id and ptype:
            has_explicit_key = True
            rkey = f"{ptype}:{order_id}"
            if rkey in progress.by_key:
                key_hit = progress.by_key[rkey]
            else:
                hd = document_key_digest(rkey)
                if hd in progress.by_digest:
                    hit_d = progress.by_digest[hd]
                    if hit_d is None:
                        key_collided = True
                    else:
                        key_hit = hit_d

    path_hit: ProgressRecord | None = None
    path_collided = False
    raw_path = row.get("PDF Full Path", "").strip()
    npath = normalize_raw_path(raw_path) if raw_path else ""
    if npath and npath in progress.by_path:
        hit_p = progress.by_path[npath]
        if hit_p is None:
            path_collided = True
        else:
            path_hit = hit_p

    if key_collided or path_collided:
        implicated = frozenset(r.key for r in (key_hit, path_hit) if r is not None)
        return None, True, implicated

    if key_hit is not None and path_hit is not None and path_hit is not key_hit:
        return None, True, frozenset({key_hit.key, path_hit.key})

    if key_hit is None and path_hit is not None:
        if has_explicit_key:
            return None, True, frozenset({path_hit.key})
        return path_hit, False, frozenset()

    return key_hit, False, frozenset()


def _row_record_id(
    row: dict[str, str],
    schema: SchemaKind,
    has_document_key: bool,
    matched_progress: ProgressRecord | None,
) -> str:
    """Return a strong logical record ID, or '' when only weak fields exist."""
    if has_document_key:
        doc_key = row.get(DOCUMENT_KEY_COLUMN, "").strip()
        if doc_key:
            return f"key:{doc_key}"

    if matched_progress is not None and matched_progress.key_digest:
        return f"key:{matched_progress.key_digest}"

    if schema == "receipt":
        order_id = row.get("Order or Receipt Number", "").strip()
        ptype = row.get("Purchase Type", "").strip()
        pdate = row.get("Purchase Date", "").strip()
        if order_id and (ptype or pdate):
            return f"receipt:{ptype}|{order_id}|{pdate}"
        return ""

    return ""


def _progress_record_id(prog: ProgressRecord, schema: SchemaKind) -> str:
    if prog.key_digest:
        return f"key:{prog.key_digest}"
    if schema == "receipt":
        if prog.order_number and (prog.purchase_type or prog.purchase_date):
            return f"receipt:{prog.purchase_type}|{prog.order_number}|{prog.purchase_date}"
        return ""
    return ""


def _classify_csv_row(
    row: dict[str, str],
    schema: SchemaKind,
    raw_path: str,
    norm_path: str,
    matched_progress: ProgressRecord | None,
    matched_ambiguous: bool,
    excluded_paths: frozenset[str],
    warn: list[str],
) -> tuple[str, str]:
    status = row.get("Processing Status", "").strip()
    notes = row.get("Notes", "").strip()

    def _add_warn(code: str) -> None:
        if code not in warn:
            warn.append(code)

    if status in _MANUAL_REVIEW_STATUSES:
        return "review", "manual_review"
    if raw_path and (is_manual_review_path(raw_path) or norm_path in excluded_paths):
        return "review", "manual_review_path"
    if status == "Failed":
        return "unavailable", "failed"
    if status in ("Canceled", "Cancelled"):
        return "unavailable", "cancelled"
    if status == "No Receipt Available":
        return "unavailable", "no_receipt_available"
    if status == "No Longer Listed":
        return "unavailable", "no_longer_listed"
    if status in _IN_PROGRESS_STATUSES:
        return "pending", "in_progress"
    if status in _ELIGIBLE_STATUSES:
        if schema == "receipt":
            receipt_status = row.get("Receipt Status", "").strip()
            if receipt_status.casefold() not in _ELIGIBLE_RECEIPT_STATUSES:
                _add_warn("conflicting_receipt_status")
                return "review", "conflicting_receipt_status"
        if not raw_path:
            ref_reason = _no_path_reference_reason(notes)
            if ref_reason:
                return "reference", ref_reason
            _add_warn("completed_without_path")
            return "unavailable", "completed_without_path"
        if not is_pdf_path(raw_path):
            return "unsupported", "unsupported_non_pdf"
        if matched_ambiguous:
            _add_warn("ambiguous_progress_match")
            return "review", "ambiguous_progress"
        if matched_progress is not None:
            prog_ok, prog_contradictory = _progress_is_eligible(matched_progress)
            if prog_contradictory or not prog_ok:
                _add_warn("conflicting_progress_status")
                return "review", "conflicting_status"
        if schema == "account_document":
            account = row.get("Account", "").strip()
            if not account:
                _add_warn("missing_account_value")
                return "review", "missing_account"
            if (
                matched_progress is not None
                and matched_progress.account
                and account.casefold() != matched_progress.account.casefold()
            ):
                _add_warn("conflicting_progress_account")
                return "review", "conflicting_account"
        return "eligible", ""

    _add_warn("unknown_processing_status")
    return "review", "unknown_status"


def scan(
    source: ArchiveSource,
    *,
    index_limit: int = MAX_INDEX_BYTES,
    sidecar_limit: int = MAX_SIDECAR_BYTES,
    progress_limit: int = MAX_PROGRESS_BYTES,
) -> Inventory:
    """Scan a PaperPull archive read-only and return normalized DocumentCandidates."""
    index_bytes, wait_read, prog_read = _read_consistent_inputs(
        source,
        index_limit=index_limit,
        sidecar_limit=sidecar_limit,
        progress_limit=progress_limit,
    )

    provider_meta = get_provider(source.provider)
    if provider_meta is None:
        slug = slug_for_filename(source.index.name)
        if slug is not None:
            provider_meta = get_provider(slug)
    expected_schema = provider_meta.schema if provider_meta is not None else None

    try:
        parsed: ParsedIndex = parse_index_csv(index_bytes, expected_schema=expected_schema)
    except IndexFormatError as exc:
        raise ValueError(exc.code) from exc

    warnings: list[str] = []

    def _add_warn(code: str) -> None:
        if code and code not in warnings:
            warnings.append(code)

    waiting = WaitingSidecar(rows=())
    if wait_read.error_code:
        _add_warn(wait_read.error_code)
    elif wait_read.data is not None:
        waiting = parse_waiting_sidecar(wait_read.data)
        if waiting.warning:
            _add_warn(waiting.warning)

    progress = ProgressSnapshot(
        records=(),
        by_key={},
        by_digest={},
        by_path={},
        excluded_paths=frozenset(),
    )
    if prog_read.error_code:
        _add_warn(prog_read.error_code)
    elif prog_read.data is not None:
        progress = parse_progress_json(prog_read.data)
        for code in progress.warnings:
            _add_warn(code)

    drafts: list[_DraftCandidate] = []
    matched_progress_keys: set[str] = set()
    emitted_progress_companions: set[str] = set()
    ambiguous_progress_keys: set[str] = set()
    for keys in progress.path_collisions.values():
        ambiguous_progress_keys.update(keys)
    for keys in progress.digest_collisions.values():
        ambiguous_progress_keys.update(keys)
    if ambiguous_progress_keys:
        _add_warn("ambiguous_progress_match")

    conflicting_account_progress_keys: set[str] = set()
    conflicting_status_progress_keys: set[str] = set()

    all_csv_norm_paths: set[str] = {
        normalize_raw_path(row.get("PDF Full Path", ""))
        for row in parsed.rows
        if row.get("PDF Full Path", "").strip()
    }

    # Inspect waiting sidecar rows against progress.json in O(W) before Pass A/B so any
    # progress record implicated in ambiguous or conflicting waiting evidence is held for review.
    waiting_matches: list[tuple[dict[str, str], str, str, str, str]] = []
    for wrow in waiting.rows:
        w_path = wrow.get("PDF Full Path", "").strip()
        w_norm = normalize_raw_path(w_path)
        w_account = wrow.get("Account", "").strip() if parsed.schema == "account_document" else ""
        w_matched, w_ambiguous, w_implicated = _match_progress(wrow, parsed.schema, progress)
        if w_matched is not None and w_matched.key in ambiguous_progress_keys:
            w_ambiguous = True
            w_implicated = w_implicated | {w_matched.key}
            w_matched = None
        if w_ambiguous:
            ambiguous_progress_keys.update(w_implicated)
            _add_warn("ambiguous_progress_match")
        elif w_matched is not None:
            w_status = wrow.get("Processing Status", "").strip()
            prog_ok, _ = _progress_is_eligible(w_matched)
            if (
                parsed.schema == "account_document"
                and w_account
                and w_matched.account
                and w_account.casefold() != w_matched.account.casefold()
            ):
                conflicting_account_progress_keys.add(w_matched.key)
                _add_warn("conflicting_progress_account")
            elif prog_ok and (
                (w_status and w_status not in _ELIGIBLE_STATUSES)
                or (w_path and (is_manual_review_path(w_path) or w_norm in progress.excluded_paths))
                or (
                    parsed.schema == "receipt"
                    and w_status in _ELIGIBLE_STATUSES
                    and wrow.get("Receipt Status", "").strip().casefold()
                    not in _ELIGIBLE_RECEIPT_STATUSES
                )
            ):
                conflicting_status_progress_keys.add(w_matched.key)
                _add_warn("conflicting_progress_status")
        w_has_dk = parsed.has_document_key or bool(wrow.get(DOCUMENT_KEY_COLUMN, "").strip())
        w_record = _row_record_id(
            wrow,
            parsed.schema,
            w_has_dk,
            None if w_ambiguous else w_matched,
        )
        waiting_matches.append((wrow, w_path, w_norm, w_record, w_account))

    # Pass A: normalize CSV rows and reconcile matched progress records in O(N).
    for row in parsed.rows:
        raw_path = row.get("PDF Full Path", "").strip()
        norm_path = normalize_raw_path(raw_path)
        matched, matched_ambiguous, implicated = _match_progress(row, parsed.schema, progress)
        if matched is not None and matched.key in ambiguous_progress_keys:
            matched_ambiguous = True
            implicated = implicated | {matched.key}
            matched = None
        if matched_ambiguous:
            ambiguous_progress_keys.update(implicated)
            _add_warn("ambiguous_progress_match")
        if matched is not None and not matched_ambiguous:
            matched_progress_keys.add(matched.key)

        record_id = _row_record_id(
            row,
            parsed.schema,
            parsed.has_document_key,
            None if matched_ambiguous else matched,
        )
        account = row.get("Account", "").strip() if parsed.schema == "account_document" else ""
        size = parse_non_negative_int(row.get("PDF File Size"))
        pages = parse_non_negative_int(row.get("PDF Page Count"))

        disposition, reason = _classify_csv_row(
            row,
            parsed.schema,
            raw_path,
            norm_path,
            matched,
            matched_ambiguous,
            progress.excluded_paths,
            warnings,
        )

        draft_account = "" if reason == "conflicting_account" else account
        draft_progress_key = matched.key if (matched is not None and not matched_ambiguous) else ""
        claimed = ""
        if (
            source.provider == "ibkr"
            and matched is not None
            and row.get(DOCUMENT_KEY_COLUMN, "").strip() == matched.key_digest
            and _progress_is_eligible(matched) == (True, False)
            and matched.account == draft_account
            and disposition == "eligible"
        ):
            claimed = matched.account_id
        drafts.append(
            _DraftCandidate(
                reported_account_id=claimed,
                record=record_id,
                component="primary",
                raw_path=raw_path,
                norm_path=norm_path,
                account=draft_account,
                size=size,
                pages=pages,
                disposition=disposition,
                reason=reason,
                from_csv=True,
                progress_key=draft_progress_key,
            )
        )

        csv_receipt_count = (
            parse_non_negative_int(row.get("Receipt Count"))
            if parsed.schema == "receipt"
            else None
        )

        # Reconcile structured companions from matched progress record only when both are eligible.
        retained_pdf_paths: set[str] = {norm_path} if (disposition == "eligible" and norm_path) else set()
        if (
            disposition == "eligible"
            and matched is not None
            and not matched_ambiguous
            and matched.key not in emitted_progress_companions
        ):
            prog_ok, prog_contradictory = _progress_is_eligible(matched)
            if prog_ok and not prog_contradictory:
                emitted_progress_companions.add(matched.key)
                if matched.has_omitted_companions:
                    _add_warn("omitted_companion_files")

                seen_for_record: set[str] = {norm_path} if norm_path else set()
                for pf in matched.retained_files:
                    pf_norm = normalize_raw_path(pf.raw_path)
                    if is_pdf_path(pf.raw_path):
                        retained_pdf_paths.add(pf_norm)
                    if pf_norm in all_csv_norm_paths or pf_norm in seen_for_record:
                        continue
                    seen_for_record.add(pf_norm)
                    if is_pdf_path(pf.raw_path):
                        pf_disp, pf_reason = "eligible", ""
                    else:
                        pf_disp, pf_reason = "unsupported", "unsupported_non_pdf"
                    comp_name = (
                        stable_path_component("additional", pf_norm)
                        if pf.component == "primary"
                        else pf.component
                    )
                    drafts.append(
                        _DraftCandidate(
                            record=record_id,
                            component=comp_name,
                            raw_path=pf.raw_path,
                            norm_path=pf_norm,
                            account=account,
                            size=pf.size,
                            pages=pf.pages,
                            disposition=pf_disp,
                            reason=pf_reason,
                            from_csv=False,
                            progress_key=matched.key,
                        )
                    )

                expected = max(
                    csv_receipt_count or 0,
                    matched.expected_companion_count or 0,
                )
                if expected > len(retained_pdf_paths):
                    _add_warn("incomplete_companion_files")
        elif (
            matched is None
            and not matched_ambiguous
            and csv_receipt_count is not None
            and csv_receipt_count > len(retained_pdf_paths)
            and disposition == "eligible"
        ):
            _add_warn("incomplete_companion_files")

    # Pass B: reconcile unindexed native progress.json records into drafts before conflict checks.
    def _append_progress_drafts(
        prog: ProgressRecord,
        prog_record: str,
        prog_account: str,
        disposition: str,
        reason: str,
    ) -> None:
        if prog.retained_files:
            for pf in prog.retained_files:
                drafts.append(
                    _DraftCandidate(
                        record=prog_record,
                        component=pf.component,
                        raw_path=pf.raw_path,
                        norm_path=normalize_raw_path(pf.raw_path),
                        account=prog_account,
                        size=pf.size,
                        pages=pf.pages,
                        disposition=disposition,
                        reason=reason,
                        from_csv=False,
                        progress_key=prog.key,
                    )
                )
        else:
            drafts.append(
                _DraftCandidate(
                    record=prog_record,
                    component="primary",
                    raw_path="",
                    norm_path="",
                    account=prog_account,
                    size=None,
                    pages=None,
                    disposition=disposition,
                    reason=reason,
                    from_csv=False,
                    progress_key=prog.key,
                )
            )

    unindexed_count = 0
    for prog in progress.records:
        if prog.imported or prog.key in matched_progress_keys:
            continue
        prog_ok, prog_contradictory = _progress_is_eligible(prog)
        is_manual = prog.state in _MANUAL_REVIEW_STATUSES
        if not prog_ok and not prog_contradictory and not is_manual:
            continue

        unindexed_count += 1
        _add_warn("unindexed_progress_records")
        prog_record = _progress_record_id(prog, parsed.schema)
        prog_account = prog.account if parsed.schema == "account_document" else ""

        if prog.key in conflicting_account_progress_keys:
            _add_warn("conflicting_progress_account")
            _append_progress_drafts(prog, prog_record, "", "review", "conflicting_account")
            continue

        if prog.key in ambiguous_progress_keys:
            _add_warn("ambiguous_progress_match")
            _append_progress_drafts(prog, prog_record, prog_account, "review", "ambiguous_progress")
            continue

        if prog_contradictory or prog.key in conflicting_status_progress_keys:
            _add_warn("conflicting_progress_status")
            _append_progress_drafts(prog, prog_record, prog_account, "review", "conflicting_status")
            continue

        if is_manual:
            _append_progress_drafts(prog, prog_record, prog_account, "review", "manual_review")
            continue

        if prog.has_omitted_companions:
            _add_warn("omitted_companion_files")

        if not prog.retained_files:
            ref_reason = _no_path_reference_reason(prog.notes)
            if ref_reason:
                drafts.append(
                    _DraftCandidate(
                        record=prog_record,
                        component="primary",
                        raw_path="",
                        norm_path="",
                        account=prog_account,
                        size=None,
                        pages=None,
                        disposition="reference",
                        reason=ref_reason,
                        from_csv=False,
                        progress_key=prog.key,
                    )
                )
            else:
                _add_warn("completed_without_path")
                drafts.append(
                    _DraftCandidate(
                        record=prog_record,
                        component="primary",
                        raw_path="",
                        norm_path="",
                        account=prog_account,
                        size=None,
                        pages=None,
                        disposition="unavailable",
                        reason="completed_without_path",
                        from_csv=False,
                        progress_key=prog.key,
                    )
                )
            continue

        pdf_count = 0
        for pf in prog.retained_files:
            pf_norm = normalize_raw_path(pf.raw_path)
            if is_manual_review_path(pf.raw_path) or pf_norm in progress.excluded_paths:
                pf_disp, pf_reason = "review", "manual_review_path"
            elif not is_pdf_path(pf.raw_path):
                pf_disp, pf_reason = "unsupported", "unsupported_non_pdf"
            elif parsed.schema == "account_document" and not prog_account:
                _add_warn("missing_account_value")
                pf_disp, pf_reason = "review", "missing_account"
            else:
                pf_disp, pf_reason = "eligible", ""
                pdf_count += 1
            drafts.append(
                _DraftCandidate(
                    record=prog_record,
                    component=pf.component,
                    raw_path=pf.raw_path,
                    norm_path=pf_norm,
                    account=prog_account,
                    size=pf.size,
                    pages=pf.pages,
                    disposition=pf_disp,
                    reason=pf_reason,
                    from_csv=False,
                    progress_key=prog.key,
                )
            )
        if prog.expected_companion_count is not None and prog.expected_companion_count > pdf_count:
            _add_warn("incomplete_companion_files")

    # Pass C: detect cross-draft conflicts (CSV + companions + unindexed progress + waiting) in O(N).
    path_records: dict[str, set[str]] = {}
    path_dispositions: dict[str, set[str]] = {}
    path_accounts: dict[str, set[str]] = {}
    for d in drafts:
        if d.norm_path:
            if d.record:
                path_records.setdefault(d.norm_path, set()).add(d.record)
            path_dispositions.setdefault(d.norm_path, set()).add(d.disposition)
            if parsed.schema == "account_document":
                path_accounts.setdefault(d.norm_path, set()).add(d.account.casefold())

    conflicting_paths: set[str] = {
        npath for npath, recs in path_records.items() if len(recs) > 1
    }
    conflicting_account_paths: set[str] = {
        npath for npath, accts in path_accounts.items() if len(accts) > 1
    }
    conflicting_status_paths: set[str] = {
        npath for npath, disps in path_dispositions.items() if len(disps) > 1 and "eligible" in disps
    }

    for wrow, _, w_norm, w_record, w_account in waiting_matches:
        if not w_norm:
            continue
        if w_record and w_norm in path_records and w_record not in path_records[w_norm]:
            conflicting_paths.add(w_norm)
        if (
            parsed.schema == "account_document"
            and w_account
            and w_norm in path_accounts
            and w_account.casefold() not in path_accounts[w_norm]
        ):
            conflicting_account_paths.add(w_norm)
        w_status = wrow.get("Processing Status", "").strip()
        if (
            w_status
            and w_status not in _ELIGIBLE_STATUSES
            and w_norm in path_dispositions
            and "eligible" in path_dispositions[w_norm]
        ):
            conflicting_status_paths.add(w_norm)

    if conflicting_account_paths:
        _add_warn("conflicting_account")
    if conflicting_paths or conflicting_status_paths or conflicting_account_paths:
        _add_warn("conflicting_index_rows")

    all_conflicting_account_progress: set[str] = set(conflicting_account_progress_keys)
    all_conflicting_status_progress: set[str] = set(conflicting_status_progress_keys)
    for d in drafts:
        if not d.progress_key or not d.norm_path:
            continue
        if d.norm_path in conflicting_account_paths:
            all_conflicting_account_progress.add(d.progress_key)
        elif d.norm_path in conflicting_paths or d.norm_path in conflicting_status_paths:
            all_conflicting_status_progress.add(d.progress_key)

    candidates: list[DocumentCandidate] = []
    seen_exact_csv: set[tuple[str, str, str, str]] = set()

    for d in drafts:
        disp = d.disposition
        reason = d.reason
        cand_account = d.account
        if d.norm_path in conflicting_account_paths or (
            d.progress_key and d.progress_key in all_conflicting_account_progress
        ):
            disp = "review"
            reason = "conflicting_account"
            cand_account = ""
        elif d.norm_path in conflicting_paths:
            disp = "review"
            reason = "conflicting_path"
        elif d.norm_path in conflicting_status_paths:
            disp = "review"
            reason = "conflicting_status"
        elif d.progress_key and d.progress_key in ambiguous_progress_keys:
            if disp != "review":
                disp = "review"
                reason = "ambiguous_progress"
        elif d.progress_key and d.progress_key in all_conflicting_status_progress:
            if disp != "review":
                disp = "review"
                reason = "conflicting_status"

        if d.from_csv and d.norm_path:
            dedup_key = (d.record, d.norm_path, cand_account.casefold(), disp)
            if dedup_key in seen_exact_csv:
                continue
            seen_exact_csv.add(dedup_key)

        # Repeated downloads of one primary are byte versions. Another
        # observation must never change the identity of an earlier download.
        component = d.component
        candidates.append(
            DocumentCandidate(
                record=d.record,
                component=component,
                raw_path=d.raw_path,
                account=cand_account,
                reported_account_id=d.reported_account_id if disp == "eligible" else "",
                size=d.size,
                pages=d.pages,
                disposition=disp,
                reason=reason,
            )
        )

    # Pass D: report pending rows from waiting sidecar without blocking committed rows.
    if waiting_matches:
        _add_warn("waiting_rows_pending")
        for wrow, w_path, _, w_record, w_account in waiting_matches:
            candidates.append(
                DocumentCandidate(
                    record=w_record,
                    component="waiting",
                    raw_path=w_path,
                    account=w_account,
                    size=parse_non_negative_int(wrow.get("PDF File Size")),
                    pages=parse_non_negative_int(wrow.get("PDF Page Count")),
                    disposition="pending",
                    reason="waiting_sidecar_row",
                )
            )

    total_records = len(parsed.rows) + unindexed_count + len(waiting.rows)
    return Inventory(
        records=total_records,
        candidates=tuple(candidates),
        warnings=tuple(warnings),
    )
