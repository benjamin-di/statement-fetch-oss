"""Pure collection summaries and privacy-safe offline support reports."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

REPORT_VERSION = 1

_MAX_DIAGNOSTIC_STEPS = 10_000

_ALLOWED_SOURCES: frozenset[str] = frozenset({"cli_fetch", "manifest_v1", "unknown"})

_ALLOWED_STATUSES: frozenset[str] = frozenset(
    {
        "ok",
        "empty",
        "partial",
        "login_timeout",
        "login_required",
        "window_closed",
        "host_busy",
        "error",
        "dry_run",
        "cancelled",
        "usage_error",
    }
)

_ALLOWED_SINK_STATUSES: frozenset[str] = frozenset(
    {"none", "ok", "empty", "partial", "dry_run", "local_only", "error", "unknown"}
)

_ALLOWED_DIAGNOSTIC_STAGES: frozenset[str] = frozenset(
    {
        "opening",
        "login_check",
        "login_waiting",
        "downloading",
        "confirmation_waiting",
        "validating",
        "logoff",
        "uploading",
    }
)

_EXCEPTION_TYPE_MAP: dict[str, str] = {
    "downloadtimeouterror": "download_timeout",
    "downloadrefusederror": "download_refused",
    "downloadmismatcherror": "download_mismatch",
    "sessionclosederror": "session_closed",
    "windowclosederror": "window_closed",
    "logintimeouterror": "login_timeout",
    "loginrequirederror": "login_required",
    "hostbusyerror": "host_busy",
    "confirmationinputblockederror": "confirmation_blocked",
    "timeouterror": "timeout",
    "valueerror": "value_error",
    "oserror": "os_error",
    "runtimeerror": "runtime_error",
}

_ERROR_CODE_MAP: dict[str, str] = {
    "download_timeout": "download_timeout",
    "download_refused": "download_refused",
    "download_mismatch": "download_mismatch",
    "session_closed": "session_closed",
    "window_closed": "window_closed",
    "login_timeout": "login_timeout",
    "login_required": "login_required",
    "host_busy": "host_busy",
    "confirmation_blocked": "confirmation_blocked",
    "timeout": "timeout",
}

_ALLOWED_REASONS: frozenset[str] = frozenset(
    {
        "account_scoped",
        "already_held",
        "beyond_portal_history",
        "budget_truncated",
        "confirmation_required",
        "document_validation_failed",
        "download_timeout",
        "empty",
        "filtered_out",
        "identity_mismatch",
        "listing_timeout",
        "local_receipt_conflict",
        "max_pages",
        "not_issued",
        "other",
        "page_not_ready",
        "pdf_restricted",
        "period_mismatch",
        "provider_error",
        "session_interrupted",
        "sink_error",
        "unresolved_row",
    }
)

_ALLOWED_WARNINGS: frozenset[str] = frozenset(
    {"diagnostics_truncated", "facts_missing", "other", "pdf_restricted"}
)

_NEXT_STEP_TEXT: dict[str, str] = {
    "login_required": "Sign in to the portal and rerun without --fail-if-logged-out.",
    "login_timeout": "Rerun and complete portal sign-in within the login timeout.",
    "window_closed": "Keep the browser window open until sign-in and collection finish, then rerun.",
    "host_busy": "Close the other session using this browser profile or device, then rerun.",
    "receipt_conflict": "Keep the existing files and rerun into a fresh output directory to resolve the receipt conflict.",
    "rejected_document": "Inspect the portal download for rejected or mismatched documents and rerun.",
    "unresolved_row": "Inspect the portal document list for rows with missing dates or account attribution, then rerun.",
    "confirmation_handback": "Rerun attended with --confirmation-handback to complete portal confirmations.",
    "incomplete_coverage": "Rerun the affected period to complete partial coverage.",
    "restricted_pdf": "Password-protected PDFs were staged with limited validation; verify them before relying on their contents.",
    "sink_error": "Check the sink configuration and rerun upload using the staged manifest.",
    "usage_error": "Check the command options and arguments, then rerun.",
    "cancelled": "Rerun when ready to complete the interrupted collection.",
    "review_errors": "Review the run errors and retry the collection.",
}

_SPECIFIC_INCOMPLETE_REASONS: frozenset[str] = frozenset(
    {"local_receipt_conflict", "unresolved_row", "confirmation_required"}
)

_ERROR_EXPLAINING_STEPS: frozenset[str] = frozenset(
    {
        "login_required",
        "login_timeout",
        "window_closed",
        "host_busy",
        "receipt_conflict",
        "rejected_document",
        "unresolved_row",
        "confirmation_handback",
        "incomplete_coverage",
        "usage_error",
        "cancelled",
    }
)


@dataclass(frozen=True)
class _Analysis:
    source: str
    status: str
    staged: int
    valid_staged: int
    invalid_staged: int
    skipped: int
    errors: int
    coverage_entries: int
    incomplete_coverage: int
    restricted_pdfs: int
    already_held: int
    warnings_count: int
    diagnostic_steps: int
    diagnostic_milestones: int
    diagnostic_ui_probes: int
    sink_status: str
    sink_delivered: int
    sink_skipped: int
    sink_failed: int
    diagnostic_stage: str
    diagnostic_error: str
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    step_codes: tuple[str, ...]


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_proven_already_held(reason: str) -> bool:
    low = reason.lower()
    return (
        low == "already_held"
        or low.startswith("already_held:")
        or low == "existing"
        or low.startswith("existing:")
    )


def _classify_reason(raw: Any) -> str:
    text = _clean_str(raw).lower()
    if not text:
        return ""
    head = text.split(":", 1)[0]
    if head in ("already_held", "existing"):
        return "already_held"
    if head == "local_receipt_conflict":
        return "local_receipt_conflict"
    if head in ("unresolved_row", "unreadable-listing-row"):
        return "unresolved_row"
    if head in ("pdf_identity_mismatch", "downloaded_account_mismatch"):
        return "identity_mismatch"
    if head == "document_validation_failed":
        return "document_validation_failed"
    if head == "period_mismatch":
        return "period_mismatch"
    if head in (
        "empty",
        "no-documents",
        "no-movements",
        "no-accounts",
        "no-matching-documents",
        "no-matching-statements",
        "no-matching-advices",
        "no-cash-accounts",
        "no-matching-accounts",
        "year-unavailable",
        "period-unavailable",
        "clamped_outside_requested_period",
    ):
        return "empty"
    if head == "filtered_out":
        return "filtered_out"
    if head in ("not_issued", "not-issued", "not_listed"):
        return "not_issued"
    if head in ("beyond-portal-history", "beyond_portal_history"):
        return "beyond_portal_history"
    if head in ("download_timeout", "download-timeout"):
        return "download_timeout"
    if head in (
        "listing-timeout",
        "listing_timeout",
        "list-not-loaded",
        "account-list-not-loaded",
        "listing-not-read",
        "year-list-not-loaded",
        "period-list-not-loaded",
    ):
        return "listing_timeout"
    if head in ("page-not-ready", "page_not_ready"):
        return "page_not_ready"
    if head in ("history-needs-handback", "sms-confirmation-required", "confirmation_required"):
        return "confirmation_required"
    if head in ("budget_exceeded", "session_budget", "budget_truncated"):
        return "budget_truncated"
    if head == "max_pages":
        return "max_pages"
    if head == "session_interrupted":
        return "session_interrupted"
    if head == "provider_error":
        return "provider_error"
    if head == "account_scoped":
        return "account_scoped"
    return "other"


def _classify_error_text(text: str, reasons: set[str]) -> None:
    low = text.lower()
    if (
        "document_validation_failed" in low
        or "invalid pdf" in low
        or "validation failed" in low
    ):
        reasons.add("document_validation_failed")
    if "period_mismatch:" in low:
        reasons.add("period_mismatch")
    if "local_receipt_conflict" in low:
        reasons.add("local_receipt_conflict")
    if "unresolved_row" in low:
        reasons.add("unresolved_row")
    if "download_timeout" in low:
        reasons.add("download_timeout")


def _classify_diagnostic_stage(diag: Mapping[str, Any]) -> str:
    raw = _clean_str(diag.get("last_stage")).lower()
    if not raw:
        return "none"
    return raw if raw in _ALLOWED_DIAGNOSTIC_STAGES else "unknown"


def _classify_diagnostic_error(diag: Mapping[str, Any]) -> str:
    exc_raw = _clean_str(diag.get("exc_type")).lower()
    if exc_raw:
        return _EXCEPTION_TYPE_MAP.get(exc_raw, "other")
    code_raw = _clean_str(diag.get("error_code")).lower()
    if code_raw:
        head = code_raw.split(":", 1)[0]
        return _ERROR_CODE_MAP.get(head, "other")
    return "none"


def _detect_source(payload: Mapping[str, Any]) -> str:
    if payload.get("command") == "fetch" or isinstance(payload.get("files"), list):
        return "cli_fetch"
    if type(payload.get("schema_version")) is int and payload.get("schema_version") == 1:
        if isinstance(payload.get("artifacts"), list):
            return "manifest_v1"
    return "unknown"


def _extract_staged_entries(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw_files = payload.get("files")
    if isinstance(raw_files, list):
        return [item for item in raw_files if isinstance(item, Mapping)]
    raw_artifacts = payload.get("artifacts")
    if isinstance(raw_artifacts, list):
        return [item for item in raw_artifacts if isinstance(item, Mapping)]
    return []


def _analyze(payload: Any) -> _Analysis:
    if not isinstance(payload, Mapping):
        return _Analysis(
            source="unknown",
            status="unknown",
            staged=0,
            valid_staged=0,
            invalid_staged=0,
            skipped=0,
            errors=0,
            coverage_entries=0,
            incomplete_coverage=0,
            restricted_pdfs=0,
            already_held=0,
            warnings_count=0,
            diagnostic_steps=0,
            diagnostic_milestones=0,
            diagnostic_ui_probes=0,
            sink_status="none",
            sink_delivered=0,
            sink_skipped=0,
            sink_failed=0,
            diagnostic_stage="none",
            diagnostic_error="none",
            reasons=(),
            warnings=(),
            step_codes=(),
        )

    source = _detect_source(payload)
    raw_status = _clean_str(payload.get("status")).lower()
    status = raw_status if raw_status in _ALLOWED_STATUSES else "unknown"

    reasons: set[str] = set()
    warnings: set[str] = set()

    staged_entries = _extract_staged_entries(payload)
    staged = len(staged_entries)
    invalid_staged = sum(1 for item in staged_entries if item.get("valid") is False)
    valid_staged = staged - invalid_staged
    if invalid_staged > 0:
        reasons.add("document_validation_failed")

    restricted_from_items = 0
    for item in staged_entries:
        meta = item.get("meta")
        meta_restricted = isinstance(meta, Mapping) and _clean_str(meta.get("restricted")).lower() == "true"
        if item.get("restricted") is True or meta_restricted:
            restricted_from_items += 1

    skipped = 0
    already_held = sum(1 for item in staged_entries if item.get("reused") is True)
    raw_skipped = payload.get("skipped")
    if isinstance(raw_skipped, list):
        for entry in raw_skipped:
            if not isinstance(entry, Mapping):
                continue
            skipped += 1
            reason_str = _clean_str(entry.get("reason"))
            if reason_str:
                if _is_proven_already_held(reason_str):
                    already_held += 1
                classified = _classify_reason(reason_str)
                if classified:
                    reasons.add(classified)

    fetch_errors = 0
    raw_errors = payload.get("errors")
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if isinstance(err, str):
                cleaned = err.strip()
                if cleaned:
                    fetch_errors += 1
                    _classify_error_text(cleaned, reasons)
            elif err is not None:
                fetch_errors += 1
    if fetch_errors == 0:
        top_error = _clean_str(payload.get("error"))
        if top_error:
            fetch_errors = 1
            _classify_error_text(top_error, reasons)

    coverage_entries = 0
    incomplete_coverage = 0
    has_other_incomplete_coverage = False
    raw_coverage = payload.get("coverage")
    if isinstance(raw_coverage, Mapping):
        for entry in raw_coverage.values():
            if not isinstance(entry, Mapping):
                continue
            coverage_entries += 1
            by_account = entry.get("by_account")
            acct_rows = (
                [row for row in by_account if isinstance(row, Mapping)]
                if isinstance(by_account, list)
                else []
            )
            if acct_rows:
                outer_tr = _classify_reason(entry.get("truncated_reason"))
                if outer_tr == "account_scoped":
                    reasons.add("account_scoped")
                row_incomplete = [
                    row
                    for row in acct_rows
                    if row.get("exhausted") is False or bool(_clean_str(row.get("truncated_reason")))
                ]
                if row_incomplete:
                    incomplete_coverage += 1
                    for row in row_incomplete:
                        r_code = _classify_reason(row.get("truncated_reason"))
                        if r_code:
                            reasons.add(r_code)
                        if r_code not in _SPECIFIC_INCOMPLETE_REASONS:
                            has_other_incomplete_coverage = True
            else:
                tr_raw = _clean_str(entry.get("truncated_reason"))
                if entry.get("exhausted") is False or bool(tr_raw):
                    incomplete_coverage += 1
                    r_code = _classify_reason(tr_raw)
                    if r_code:
                        reasons.add(r_code)
                    if r_code not in _SPECIFIC_INCOMPLETE_REASONS:
                        has_other_incomplete_coverage = True

    warnings_count = 0
    restricted_from_warnings = 0
    diagnostic_steps = 0
    diagnostic_milestones = 0
    diagnostic_ui_probes = 0
    diagnostic_stage = "none"
    diagnostic_error = "none"
    raw_diag = payload.get("diagnostics")
    if isinstance(raw_diag, Mapping):
        diagnostic_stage = _classify_diagnostic_stage(raw_diag)
        diagnostic_error = _classify_diagnostic_error(raw_diag)
        raw_warnings = raw_diag.get("warnings")
        if isinstance(raw_warnings, list):
            for w in raw_warnings:
                cleaned_w = _clean_str(w).lower()
                if not cleaned_w:
                    continue
                warnings_count += 1
                if cleaned_w == "pdf_restricted" or cleaned_w.startswith("pdf_restricted:"):
                    restricted_from_warnings += 1
                    warnings.add("pdf_restricted")
                elif cleaned_w == "facts_missing" or cleaned_w.startswith("facts_missing:"):
                    warnings.add("facts_missing")
                else:
                    warnings.add("other")
        if raw_diag.get("truncated") is True:
            warnings.add("diagnostics_truncated")

        raw_steps = raw_diag.get("steps")
        steps_len = (
            sum(1 for item in raw_steps if isinstance(item, Mapping))
            if isinstance(raw_steps, list)
            else 0
        )
        raw_steps_count = raw_diag.get("steps_count")
        if type(raw_steps_count) is int and raw_steps_count >= 0:
            diagnostic_steps = max(steps_len, min(raw_steps_count, _MAX_DIAGNOSTIC_STEPS))
        else:
            diagnostic_steps = steps_len

        raw_milestones = raw_diag.get("milestones")
        if isinstance(raw_milestones, list):
            diagnostic_milestones = sum(1 for item in raw_milestones if isinstance(item, Mapping))

        raw_probes = raw_diag.get("ui_probes")
        if isinstance(raw_probes, list):
            diagnostic_ui_probes = sum(1 for item in raw_probes if isinstance(item, Mapping))

    restricted_pdfs = max(restricted_from_items, restricted_from_warnings)
    if restricted_pdfs > 0:
        reasons.add("pdf_restricted")
        warnings.add("pdf_restricted")

    raw_observed = payload.get("observed")
    if isinstance(raw_observed, Mapping):
        raw_confirmations = raw_observed.get("confirmations")
        if isinstance(raw_confirmations, list):
            for conf in raw_confirmations:
                if isinstance(conf, Mapping) and conf.get("outcome") in (
                    "not_requested",
                    "timed_out",
                    "unsupported",
                ):
                    reasons.add("confirmation_required")

    sink_status = "none"
    sink_delivered = 0
    sink_skipped = 0
    sink_failed = 0
    sink_has_error = False
    raw_sink = payload.get("sink")
    if isinstance(raw_sink, Mapping):
        raw_s_del = raw_sink.get("delivered")
        if isinstance(raw_s_del, list):
            sink_delivered = len(raw_s_del)
        raw_s_skip = raw_sink.get("skipped")
        if isinstance(raw_s_skip, list):
            sink_skipped = len(raw_s_skip)
        raw_s_fail = raw_sink.get("failed")
        if isinstance(raw_s_fail, list):
            sink_failed = len(raw_s_fail)
        sink_has_error = (
            raw_sink.get("ok") is False
            or sink_failed > 0
            or bool(_clean_str(raw_sink.get("error")))
        )
        raw_s_status = _clean_str(raw_sink.get("status")).lower()
        if raw_s_status in _ALLOWED_SINK_STATUSES and raw_s_status != "none":
            sink_status = raw_s_status
        elif sink_has_error:
            sink_status = "error"
        else:
            sink_status = "unknown"
        if sink_has_error:
            reasons.add("sink_error")

    sink_errors = sink_failed if sink_failed > 0 else (1 if sink_has_error else 0)
    total_errors = fetch_errors + sink_errors

    step_codes: list[str] = []
    if status in ("login_required", "login_timeout", "window_closed", "host_busy"):
        step_codes.append(status)
    if "local_receipt_conflict" in reasons:
        step_codes.append("receipt_conflict")
    if invalid_staged > 0 or bool(reasons & {"document_validation_failed", "period_mismatch", "identity_mismatch"}):
        step_codes.append("rejected_document")
    if "unresolved_row" in reasons:
        step_codes.append("unresolved_row")
    if "confirmation_required" in reasons:
        step_codes.append("confirmation_handback")
    if has_other_incomplete_coverage or (status == "partial" and not step_codes):
        step_codes.append("incomplete_coverage")
    if restricted_pdfs > 0:
        step_codes.append("restricted_pdf")
    if sink_has_error:
        step_codes.append("sink_error")
    if status == "usage_error":
        step_codes.append("usage_error")
    elif status == "cancelled":
        step_codes.append("cancelled")
    elif fetch_errors > 0 and not (set(step_codes) & _ERROR_EXPLAINING_STEPS):
        step_codes.append("review_errors")

    safe_reasons = tuple(sorted(r for r in reasons if r in _ALLOWED_REASONS))
    safe_warnings = tuple(sorted(w for w in warnings if w in _ALLOWED_WARNINGS))

    return _Analysis(
        source=source if source in _ALLOWED_SOURCES else "unknown",
        status=status,
        staged=staged,
        valid_staged=valid_staged,
        invalid_staged=invalid_staged,
        skipped=skipped,
        errors=total_errors,
        coverage_entries=coverage_entries,
        incomplete_coverage=incomplete_coverage,
        restricted_pdfs=restricted_pdfs,
        already_held=already_held,
        warnings_count=warnings_count,
        diagnostic_steps=diagnostic_steps,
        diagnostic_milestones=diagnostic_milestones,
        diagnostic_ui_probes=diagnostic_ui_probes,
        sink_status=sink_status,
        sink_delivered=sink_delivered,
        sink_skipped=sink_skipped,
        sink_failed=sink_failed,
        diagnostic_stage=diagnostic_stage,
        diagnostic_error=diagnostic_error,
        reasons=safe_reasons,
        warnings=safe_warnings,
        step_codes=tuple(step_codes),
    )


def collection_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return integer collection counts and actionable fixed next steps for fetch JSON or manifest v1."""
    info = _analyze(payload)
    return {
        "staged": info.staged,
        "skipped": info.skipped,
        "errors": info.errors,
        "incomplete_coverage": info.incomplete_coverage,
        "restricted_pdfs": info.restricted_pdfs,
        "already_held": info.already_held,
        "next_steps": [_NEXT_STEP_TEXT[code] for code in info.step_codes],
    }


def support_report(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a privacy-safe offline support report containing only counts and allowlisted enums."""
    info = _analyze(payload)
    return {
        "report_version": REPORT_VERSION,
        "source": info.source,
        "status": info.status,
        "counts": {
            "staged": info.staged,
            "valid_staged": info.valid_staged,
            "invalid_staged": info.invalid_staged,
            "skipped": info.skipped,
            "errors": info.errors,
            "coverage_entries": info.coverage_entries,
            "incomplete_coverage": info.incomplete_coverage,
            "restricted_pdfs": info.restricted_pdfs,
            "already_held": info.already_held,
            "warnings": info.warnings_count,
            "diagnostic_steps": info.diagnostic_steps,
            "diagnostic_milestones": info.diagnostic_milestones,
            "diagnostic_ui_probes": info.diagnostic_ui_probes,
            "sink_delivered": info.sink_delivered,
            "sink_skipped": info.sink_skipped,
            "sink_failed": info.sink_failed,
        },
        "sink_status": info.sink_status,
        "diagnostic_stage": info.diagnostic_stage,
        "diagnostic_error": info.diagnostic_error,
        "reasons": list(info.reasons),
        "warnings": list(info.warnings),
        "next_step_codes": list(info.step_codes),
    }
