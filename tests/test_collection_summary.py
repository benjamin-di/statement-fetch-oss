"""Tests for pure collection summaries and privacy-safe offline support reports."""
from __future__ import annotations

import copy
import json
import re
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter

from statement_fetch import api, demo
from statement_fetch._diagnostics import DiagnosticRecorder
from statement_fetch._summary import collection_summary, support_report

_ENUM_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")

_TOP_REPORT_KEYS = frozenset(
    {
        "report_version",
        "source",
        "status",
        "counts",
        "sink_status",
        "diagnostic_stage",
        "diagnostic_error",
        "reasons",
        "warnings",
        "next_step_codes",
    }
)

_COUNT_KEYS = frozenset(
    {
        "staged",
        "valid_staged",
        "invalid_staged",
        "skipped",
        "errors",
        "coverage_entries",
        "incomplete_coverage",
        "restricted_pdfs",
        "already_held",
        "warnings",
        "diagnostic_steps",
        "diagnostic_milestones",
        "diagnostic_ui_probes",
        "sink_delivered",
        "sink_skipped",
        "sink_failed",
    }
)


def _locked_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=300)
    writer.encrypt("synthetic")
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _assert_report_schema_and_types(report: dict[str, Any]) -> None:
    assert set(report.keys()) == _TOP_REPORT_KEYS
    assert type(report["report_version"]) is int and report["report_version"] == 1
    assert isinstance(report["source"], str) and _ENUM_TOKEN_RE.fullmatch(report["source"])
    assert isinstance(report["status"], str) and _ENUM_TOKEN_RE.fullmatch(report["status"])
    assert isinstance(report["sink_status"], str) and _ENUM_TOKEN_RE.fullmatch(report["sink_status"])
    assert isinstance(report["diagnostic_stage"], str) and _ENUM_TOKEN_RE.fullmatch(report["diagnostic_stage"])
    assert isinstance(report["diagnostic_error"], str) and _ENUM_TOKEN_RE.fullmatch(report["diagnostic_error"])

    counts = report["counts"]
    assert isinstance(counts, dict) and set(counts.keys()) == _COUNT_KEYS
    for key, val in counts.items():
        assert type(val) is int and val >= 0, f"count {key!r} must be non-negative int, got {val!r}"

    for list_key in ("reasons", "warnings", "next_step_codes"):
        items = report[list_key]
        assert isinstance(items, list)
        for token in items:
            assert isinstance(token, str) and _ENUM_TOKEN_RE.fullmatch(token), (
                f"{list_key} token must be allowlisted enum, got {token!r}"
            )


def test_clean_cli_fetch_and_manifest_v1_parity() -> None:
    artifact_entry = {
        "artifact_id": "pdf",
        "name": "stmt-2026-10.pdf",
        "path": "stmt-2026-10.pdf",
        "sha256": "a" * 64,
        "bytes": 1234,
        "provider": "example-bank",
        "kind": "statement",
        "period": "2026-10",
        "valid": True,
    }
    cli_payload: dict[str, Any] = {
        "schema_version": 1,
        "command": "fetch",
        "provider": "example-bank",
        "status": "ok",
        "ok": True,
        "files": [artifact_entry],
        "skipped": [
            {"artifact": "pdf", "reason": "already_held:stmt-2026-09.pdf"},
            {"artifact": "csv", "reason": "empty"},
        ],
        "errors": [],
        "coverage": {
            "pdf": {"covered_from": "2026-09-01", "covered_to": "2026-10-31", "exhausted": True},
            "csv": {"covered_from": "2026-09-01", "covered_to": "2026-10-31", "exhausted": True},
        },
    }
    manifest_payload: dict[str, Any] = {
        "schema_version": 1,
        "api_version": 2,
        "provider": "example-bank",
        "status": "ok",
        "artifacts": [artifact_entry],
        "skipped": cli_payload["skipped"],
        "errors": [],
        "coverage": cli_payload["coverage"],
    }

    cli_summary = collection_summary(cli_payload)
    manifest_summary = collection_summary(manifest_payload)
    assert cli_summary == manifest_summary == {
        "staged": 1,
        "skipped": 2,
        "errors": 0,
        "incomplete_coverage": 0,
        "restricted_pdfs": 0,
        "already_held": 1,
        "next_steps": [],
    }

    cli_report = support_report(cli_payload)
    manifest_report = support_report(manifest_payload)
    _assert_report_schema_and_types(cli_report)
    _assert_report_schema_and_types(manifest_report)
    assert cli_report["source"] == "cli_fetch"
    assert manifest_report["source"] == "manifest_v1"
    assert cli_report["counts"] == manifest_report["counts"]
    assert cli_report["reasons"] == ["already_held", "empty"]


