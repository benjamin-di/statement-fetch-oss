"""Behavioral tests for PaperPull read-only archive inventory scanning."""
from __future__ import annotations

import csv
import io
import json
import time
from pathlib import Path
from typing import Any

import pytest

from statement_fetch.archives.models import ArchiveSource
from statement_fetch.paperpull import adapter, indexes
from statement_fetch.paperpull.progress import document_key_digest

DOC_HEADERS = [
    "Account Holder",
    "Document Date",
    "Category",
    "Document Summary",
    "Document Title",
    "Period",
    "PDF Filename",
    "PDF Full Path",
    "PDF File Size",
    "PDF Page Count",
    "Source URL",
    "Classification Confidence",
    "Downloaded At",
    "Verified At",
    "Processing Status",
    "Notes",
]

ACCOUNT_DOC_HEADERS = [
    "Account Holder",
    "Document Date",
    "Category",
    "Document Summary",
    "Document Title",
    "Account",
    "Period",
    "PDF Filename",
    "PDF Full Path",
    "PDF File Size",
    "PDF Page Count",
    "Source URL",
    "Classification Confidence",
    "Downloaded At",
    "Verified At",
    "Processing Status",
    "Notes",
]

RECEIPT_HEADERS = [
    "Account Holder",
    "Purchase Date",
    "Purchase Type",
    "Order or Receipt Number",
    "Order Total",
    "Purchase Summary",
    "PDF Filename",
    "PDF Full Path",
    "Document Type",
    "Receipt Status",
    "Receipt Count",
    "Classification Confidence",
    "Receipt URL",
    "PDF File Size",
    "PDF Page Count",
    "Downloaded At",
    "Verified At",
    "Processing Status",
    "Notes",
]


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]], *, bom: bool = True) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({h: row.get(h, "") for h in headers})
    encoding = "utf-8-sig" if bom else "utf-8"
    path.write_bytes(buf.getvalue().encode(encoding))


def _make_source(root: Path, index_name: str = "Bank Document Index.csv") -> ArchiveSource:
    return ArchiveSource(
        id="src-test",
        provider="synthetic-bank",
        profile="local-default",
        index=root / index_name,
        roots=(root,),
    )


def test_account_document_schema_reordered_extra_columns_and_document_key(tmp_path: Path) -> None:
    headers = list(reversed(ACCOUNT_DOC_HEADERS)) + ["Custom Extra", "Document Key"]
    pdf_path = str(tmp_path / "Statements" / "2025-01.pdf")
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        headers,
        [
            {
                "Account Holder": "Holder Should Not Be Account",
                "Account": "Checking ...1234",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Summary": "Jan statement",
                "Document Title": "Monthly Statement",
                "Period": "2025-01",
                "PDF Filename": "2025-01.pdf",
                "PDF Full Path": pdf_path,
                "PDF File Size": "12,345",
                "PDF Page Count": "4",
                "Processing Status": "PDF Verified",
                "Notes": "",
                "Custom Extra": "ignored",
                "Document Key": "dk-001",
            }
        ],
    )

    inv = adapter.scan(_make_source(tmp_path))
    assert inv.records == 1
    assert inv.warnings == ()
    assert len(inv.candidates) == 1
    cand = inv.candidates[0]
    assert cand.record == "key:dk-001"
    assert cand.component == "primary"
    assert cand.raw_path == pdf_path
    assert cand.account == "Checking ...1234"
    assert cand.size == 12345
    assert cand.pages == 4
    assert cand.disposition == "eligible"
    assert cand.reason == ""


def test_document_schema_never_populates_account_from_account_holder(tmp_path: Path) -> None:
    pdf_path = str(tmp_path / "2025-02.pdf")
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        DOC_HEADERS,
        [
            {
                "Account Holder": "Private Person",
                "Document Date": "2025-02-28",
                "Category": "Statements",
                "Document Summary": "Feb statement",
                "Document Title": "Monthly Statement",
                "Period": "2025-02",
                "PDF Filename": "2025-02.pdf",
                "PDF Full Path": pdf_path,
                "PDF File Size": "2048",
                "PDF Page Count": "2",
                "Processing Status": "Completed",
                "Notes": "",
            }
        ],
    )

    inv = adapter.scan(_make_source(tmp_path))
    assert len(inv.candidates) == 1
    assert inv.candidates[0].account == ""
    assert inv.candidates[0].disposition == "eligible"


def test_per_line_utf8_bom_cp1252_multiline_and_formula_unescaping(tmp_path: Path) -> None:
    index_path = tmp_path / "Bank Document Index.csv"
    header_line = ",".join(DOC_HEADERS) + "\r\n"
    # Line 1 in CP1252 (Café -> b"Caf\xe9"), with formula-escaped values and multiline summary.
    pdf_path = str(tmp_path / "=Formula; -1+1.pdf")
    stored_pdf_path = pdf_path.replace("; -1+1", ";' -1+1")
    row1 = (
        f'Holder,2025-03-01,Statements,"Line 1\n\'=SUM(A1:A2)","\'=Title;\'-1+1",2025-03,'
        f'"\'=Formula;\' -1+1.pdf","{stored_pdf_path}",100,1,,High,,,Completed,"Caf\xe9;\' -12.34"\r\n'
    )
    # Line 2 in UTF-8 with literal leading quote before formula (''=real) and plain negative (-12.34).
    pdf_path2 = str(tmp_path / "2025-04.pdf")
    row2 = (
        f'Holder,2025-04-01,Statements,"-12.34","\'\'=Real",2025-04,'
        f'2025-04.pdf,"{pdf_path2}",200,2,,High,,,Completed,"UTF-8 €"\r\n'
    )
    raw_bytes = (
        b"\xef\xbb\xbf"
        + header_line.encode("utf-8")
        + row1.encode("cp1252")
        + row2.encode("utf-8")
    )
    index_path.write_bytes(raw_bytes)

    parsed = indexes.parse_index_csv(raw_bytes)
    assert parsed.rows[0]["Document Summary"] == "Line 1\n=SUM(A1:A2)"
    assert parsed.rows[0]["Document Title"] == "=Title;-1+1"
    assert parsed.rows[0]["PDF Full Path"] == pdf_path
    assert parsed.rows[0]["Notes"] == "Café; -12.34"
    assert parsed.rows[1]["Document Summary"] == "-12.34"
    assert parsed.rows[1]["Document Title"] == "'=Real"
    assert parsed.rows[1]["Notes"] == "UTF-8 €"

    inv = adapter.scan(_make_source(tmp_path))
    assert inv.records == 2
    assert [c.raw_path for c in inv.candidates] == [pdf_path, pdf_path2]
    assert all(c.disposition == "eligible" for c in inv.candidates)