def test_dry_run_string_artifacts_are_not_counted_as_staged() -> None:
    payload = {
        "schema_version": 1,
        "command": "fetch",
        "provider": "example-bank",
        "status": "dry_run",
        "ok": True,
        "artifacts": ["pdf", "csv"],
    }
    summary = collection_summary(payload)
    assert summary["staged"] == 0
    assert summary["errors"] == 0
    assert summary["next_steps"] == []


def test_already_held_counted_only_when_proven() -> None:
    payload = {
        "schema_version": 1,
        "command": "fetch",
        "status": "partial",
        "files": [],
        "skipped": [
            {"artifact": "pdf", "reason": "already_held:jan.pdf"},
            {"artifact": "pdf", "reason": "existing:feb.pdf"},
            {"artifact": "pdf", "reason": "local_receipt_conflict"},
            {"artifact": "pdf", "reason": "no-documents"},
            {"artifact": "pdf", "reason": "filtered_out:savings"},
        ],
        "sink": {"sink": "dir", "ok": True, "status": "ok", "delivered": [], "skipped": ["jan.pdf"], "failed": []},
    }
    summary = collection_summary(payload)
    assert summary["skipped"] == 5
    assert summary["already_held"] == 2
    assert any("fresh output directory" in step.lower() for step in summary["next_steps"])


@pytest.mark.parametrize(
    ("status", "expected_fragment"),
    [
        ("login_required", "--fail-if-logged-out"),
        ("login_timeout", "login timeout"),
        ("window_closed", "browser window open"),
        ("host_busy", "other session"),
    ],
)
def test_login_and_session_statuses_produce_actionable_next_steps(status: str, expected_fragment: str) -> None:
    payload = {"schema_version": 1, "command": "fetch", "status": status, "files": [], "skipped": [], "errors": []}
    summary = collection_summary(payload)
    assert any(expected_fragment in step.lower() for step in summary["next_steps"])
    report = support_report(payload)
    _assert_report_schema_and_types(report)
    assert report["status"] == status
    assert status in report["next_step_codes"]


def test_unresolved_row_is_distinguished_from_generic_incomplete_coverage() -> None:
    unresolved_payload = {
        "schema_version": 1,
        "status": "partial",
        "artifacts": [],
        "skipped": [],
        "errors": [],
        "coverage": {
            "pdf": {
                "covered_from": "",
                "covered_to": "",
                "exhausted": False,
                "truncated_reason": "account_scoped",
                "account_refs": ["****1111", "****2222"],
                "by_account": [
                    {"account_ref": "****1111", "covered_from": "2026-10-01", "covered_to": "2026-10-31", "exhausted": True},
                    {"account_ref": "****2222", "covered_from": "", "covered_to": "", "exhausted": False, "truncated_reason": "unresolved_row"},
                ],
            }
        },
    }
    generic_payload = {
        "schema_version": 1,
        "status": "partial",
        "artifacts": [],
        "skipped": [],
        "errors": [],
        "coverage": {
            "pdf": {
                "covered_from": "2026-10-15",
                "covered_to": "2026-10-31",
                "exhausted": False,
                "truncated_reason": "max_pages",
            }
        },
    }

    unresolved_summary = collection_summary(unresolved_payload)
    generic_summary = collection_summary(generic_payload)
    assert unresolved_summary["incomplete_coverage"] == 1
    assert generic_summary["incomplete_coverage"] == 1
    assert unresolved_summary["next_steps"] != generic_summary["next_steps"]
    assert any("missing dates or account attribution" in s.lower() for s in unresolved_summary["next_steps"])
    assert any("partial coverage" in s.lower() for s in generic_summary["next_steps"])

    unresolved_report = support_report(unresolved_payload)
    generic_report = support_report(generic_payload)
    assert "unresolved_row" in unresolved_report["reasons"]
    assert unresolved_report["next_step_codes"] == ["unresolved_row"]
    assert "max_pages" in generic_report["reasons"]
    assert generic_report["next_step_codes"] == ["incomplete_coverage"]