def test_invalid_duplicate_ambiguous_and_bounded_headers_fail_closed(tmp_path: Path) -> None:
    # Duplicate header
    dup_path = tmp_path / "dup.csv"
    dup_path.write_text(",".join(DOC_HEADERS + ["Notes"]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_dup:
        adapter.scan(_make_source(tmp_path, "dup.csv"))
    assert str(exc_dup.value) == "duplicate_index_header"

    # Order History (missing PDF Full Path / Receipt Status / Receipt Count)
    oh_path = tmp_path / "Order History.csv"
    oh_path.write_text("Account Holder,Purchase Date,Order or Receipt Number,Item Name\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_oh:
        adapter.scan(_make_source(tmp_path, "Order History.csv"))
    assert str(exc_oh.value) == "invalid_index_header"

    # Ambiguous header combining both document and receipt required columns
    amb_path = tmp_path / "amb.csv"
    combined_headers = list(dict.fromkeys(DOC_HEADERS + RECEIPT_HEADERS))
    amb_path.write_text(",".join(combined_headers) + "\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_amb:
        adapter.scan(_make_source(tmp_path, "amb.csv"))
    assert str(exc_amb.value) == "ambiguous_index_header"

    # Byte limit enforced via read_file
    big_path = tmp_path / "big.csv"
    _write_csv(big_path, DOC_HEADERS, [{"Document Date": "2025-01-01", "Processing Status": "Completed"}])
    with pytest.raises(ValueError) as exc_big:
        adapter.scan(_make_source(tmp_path, "big.csv"), index_limit=10)
    assert str(exc_big.value) == "index_too_large"
    assert str(big_path) not in str(exc_big.value)

    # Record limit and field limit
    csv_bytes = big_path.read_bytes()
    with pytest.raises(indexes.IndexFormatError) as exc_rec:
        indexes.parse_index_csv(csv_bytes, max_records=0)
    assert exc_rec.value.code == "index_record_limit"

    with pytest.raises(indexes.IndexFormatError) as exc_field:
        indexes.parse_index_csv(csv_bytes, max_field_chars=5)
    assert exc_field.value.code == "index_field_limit"


def test_inconsistent_source_scan_detects_mid_scan_index_and_sidecar_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_path = tmp_path / "Bank Document Index.csv"
    wait_path = tmp_path / "Bank Document Index (rows waiting).json"
    prog_path = tmp_path / "progress.json"
    _write_csv(index_path, DOC_HEADERS, [])
    wait_path.write_text(json.dumps({"rows": []}), encoding="utf-8")
    prog_path.write_text("{}", encoding="utf-8")

    real_read = adapter.read_file
    calls: dict[Path, int] = {}

    def _mutating_sidecar(path: Path, roots: tuple[Path, ...], limit: int) -> bytes:
        calls[path] = calls.get(path, 0) + 1
        data = real_read(path, roots, limit)
        if path == wait_path and calls[path] == 2:
            return json.dumps({"rows": [{"id": "1", "row": {}}]}).encode("utf-8")
        return data

    monkeypatch.setattr(adapter, "read_file", _mutating_sidecar)
    with pytest.raises(ValueError) as exc:
        adapter.scan(_make_source(tmp_path))
    assert str(exc.value) == "inconsistent_source_scan"

    calls.clear()

    def _mutating_progress(path: Path, roots: tuple[Path, ...], limit: int) -> bytes:
        calls[path] = calls.get(path, 0) + 1
        data = real_read(path, roots, limit)
        if path == prog_path and calls[path] == 2:
            return b'{"k": {"downloaded_ok": true}}'
        return data

    monkeypatch.setattr(adapter, "read_file", _mutating_progress)
    with pytest.raises(ValueError) as exc2:
        adapter.scan(_make_source(tmp_path))
    assert str(exc2.value) == "inconsistent_source_scan"


def test_duplicate_redownload_keeps_both_versions_and_detects_conflicts(tmp_path: Path) -> None:
    v1 = str(tmp_path / "2025-01 Statement.pdf")
    v2 = str(tmp_path / "2025-01 Statement (2).pdf")
    shared = str(tmp_path / "shared.pdf")
    flaky = str(tmp_path / "flaky.pdf")
    headers = DOC_HEADERS + ["Document Key"]
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        headers,
        [
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Monthly",
                "PDF Full Path": v1,
                "Processing Status": "Completed",
                "Document Key": "key-same",
            },
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Monthly",
                "PDF Full Path": v2,
                "Processing Status": "PDF Verified",
                "Document Key": "key-same",
            },
            # Exact duplicate of v1 -> deduplicated
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Monthly",
                "PDF Full Path": v1,
                "Processing Status": "Completed",
                "Document Key": "key-same",
            },
            # Two distinct keys claiming the exact same path -> conflicting_path
            {
                "Document Date": "2025-02-28",
                "Category": "Statements",
                "Document Title": "Feb A",
                "PDF Full Path": shared,
                "Processing Status": "Completed",
                "Document Key": "key-a",
            },
            {
                "Document Date": "2025-02-28",
                "Category": "Statements",
                "Document Title": "Feb B",
                "PDF Full Path": shared,
                "Processing Status": "Completed",
                "Document Key": "key-b",
            },
            # Same path with Completed vs Failed -> conflicting_status
            {
                "Document Date": "2025-03-31",
                "Category": "Statements",
                "Document Title": "Mar",
                "PDF Full Path": flaky,
                "Processing Status": "Completed",
                "Document Key": "key-flaky",
            },
            {
                "Document Date": "2025-03-31",
                "Category": "Statements",
                "Document Title": "Mar",
                "PDF Full Path": flaky,
                "Processing Status": "Failed",
                "Document Key": "key-flaky",
            },
        ],
    )

    inv = adapter.scan(_make_source(tmp_path))
    assert "conflicting_index_rows" in inv.warnings

    same_key = [c for c in inv.candidates if c.record == "key:key-same"]
    assert [(c.raw_path, c.disposition) for c in same_key] == [
        (v1, "eligible"),
        (v2, "eligible"),
    ]
    assert {c.component for c in same_key} == {"primary"}
    assert all(not c.component.startswith("primary#") for c in same_key)

    shared_cands = [c for c in inv.candidates if c.raw_path == shared]
    assert len(shared_cands) == 2
    assert all(c.disposition == "review" and c.reason == "conflicting_path" for c in shared_cands)

    flaky_cands = [c for c in inv.candidates if c.raw_path == flaky]
    assert all(c.disposition == "review" and c.reason == "conflicting_status" for c in flaky_cands)


def test_receipt_identity_and_weak_identity_empty_when_absent(tmp_path: Path) -> None:
    p1 = str(tmp_path / "r1.pdf")
    p2 = str(tmp_path / "r2.pdf")
    p3 = str(tmp_path / "r3.pdf")
    _write_csv(
        tmp_path / "Shop Receipt Index.csv",
        RECEIPT_HEADERS,
        [
            {
                "Purchase Date": "2025-05-01",
                "Purchase Type": "Online",
                "Order or Receipt Number": "ORD-100",
                "Purchase Summary": "Widget",
                "PDF Filename": "r1.pdf",
                "PDF Full Path": p1,
                "Document Type": "Invoice",
                "Receipt Status": "Verified",
                "Receipt Count": "1",
                "Processing Status": "PDF Verified",
                "Notes": "",
            },
            # Missing order number -> weak identity (record == "")
            {
                "Purchase Date": "2025-05-02",
                "Purchase Type": "In-Store",
                "Order or Receipt Number": "",
                "Purchase Summary": "Cash receipt",
                "PDF Filename": "r2.pdf",
                "PDF Full Path": p2,
                "Document Type": "Receipt",
                "Receipt Status": "Verified",
                "Receipt Count": "1",
                "Processing Status": "Completed",
                "Notes": "",
            },
            # Order number without type or date -> weak identity (record == "")
            {
                "Purchase Date": "",
                "Purchase Type": "",
                "Order or Receipt Number": "ORD-UNQUALIFIED",
                "Purchase Summary": "Unknown",
                "PDF Filename": "r3.pdf",
                "PDF Full Path": p3,
                "Document Type": "Receipt",
                "Receipt Status": "Verified",
                "Receipt Count": "1",
                "Processing Status": "Completed",
                "Notes": "",
            },
        ],
    )

    inv = adapter.scan(_make_source(tmp_path, "Shop Receipt Index.csv"))
    assert [(c.record, c.disposition) for c in inv.candidates] == [
        ("receipt:Online|ORD-100|2025-05-01", "eligible"),
        ("", "eligible"),
        ("", "eligible"),
    ]


def test_all_dispositions_and_completed_without_path_never_claims_possession(tmp_path: Path) -> None:
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        DOC_HEADERS,
        [
            {
                "Document Date": "2025-01-01",
                "Category": "Statements",
                "Document Title": "Combined",
                "PDF Full Path": "",
                "Processing Status": "Completed",
                "Notes": "Combined statement covered by Checking",
            },
            {
                "Document Date": "2025-01-02",
                "Category": "Statements",
                "Document Title": "Missing Path",
                "PDF Full Path": "",
                "Processing Status": "Completed",
                "Notes": "",
            },
            {
                "Document Date": "2025-01-03",
                "Category": "Statements",
                "Document Title": "Needs Review",
                "PDF Full Path": str(tmp_path / "Manual Review" / "bad.pdf"),
                "Processing Status": "Needs Manual Review",
                "Notes": "",
            },
            {
                "Document Date": "2025-01-04",
                "Category": "Statements",
                "Document Title": "Manual Path Completed",
                "PDF Full Path": str(tmp_path / "Manual Review" / "sneaky.pdf"),
                "Processing Status": "Completed",
                "Notes": "",
            },
            {
                "Document Date": "2025-01-05",
                "Category": "Statements",
                "Document Title": "Failed Doc",
                "PDF Full Path": "",
                "Processing Status": "Failed",
                "Notes": "",
            },
            {
                "Document Date": "2025-01-06",
                "Category": "Statements",
                "Document Title": "Canceled Doc",
                "PDF Full Path": "",
                "Processing Status": "Canceled",
                "Notes": "",
            },
            {
                "Document Date": "2025-01-07",
                "Category": "Statements",
                "Document Title": "No Receipt",
                "PDF Full Path": "",
                "Processing Status": "No Receipt Available",
                "Notes": "",
            },
            {
                "Document Date": "2025-01-08",
                "Category": "Statements",
                "Document Title": "Unknown Status",
                "PDF Full Path": str(tmp_path / "u.pdf"),
                "Processing Status": "MysteryState",
                "Notes": "",
            },
            {
                "Document Date": "2025-01-09",
                "Category": "Statements",
                "Document Title": "Non PDF",
                "PDF Full Path": str(tmp_path / "export.csv"),
                "Processing Status": "Completed",
                "Notes": "",
            },
        ],
    )

    inv = adapter.scan(_make_source(tmp_path))
    got = [(c.disposition, c.reason) for c in inv.candidates]
    assert got == [
        ("reference", "combined_statement_no_path"),
        ("unavailable", "completed_without_path"),
        ("review", "manual_review"),
        ("review", "manual_review_path"),
        ("unavailable", "failed"),
        ("unavailable", "cancelled"),
        ("unavailable", "no_receipt_available"),
        ("review", "unknown_status"),
        ("unsupported", "unsupported_non_pdf"),
    ]
    assert "completed_without_path" in inv.warnings
    assert "unknown_processing_status" in inv.warnings
    assert all(c.disposition != "eligible" for c in inv.candidates)