def test_rejected_document_and_sink_error_next_steps() -> None:
    payload = {
        "schema_version": 1,
        "command": "fetch",
        "status": "partial",
        "files": [{"artifact_id": "pdf", "name": "ok.pdf", "valid": True}],
        "skipped": [],
        "errors": ["pdf: document_validation_failed"],
        "coverage": {"pdf": {"exhausted": False, "truncated_reason": "provider_error"}},
        "sink": {
            "sink": "dir",
            "ok": False,
            "status": "error",
            "delivered": [],
            "skipped": [],
            "failed": [{"name": "ok.pdf", "error": "disk full"}],
        },
    }
    summary = collection_summary(payload)
    assert summary["staged"] == 1
    assert summary["errors"] == 2
    assert summary["incomplete_coverage"] == 1
    assert any("rejected or mismatched" in s.lower() for s in summary["next_steps"])
    assert any("sink configuration" in s.lower() for s in summary["next_steps"])

    report = support_report(payload)
    _assert_report_schema_and_types(report)
    assert report["sink_status"] == "error"
    assert report["counts"]["sink_failed"] == 1
    assert "document_validation_failed" in report["reasons"]
    assert "sink_error" in report["reasons"]
    assert "rejected_document" in report["next_step_codes"]
    assert "sink_error" in report["next_step_codes"]