def test_progress_reconciliation_companions_exclusions_unindexed_and_never_notes(tmp_path: Path) -> None:
    inv1 = str(tmp_path / "Online" / "ord1-part1.pdf")
    inv2 = str(tmp_path / "Online" / "ord1-part2.pdf")
    inv_dropped = str(tmp_path / "Manual Review" / "ord1-aside.pdf")
    set_aside_path = str(tmp_path / "Online" / "ord1-setaside.pdf")
    csv_companion = str(tmp_path / "Online" / "ord1.csv")
    extra_pdf = str(tmp_path / "Online" / "ord1-extra.pdf")
    unindexed_pdf = str(tmp_path / "Online" / "ord2.pdf")
    imported_pdf = str(tmp_path / "Online" / "imported.pdf")
    notes_only_pdf = str(tmp_path / "Online" / "ord3.pdf")

    _write_csv(
        tmp_path / "Shop Receipt Index.csv",
        RECEIPT_HEADERS,
        [
            {
                "Purchase Date": "2025-06-01",
                "Purchase Type": "Online",
                "Order or Receipt Number": "ORD-1",
                "Purchase Summary": "Split order",
                "PDF Filename": "ord1-part1.pdf",
                "PDF Full Path": inv1,
                "Document Type": "Invoice",
                "Receipt Status": "Verified",
                "Receipt Count": "4",  # Expect 4, only 3 structured PDFs -> incomplete_companion_files
                "Processing Status": "PDF Verified",
                "Notes": "Also saved: ghost_from_notes.pdf",
            },
            # Historical row with Notes mentioning Also saved, no progress record -> never derive from Notes
            {
                "Purchase Date": "2025-06-02",
                "Purchase Type": "Online",
                "Order or Receipt Number": "ORD-3",
                "Purchase Summary": "Historical split",
                "PDF Filename": "ord3.pdf",
                "PDF Full Path": notes_only_pdf,
                "Document Type": "Invoice",
                "Receipt Status": "Verified",
                "Receipt Count": "2",
                "Processing Status": "Completed",
                "Notes": "Also saved: never_parse_me.pdf",
            },
        ],
    )

    progress_data: dict[str, Any] = {
        "Online:ORD-1": {
            "state": "PDF Verified",
            "downloaded_ok": True,
            "purchase_type": "Online",
            "order_number": "ORD-1",
            "purchase_date": "2025-06-01",
            "pdf_path": inv1,
            "receipt_count": 4,
            "invoices": [
                {"file": inv1, "part": "1 of 4", "kept": True, "size": 1000, "pages": 1},
                {"file": inv2, "part": "2 of 4", "kept": True, "size": 1200, "pages": 2},
                {"file": inv_dropped, "part": "3 of 4", "kept": False, "size": 500, "pages": 1},
            ],
            "additional_files": [extra_pdf],
            "csv_path": csv_companion,
            "set_aside": [{"file": set_aside_path}],
        },
        "Online:ORD-2": {
            "state": "Completed",
            "downloaded_ok": True,
            "purchase_type": "Online",
            "order_number": "ORD-2",
            "purchase_date": "2025-06-03",
            "pdf_path": unindexed_pdf,
            "pdf_size": 900,
            "pdf_pages": 1,
        },
        "Online:ORD-IMPORTED": {
            "state": "Completed",
            "downloaded_ok": True,
            "imported_at": "2025-06-04T00:00:00Z",
            "purchase_type": "Online",
            "order_number": "ORD-IMPORTED",
            "purchase_date": "2025-06-04",
            "pdf_path": imported_pdf,
        },
    }
    (tmp_path / "progress.json").write_text(json.dumps(progress_data), encoding="utf-8")

    inv = adapter.scan(_make_source(tmp_path, "Shop Receipt Index.csv"))
    paths = [c.raw_path for c in inv.candidates]

    # Retained structured files included
    assert inv1 in paths
    assert inv2 in paths
    assert extra_pdf in paths
    assert unindexed_pdf in paths
    assert notes_only_pdf in paths
    # Non-PDF csv_path reported as unsupported
    csv_cands = [c for c in inv.candidates if c.raw_path == csv_companion]
    assert len(csv_cands) == 1
    assert csv_cands[0].disposition == "unsupported"
    assert csv_cands[0].reason == "unsupported_non_pdf"

    # Excluded: kept=False, set_aside, imported_at, and anything only in Notes
    assert inv_dropped not in paths
    assert set_aside_path not in paths
    assert imported_pdf not in paths
    assert all("ghost_from_notes.pdf" not in p for p in paths)
    assert all("never_parse_me.pdf" not in p for p in paths)

    assert "omitted_companion_files" in inv.warnings
    assert "incomplete_companion_files" in inv.warnings
    assert "unindexed_progress_records" in inv.warnings


def test_waiting_sidecar_read_only_reports_pending_and_continues_committed_rows(tmp_path: Path) -> None:
    index_path = tmp_path / "Bank Document Index.csv"
    committed_pdf = str(tmp_path / "2025-01.pdf")
    waiting_pdf = str(tmp_path / "2025-02.pdf")
    _write_csv(
        index_path,
        DOC_HEADERS,
        [
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Jan",
                "PDF Full Path": committed_pdf,
                "Processing Status": "Completed",
            }
        ],
    )
    sidecar_path = tmp_path / "Bank Document Index (rows waiting).json"
    sidecar_payload = json.dumps(
        {
            "ledger": "Bank Document Index.csv",
            "rows": [
                {
                    "id": "w1",
                    "row": {
                        "Document Date": "2025-02-28",
                        "Category": "Statements",
                        "Document Title": "Feb",
                        "PDF Full Path": waiting_pdf,
                        "Processing Status": "Completed",
                    },
                }
            ],
        }
    )
    sidecar_path.write_text(sidecar_payload, encoding="utf-8")

    # Historical archive: no progress.json present
    inv = adapter.scan(_make_source(tmp_path))
    assert "waiting_rows_pending" in inv.warnings
    assert inv.records == 2
    assert [(c.raw_path, c.disposition, c.reason) for c in inv.candidates] == [
        (committed_pdf, "eligible", ""),
        (waiting_pdf, "pending", "waiting_sidecar_row"),
    ]
    # Sidecar untouched (read-only)
    assert sidecar_path.read_text(encoding="utf-8") == sidecar_payload