def test_genuine_stage_and_diagnostic_recorder_manifest(tmp_path: Path) -> None:
    stage = api.Stage(
        "example-bank",
        stage_dir=tmp_path / "stage",
        skip_existing=True,
        existing_keys=("already.pdf",),
    )
    recorder = DiagnosticRecorder()
    recorder.set_stage("downloading")
    recorder.record("open_portal", detail="loaded /statements/99999999", url="https://demo.example-bank.invalid/acct/12345678")
    recorder.record_milestone("list_ready", detail="rows=3")
    recorder.add_ui_probe("inbox", {"fp": "abc123", "notices": ["Something went wrong"]})
    recorder.set_error(api.DownloadTimeoutError("timed out downloading secret-file.pdf"))
    stage.attach_diagnostics(recorder)

    assert stage.skip_known_existing("pdf", "already.pdf") is True
    stage.add_bytes(demo.DEMO_PDF, artifact_id="pdf", kind="statement", period="2026-10", filename="ok.pdf", validator=api.validate_pdf)
    stage.add_bytes(_locked_pdf(), artifact_id="locked", kind="statement", period="2026-10", filename="locked.pdf", validator=api.validate_pdf)
    bad = stage.add_bytes(b"not-a-pdf", artifact_id="bad", kind="statement", period="2026-10", filename="bad.pdf", validator=api.validate_pdf)
    assert not bad.valid
    stage.record_listing_coverage(
        "listing",
        date(2026, 10, 1),
        date(2026, 10, 31),
        account_refs=("****1111",),
        unresolved={"****2222": "unresolved_row"},
    )
    stage.record_confirmation("pdf", "pin_prompt", "not_requested", 0.0)

    manifest = stage.to_manifest_payload(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        requested_artifacts=("pdf", "locked", "bad", "listing"),
        diagnostics=recorder.to_dict(),
    )

    summary = collection_summary(manifest)
    assert summary["staged"] == 2
    assert summary["skipped"] == 1
    assert summary["already_held"] == 1
    assert summary["errors"] == 1
    assert summary["restricted_pdfs"] == 1
    assert summary["incomplete_coverage"] == 2
    assert any("rejected or mismatched" in s.lower() for s in summary["next_steps"])
    assert any("missing dates or account attribution" in s.lower() for s in summary["next_steps"])
    assert any("--confirmation-handback" in s.lower() for s in summary["next_steps"])
    assert any("password-protected" in s.lower() for s in summary["next_steps"])

    report = support_report(manifest)
    _assert_report_schema_and_types(report)
    assert report["source"] == "manifest_v1"
    assert report["status"] == "partial"
    assert report["diagnostic_stage"] == "downloading"
    assert report["diagnostic_error"] == "download_timeout"
    assert report["counts"]["diagnostic_steps"] >= 2
    assert report["counts"]["diagnostic_milestones"] >= 1
    assert report["counts"]["diagnostic_ui_probes"] == 1
    assert report["counts"]["restricted_pdfs"] == 1
    assert "pdf_restricted" in report["warnings"]
    assert "unresolved_row" in report["reasons"]
    assert "already_held" in report["reasons"]
    assert "document_validation_failed" in report["reasons"]
    assert "confirmation_required" in report["reasons"]
    raw_json = json.dumps(report)
    for leaked in ("example-bank", "already.pdf", "locked.pdf", "secret-file.pdf", "demo.example-bank.invalid", "****1111", "****2222", "2026-10"):
        assert leaked not in raw_json