def test_bounded_linear_reconciliation_no_quadratic_joins(tmp_path: Path) -> None:
    count = 2000
    headers = DOC_HEADERS + ["Document Key"]
    rows = []
    progress: dict[str, Any] = {}
    for i in range(count):
        key = f"stmt:{i}"
        pdf = str(tmp_path / f"stmt-{i}.pdf")
        rows.append(
            {
                "Document Date": "2025-01-01",
                "Category": "Statements",
                "Document Title": f"Stmt {i}",
                "PDF Full Path": pdf,
                "Processing Status": "Completed",
                "Document Key": document_key_digest(key),
            }
        )
        progress[key] = {"state": "Completed", "downloaded_ok": True, "pdf_path": pdf}

    _write_csv(tmp_path / "Bank Document Index.csv", headers, rows)
    (tmp_path / "progress.json").write_text(json.dumps(progress), encoding="utf-8")

    start = time.monotonic()
    inv = adapter.scan(_make_source(tmp_path))
    elapsed = time.monotonic() - start
    assert inv.records == count
    assert len(inv.candidates) == count
    assert inv.warnings == ()
    assert elapsed < 3.0


def test_no_weak_identity_from_title_dates_or_filename(tmp_path: Path) -> None:
    p1 = str(tmp_path / "2025-01-statement.pdf")
    p2 = str(tmp_path / "2025-02-statement.pdf")
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        ACCOUNT_DOC_HEADERS,
        [
            {
                "Account Holder": "Holder",
                "Account": "Checking ...1234",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Summary": "Jan statement",
                "Document Title": "Monthly Statement",
                "Period": "2025-01",
                "PDF Filename": "2025-01-statement.pdf",
                "PDF Full Path": p1,
                "Processing Status": "Completed",
            },
            {
                "Account Holder": "Holder",
                "Account": "Checking ...1234",
                "Document Date": "2025-02-28",
                "Category": "Statements",
                "Document Summary": "Feb statement",
                "Document Title": "Monthly Statement",
                "Period": "2025-02",
                "PDF Filename": "2025-02-statement.pdf",
                "PDF Full Path": p2,
                "Processing Status": "PDF Verified",
            },
        ],
    )
    inv = adapter.scan(_make_source(tmp_path))
    assert inv.warnings == ()
    assert [(c.record, c.raw_path, c.account, c.disposition) for c in inv.candidates] == [
        ("", p1, "Checking ...1234", "eligible"),
        ("", p2, "Checking ...1234", "eligible"),
    ]


def test_saved_under_another_account_no_path_is_reference_and_review_needed(tmp_path: Path) -> None:
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        DOC_HEADERS,
        [
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Joint Statement",
                "PDF Full Path": "",
                "Processing Status": "Completed",
                "Notes": "the same statement as one saved under another account 2025-01.pdf; Saved under another account",
            },
            {
                "Document Date": "2025-02-28",
                "Category": "Statements",
                "Document Title": "Low Confidence",
                "PDF Full Path": str(tmp_path / "2025-02.pdf"),
                "Processing Status": "Review Needed",
                "Notes": "Low classification confidence",
            },
        ],
    )
    inv = adapter.scan(_make_source(tmp_path))
    assert inv.warnings == ()
    assert [(c.disposition, c.reason) for c in inv.candidates] == [
        ("reference", "saved_under_another_account_no_path"),
        ("review", "manual_review"),
    ]


def test_contradictory_account_status_progress_companions_and_unindexed(tmp_path: Path) -> None:
    p_acct_conflict = str(tmp_path / "acct-conflict.pdf")
    p_acct_comp = str(tmp_path / "acct-conflict-extra.pdf")
    p_missing_acct = str(tmp_path / "missing-acct.pdf")
    p_shared_acct = str(tmp_path / "shared-acct.pdf")
    p_status_conflict = str(tmp_path / "status-conflict.pdf")
    p_status_comp = str(tmp_path / "status-conflict-extra.pdf")
    p_failed_csv = str(tmp_path / "failed-csv.pdf")
    p_failed_comp = str(tmp_path / "failed-csv-extra.pdf")
    p_ambig = str(tmp_path / "ambig.pdf")
    p_unidx_bad = str(tmp_path / "unidx-bad.pdf")
    p_unidx_no_acct = str(tmp_path / "unidx-no-acct.pdf")
    p_unidx_clash = str(tmp_path / "unidx-clash.pdf")

    headers = ACCOUNT_DOC_HEADERS + ["Document Key"]
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        headers,
        [
            # 1. CSV Account disagrees with progress.json account -> review, account="", no eligible companion
            {
                "Account": "Checking ...1111",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Acct Conflict",
                "PDF Full Path": p_acct_conflict,
                "Processing Status": "Completed",
                "Document Key": "k-acct",
            },
            # 2. Empty Account value on account_document schema -> review, missing_account
            {
                "Account": "",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Missing Acct",
                "PDF Full Path": p_missing_acct,
                "Processing Status": "Completed",
                "Document Key": "k-no-acct",
            },
            # 3. Same path claimed by two accounts -> review, conflicting_account, account=""
            {
                "Account": "Checking ...1111",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Shared A",
                "PDF Full Path": p_shared_acct,
                "Processing Status": "Completed",
                "Document Key": "k-shared",
            },
            {
                "Account": "Savings ...2222",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Shared B",
                "PDF Full Path": p_shared_acct,
                "Processing Status": "Completed",
                "Document Key": "k-shared",
            },
            # 4. CSV Completed but progress says Failed -> review, no eligible companion
            {
                "Account": "Checking ...1111",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Status Conflict",
                "PDF Full Path": p_status_conflict,
                "Processing Status": "Completed",
                "Document Key": "k-status",
            },
            # 5. CSV Failed but progress says Completed with companion -> companion NOT eligible
            {
                "Account": "Checking ...1111",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Failed CSV",
                "PDF Full Path": p_failed_csv,
                "Processing Status": "Failed",
                "Document Key": "k-failed-csv",
            },
            # 6. Ambiguous progress match (two progress records point to same path) -> review
            {
                "Account": "Checking ...1111",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Ambiguous Progress",
                "PDF Full Path": p_ambig,
                "Processing Status": "Completed",
                "Document Key": "",
            },
            # 7. CSV row claiming path that unindexed progress also claims under different key/account
            {
                "Account": "Checking ...1111",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Unindexed Clash",
                "PDF Full Path": p_unidx_clash,
                "Processing Status": "Completed",
                "Document Key": "k-csv-owner",
            },
        ],
    )

    progress_data: dict[str, Any] = {
        "k-acct": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Savings ...9999",
            "pdf_path": p_acct_conflict,
            "additional_files": [p_acct_comp],
        },
        "k-status": {
            "state": "Failed",
            "downloaded_ok": False,
            "account": "Checking ...1111",
            "pdf_path": p_status_conflict,
            "additional_files": [p_status_comp],
        },
        "k-failed-csv": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": p_failed_csv,
            "additional_files": [p_failed_comp],
        },
        "k-ambig-1": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": p_ambig,
        },
        "k-ambig-2": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Savings ...2222",
            "pdf_path": p_ambig,
        },
        # Unindexed contradictory state vs downloaded_ok
        "k-unidx-bad": {
            "state": "Failed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": p_unidx_bad,
        },
        # Unindexed missing account on account_document schema
        "k-unidx-no-acct": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "",
            "pdf_path": p_unidx_no_acct,
        },
        # Unindexed record clashing with CSV key & account on p_unidx_clash
        "k-unidx-other-owner": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Savings ...2222",
            "pdf_path": p_unidx_clash,
        },
    }
    (tmp_path / "progress.json").write_text(json.dumps(progress_data), encoding="utf-8")

    inv = adapter.scan(_make_source(tmp_path))
    # None of these contradictory/ambiguous candidates or their companions may be eligible!
    eligible = [c for c in inv.candidates if c.disposition == "eligible"]
    assert eligible == [], f"Unexpected eligible candidates: {eligible}"

    # Verify no wrong account routing on conflicting_account candidates
    acct_conflicts = [c for c in inv.candidates if c.reason == "conflicting_account"]
    assert acct_conflicts
    assert all(c.account == "" for c in acct_conflicts)


def test_stable_record_and_component_keys_across_reordering_and_replacement(tmp_path: Path) -> None:
    v1 = str(tmp_path / "stmt-v1.pdf")
    v2 = str(tmp_path / "stmt-v2.pdf")
    v3 = str(tmp_path / "stmt-v3.pdf")
    headers = DOC_HEADERS + ["Document Key"]
    row_v1 = {
        "Document Date": "2025-01-31",
        "Category": "Statements",
        "Document Title": "Jan",
        "PDF Full Path": v1,
        "Processing Status": "Completed",
        "Document Key": "k-stable",
    }
    row_v2 = {
        "Document Date": "2025-01-31",
        "Category": "Statements",
        "Document Title": "Jan",
        "PDF Full Path": v2,
        "Processing Status": "PDF Verified",
        "Document Key": "k-stable",
    }
    row_v3 = {
        "Document Date": "2025-01-31",
        "Category": "Statements",
        "Document Title": "Jan",
        "PDF Full Path": v3,
        "Processing Status": "Completed",
        "Document Key": "k-stable",
    }

    # Order A: [v1, v2]
    _write_csv(tmp_path / "Bank Document Index.csv", headers, [row_v1, row_v2])
    inv_a = adapter.scan(_make_source(tmp_path))
    map_a = {c.raw_path: (c.record, c.component) for c in inv_a.candidates}
    assert set(map_a) == {v1, v2}
    assert all(not comp.startswith("primary#") for _, comp in map_a.values())

    # Order B: [v2, v1] -> identical (record, component) for both!
    _write_csv(tmp_path / "Bank Document Index.csv", headers, [row_v2, row_v1])
    inv_b = adapter.scan(_make_source(tmp_path))
    map_b = {c.raw_path: (c.record, c.component) for c in inv_b.candidates}
    assert map_b == map_a

    # Replacement: replace v1 with v3 -> v2 keeps exact same (record, component)!
    _write_csv(tmp_path / "Bank Document Index.csv", headers, [row_v3, row_v2])
    inv_c = adapter.scan(_make_source(tmp_path))
    map_c = {c.raw_path: (c.record, c.component) for c in inv_c.candidates}
    assert map_c[v2] == map_a[v2]
    assert map_c[v3] == map_a[v1]
    assert map_c[v3][0] == "key:k-stable"


def test_explicit_csv_key_conflicting_with_different_progress_owner_on_same_path(tmp_path: Path) -> None:
    p_shared = str(tmp_path / "same-doc.pdf")
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        DOC_HEADERS + ["Document Key"],
        [
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Doc A",
                "PDF Full Path": p_shared,
                "Processing Status": "Completed",
                "Document Key": "csv-owner-key",
            }
        ],
    )
    (tmp_path / "progress.json").write_text(
        json.dumps(
            {
                "different-progress-owner": {
                    "state": "Completed",
                    "downloaded_ok": True,
                    "pdf_path": p_shared,
                }
            }
        ),
        encoding="utf-8",
    )
    inv = adapter.scan(_make_source(tmp_path))
    assert [c for c in inv.candidates if c.disposition == "eligible"] == []
    assert "conflicting_index_rows" in inv.warnings