def test_support_report_blocks_malicious_deeply_nested_synthetic_canaries() -> None:
    canaries = [
        "CANARY_PROVIDER_XYZ",
        "CANARY_STATUS_LEAK",
        "CANARY_ART_ID_99",
        "CANARY_DYNAMIC_KEY",
        "CANARY_OPTION_VALUE",
        "CANARY_FILENAME_STMT.pdf",
        "/home/canary-user/private/dir/stmt.pdf",
        "SYNTHETIC-ACCOUNT-1111",
        "2026-10-31T23:59:59Z",
        "CANARY_ERROR_TEXT",
        "CANARY_DEEP_NESTED_SECRET",
        "CANARY_EXC_TYPE",
        "CANARY_STAGE_NAME",
        "CANARY_SINK_STATUS",
        "CANARY_WARNING_TAG",
        "987654321098",
    ]

    deep: Any = {"CANARY_DEEP_KEY": "CANARY_DEEP_NESTED_SECRET", "num": 987654321098}
    for _ in range(120):
        deep = {"CANARY_DYNAMIC_KEY": [deep]}

    payload: dict[str, Any] = {
        "schema_version": 1,
        "command": "fetch",
        "provider": "CANARY_PROVIDER_XYZ",
        "status": "CANARY_STATUS_LEAK",
        "created_at": "2026-10-31T23:59:59Z",
        "period_start": "2026-10-01",
        "period_end": "2026-10-31",
        "stage_dir": "/home/canary-user/private/dir/stmt.pdf",
        "options": {"CANARY_DYNAMIC_KEY": "CANARY_OPTION_VALUE", "deep": deep},
        "files": [
            {
                "artifact_id": "CANARY_ART_ID_99",
                "name": "CANARY_FILENAME_STMT.pdf",
                "account_ref": "SYNTHETIC-ACCOUNT-1111",
                "valid": True,
                "meta": {"deep": deep},
            }
        ],
        "skipped": [
            {"artifact": "CANARY_ART_ID_99", "reason": "already_held:CANARY_FILENAME_STMT.pdf"},
            {"artifact": "CANARY_ART_ID_99", "reason": "CANARY_DYNAMIC_KEY:secret"},
        ],
        "errors": ["CANARY_ERROR_TEXT /home/canary-user/private/dir/stmt.pdf"],
        "coverage": {
            "CANARY_ART_ID_99": {
                "exhausted": False,
                "truncated_reason": "CANARY_DYNAMIC_KEY",
                "extra": deep,
            }
        },
        "diagnostics": {
            "last_stage": "CANARY_STAGE_NAME",
            "exc_type": "CANARY_EXC_TYPE",
            "error_code": "CANARY_ERROR_TEXT",
            "steps_count": 987654321098,
            "warnings": ["pdf_restricted:CANARY_ART_ID_99", "CANARY_WARNING_TAG:secret"],
            "steps": [{"action": "CANARY_ERROR_TEXT", "detail": "SYNTHETIC-ACCOUNT-1111", "deep": deep}],
            "milestones": [{"action": "CANARY_ERROR_TEXT", "detail": "CANARY_OPTION_VALUE"}],
            "ui_probes": [{"at": "CANARY_STAGE_NAME", "notices": ["CANARY_ERROR_TEXT"]}],
            "truncated": True,
        },
        "sink": {
            "sink": "CANARY_PROVIDER_XYZ",
            "ok": False,
            "status": "CANARY_SINK_STATUS",
            "error": "CANARY_ERROR_TEXT",
            "delivered": ["CANARY_FILENAME_STMT.pdf"],
            "skipped": ["CANARY_FILENAME_STMT.pdf"],
            "failed": [{"name": "CANARY_FILENAME_STMT.pdf", "error": "CANARY_ERROR_TEXT"}],
            "details": deep,
        },
        "observed": {"deep": deep},
    }

    snapshot = copy.deepcopy(payload)
    summary = collection_summary(payload)
    report = support_report(payload)
    assert payload == snapshot

    _assert_report_schema_and_types(report)
    assert report["status"] == "unknown"
    assert report["sink_status"] == "error"
    assert report["diagnostic_stage"] == "unknown"
    assert report["diagnostic_error"] == "other"
    assert report["counts"]["diagnostic_steps"] == 10_000

    for serialized in (json.dumps(report), json.dumps(summary)):
        for canary in canaries:
            assert canary not in serialized, f"canary leaked: {canary!r}"


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        "not-a-mapping",
        123,
        {
            "schema_version": True,
            "status": 42,
            "files": "not-a-list",
            "artifacts": 99,
            "skipped": [None, 123, {"reason": 456}],
            "errors": [None, "", 789],
            "error": 123,
            "coverage": {
                "a": "not-a-dict",
                "b": {"exhausted": "no", "truncated_reason": 123, "by_account": "bad"},
                "c": {"by_account": [None, "bad", {"exhausted": False, "truncated_reason": None}]},
            },
            "diagnostics": {
                "last_stage": 123,
                "exc_type": None,
                "error_code": ["bad"],
                "steps_count": True,
                "steps": "bad",
                "milestones": None,
                "ui_probes": 5,
                "warnings": [None, 123, ""],
                "truncated": "yes",
            },
            "observed": {"confirmations": "bad"},
            "sink": {"ok": "no", "status": 123, "delivered": "bad", "skipped": None, "failed": "bad", "error": 99},
        },
        {"diagnostics": {"steps_count": -50}},
    ],
)
def test_malformed_inputs_handled_safely(bad_payload: Any) -> None:
    summary = collection_summary(bad_payload)
    report = support_report(bad_payload)
    _assert_report_schema_and_types(report)
    for key in ("staged", "skipped", "errors", "incomplete_coverage", "restricted_pdfs", "already_held"):
        assert type(summary[key]) is int and summary[key] >= 0
    assert isinstance(summary["next_steps"], list)
    assert all(isinstance(step, str) for step in summary["next_steps"])