def _minimal_pdf_bytes(label: str) -> bytes:
    body = f"BT /F1 12 Tf 72 720 Td ({label}) Tj ET".encode("ascii")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>\nendobj\n",
        (
            f"4 0 obj\n<< /Length {len(body)} >>\nstream\n".encode("ascii")
            + body
            + b"\nendstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_ambiguous_key_vs_path_progress_holds_both_and_companions_while_unrelated_continue(
    tmp_path: Path,
) -> None:
    p1 = str(tmp_path / "p1.pdf")
    p1_comp = str(tmp_path / "p1-extra.pdf")
    p2 = str(tmp_path / "p2.pdf")
    p2_comp = str(tmp_path / "p2-extra.pdf")
    p3 = str(tmp_path / "p3.pdf")
    p3_comp = str(tmp_path / "p3-extra.pdf")
    p4 = str(tmp_path / "p4.pdf")
    pm1 = str(tmp_path / "pm1.pdf")
    pm1_comp = str(tmp_path / "pm1-extra.pdf")
    pm2 = str(tmp_path / "pm2.pdf")
    pm2_comp = str(tmp_path / "pm2-extra.pdf")

    headers = DOC_HEADERS + ["Document Key"]
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        headers,
        [
            # Earlier clean-looking CSV row for P1 -> must be demoted once later row makes P1 ambiguous
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "P1 Clean Row",
                "PDF Full Path": p1,
                "Processing Status": "Completed",
                "Document Key": document_key_digest("k-p1"),
            },
            # Conflicting CSV row: Document Key -> P1, PDF Full Path -> P2
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "P1 Key On P2 Path",
                "PDF Full Path": p2,
                "Processing Status": "Completed",
                "Document Key": document_key_digest("k-p1"),
            },
            # Manual-review CSV row with Document Key -> PM1, PDF Full Path -> PM2
            {
                "Document Date": "2025-02-28",
                "Category": "Statements",
                "Document Title": "Manual Review Cross",
                "PDF Full Path": pm2,
                "Processing Status": "Needs Manual Review",
                "Document Key": document_key_digest("k-pm1"),
            },
            # Unrelated clean CSV row -> must continue as eligible
            {
                "Document Date": "2025-03-31",
                "Category": "Statements",
                "Document Title": "Unrelated Clean",
                "PDF Full Path": p3,
                "Processing Status": "Completed",
                "Document Key": document_key_digest("k-p3"),
            },
        ],
    )
    progress_data: dict[str, Any] = {
        "k-p1": {
            "state": "Completed",
            "downloaded_ok": True,
            "pdf_path": p1,
            "additional_files": [p1_comp],
        },
        "k-p2": {
            "state": "Completed",
            "downloaded_ok": True,
            "pdf_path": p2,
            "additional_files": [p2_comp],
        },
        "k-pm1": {
            "state": "Completed",
            "downloaded_ok": True,
            "pdf_path": pm1,
            "additional_files": [pm1_comp],
        },
        "k-pm2": {
            "state": "Completed",
            "downloaded_ok": True,
            "pdf_path": pm2,
            "additional_files": [pm2_comp],
        },
        "k-p3": {
            "state": "Completed",
            "downloaded_ok": True,
            "pdf_path": p3,
            "additional_files": [p3_comp],
        },
        "k-p4": {
            "state": "Completed",
            "downloaded_ok": True,
            "pdf_path": p4,
        },
    }
    (tmp_path / "progress.json").write_text(json.dumps(progress_data), encoding="utf-8")

    inv = adapter.scan(_make_source(tmp_path))
    assert "ambiguous_progress_match" in inv.warnings

    eligible_paths = {c.raw_path for c in inv.candidates if c.disposition == "eligible"}
    assert eligible_paths == {p3, p3_comp, p4}

    ambiguous_paths = {p1, p1_comp, p2, p2_comp, pm1, pm1_comp, pm2, pm2_comp}
    held = [c for c in inv.candidates if c.raw_path in ambiguous_paths]
    assert {c.raw_path for c in held} == ambiguous_paths
    assert all(c.disposition == "review" for c in held)


def test_by_path_by_digest_and_waiting_collisions_hold_all_related_companions(
    tmp_path: Path,
) -> None:
    shared_path = str(tmp_path / "shared-prog.pdf")
    path1_comp = str(tmp_path / "path1-comp.pdf")
    path2_comp = str(tmp_path / "path2-comp.pdf")
    dig1 = str(tmp_path / "dig1.pdf")
    dig1_comp = str(tmp_path / "dig1-comp.pdf")
    dig2 = str(tmp_path / "dig2.pdf")
    dig2_comp = str(tmp_path / "dig2-comp.pdf")
    wait1 = str(tmp_path / "wait1.pdf")
    wait1_comp = str(tmp_path / "wait1-comp.pdf")
    wait2 = str(tmp_path / "wait2.pdf")
    wait2_comp = str(tmp_path / "wait2-comp.pdf")
    wait_acct = str(tmp_path / "wait-acct.pdf")
    wait_acct_comp = str(tmp_path / "wait-acct-comp.pdf")
    clean_pdf = str(tmp_path / "clean.pdf")

    headers = ACCOUNT_DOC_HEADERS + ["Document Key"]
    _write_csv(
        tmp_path / "Bank Document Index.csv",
        headers,
        [
            {
                "Account": "Checking ...1111",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Clean Doc",
                "PDF Full Path": clean_pdf,
                "Processing Status": "Completed",
                "Document Key": document_key_digest("k-clean"),
            }
        ],
    )
    progress_data: dict[str, Any] = {
        "k-path-1": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": shared_path,
            "additional_files": [path1_comp],
        },
        "k-path-2": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": shared_path,
            "additional_files": [path2_comp],
        },
        "k-dig-1": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "document_id": "dup-provider-doc-id",
            "pdf_path": dig1,
            "additional_files": [dig1_comp],
        },
        "k-dig-2": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "document_id": "dup-provider-doc-id",
            "pdf_path": dig2,
            "additional_files": [dig2_comp],
        },
        "k-wait-1": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": wait1,
            "additional_files": [wait1_comp],
        },
        "k-wait-2": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": wait2,
            "additional_files": [wait2_comp],
        },
        "k-wait-acct": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": wait_acct,
            "additional_files": [wait_acct_comp],
        },
        "k-clean": {
            "state": "Completed",
            "downloaded_ok": True,
            "account": "Checking ...1111",
            "pdf_path": clean_pdf,
        },
    }
    (tmp_path / "progress.json").write_text(json.dumps(progress_data), encoding="utf-8")
    (tmp_path / "Bank Document Index (rows waiting).json").write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "id": "w1",
                        "row": {
                            "Account": "Checking ...1111",
                            "Document Date": "2025-02-28",
                            "Category": "Statements",
                            "Document Title": "Waiting Cross",
                            "PDF Full Path": wait2,
                            "Processing Status": "Completed",
                            "Document Key": document_key_digest("k-wait-1"),
                        },
                    },
                    {
                        "id": "w2",
                        "row": {
                            "Account": "Savings ...9999",
                            "Document Date": "2025-03-31",
                            "Category": "Statements",
                            "Document Title": "Waiting Account Clash",
                            "PDF Full Path": wait_acct,
                            "Processing Status": "Completed",
                            "Document Key": document_key_digest("k-wait-acct"),
                        },
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    inv = adapter.scan(_make_source(tmp_path))
    assert "ambiguous_progress_match" in inv.warnings
    assert "conflicting_progress_account" in inv.warnings

    eligible_paths = {c.raw_path for c in inv.candidates if c.disposition == "eligible"}
    assert eligible_paths == {clean_pdf}

    held_paths = {
        shared_path,
        path1_comp,
        path2_comp,
        dig1,
        dig1_comp,
        dig2,
        dig2_comp,
        wait1,
        wait1_comp,
        wait2,
        wait2_comp,
        wait_acct,
        wait_acct_comp,
    }
    non_waiting_held = [
        c for c in inv.candidates if c.raw_path in held_paths and c.component != "waiting"
    ]
    assert {c.raw_path for c in non_waiting_held} == held_paths
    assert all(c.disposition == "review" for c in non_waiting_held)
    acct_held = [c for c in non_waiting_held if c.raw_path in {wait_acct, wait_acct_comp}]
    assert all(c.reason == "conflicting_account" and c.account == "" for c in acct_held)


def test_progress_only_pre_document_key_and_indexed_csv_share_exact_record_component_and_delivery_identity(
    tmp_path: Path,
) -> None:
    from statement_fetch.archives.acquisition import acquire, key as assoc_key, source_key

    primary_pdf = tmp_path / "2025-01-statement.pdf"
    comp_pdf = tmp_path / "2025-01-statement-extra.pdf"
    primary_pdf.write_bytes(_minimal_pdf_bytes("primary-2025-01"))
    comp_pdf.write_bytes(_minimal_pdf_bytes("companion-2025-01"))

    prog_key = "synth:checking-1234:2025-01:statement"
    expected_digest = document_key_digest(prog_key)
    expected_record = f"key:{expected_digest}"

    progress_data: dict[str, Any] = {
        prog_key: {
            "state": "PDF Verified",
            "downloaded_ok": True,
            "account": "Checking ...1234",
            "pdf_path": str(primary_pdf),
            "additional_files": [str(comp_pdf)],
        }
    }
    (tmp_path / "progress.json").write_text(json.dumps(progress_data), encoding="utf-8")

    source = _make_source(tmp_path)
    sid = source_key(source)
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir()

    def _identities(inv: Any) -> dict[str, tuple[str, str, str, str, str, str]]:
        out: dict[str, tuple[str, str, str, str, str, str]] = {}
        for cand in inv.candidates:
            assert cand.disposition == "eligible"
            with acquire(source, cand, snap_dir) as snap:
                delivery_id = assoc_key(
                    "archive-v1",
                    "actor-1",
                    "financial",
                    source.provider,
                    sid,
                    snap.record_id,
                    snap.component_id,
                    snap.account_ref,
                    snap.digest,
                )
                out[cand.raw_path] = (
                    cand.record,
                    cand.component,
                    snap.record_id,
                    snap.component_id,
                    snap.version,
                    delivery_id,
                )
        return out

    # 1. Progress-only (index CSV has header only, no rows yet)
    _write_csv(source.index, ACCOUNT_DOC_HEADERS, [])
    inv_prog_only = adapter.scan(source)
    ids_prog_only = _identities(inv_prog_only)
    assert set(ids_prog_only) == {str(primary_pdf), str(comp_pdf)}
    assert ids_prog_only[str(primary_pdf)][0] == expected_record
    assert ids_prog_only[str(primary_pdf)][1] == "primary"
    assert ids_prog_only[str(comp_pdf)][0] == expected_record

    # 2. Pre-Document Key CSV (row present without Document Key column, progress.json present)
    _write_csv(
        source.index,
        ACCOUNT_DOC_HEADERS,
        [
            {
                "Account": "Checking ...1234",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Jan Statement",
                "PDF Full Path": str(primary_pdf),
                "Processing Status": "PDF Verified",
            }
        ],
    )
    inv_pre_dk = adapter.scan(source)
    ids_pre_dk = _identities(inv_pre_dk)
    assert ids_pre_dk == ids_prog_only

    # 3. Actual CSV with Document Key = document_key_digest(prog.key)
    _write_csv(
        source.index,
        ACCOUNT_DOC_HEADERS + ["Document Key"],
        [
            {
                "Account": "Checking ...1234",
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Jan Statement",
                "PDF Full Path": str(primary_pdf),
                "Processing Status": "PDF Verified",
                "Document Key": expected_digest,
            }
        ],
    )
    inv_indexed = adapter.scan(source)
    ids_indexed = _identities(inv_indexed)
    assert ids_indexed == ids_prog_only

    # 4. Indexed CSV after progress.json is gone -> primary keeps exact same identity
    (tmp_path / "progress.json").unlink()
    inv_csv_only = adapter.scan(source)
    ids_csv_only = _identities(inv_csv_only)
    assert ids_csv_only == {str(primary_pdf): ids_prog_only[str(primary_pdf)]}
