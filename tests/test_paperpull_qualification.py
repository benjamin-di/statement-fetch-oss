"""Synthetic offline behavioral qualification for all 119 implemented PaperPull catalog declarations."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

import pytest

from statement_fetch.archives.models import ArchiveSource
from statement_fetch.paperpull import adapter
from statement_fetch.paperpull.discovery import discover
from statement_fetch.paperpull.catalog import CATALOG, Provider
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

IMPLEMENTED_SLUGS: tuple[str, ...] = tuple(
    sorted(slug for slug, prov in CATALOG.items() if not prov.shell)
)
SHELL_SLUGS: tuple[str, ...] = tuple(
    sorted(slug for slug, prov in CATALOG.items() if prov.shell)
)


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]], *, bom: bool = True) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({h: row.get(h, "") for h in headers})
    encoding = "utf-8-sig" if bom else "utf-8"
    path.write_bytes(buf.getvalue().encode(encoding))


def _make_provider_source(root: Path, slug: str, prov: Provider) -> ArchiveSource:
    return ArchiveSource(
        id=f"qual-{slug}",
        provider=slug,
        profile="synthetic-offline",
        index=root / prov.filename,
        roots=(root,),
    )


def test_catalog_qualification_scope_119_implemented_6_shells_excluded() -> None:
    assert len(IMPLEMENTED_SLUGS) == 119
    assert len(SHELL_SLUGS) == 6
    assert len(IMPLEMENTED_SLUGS) + len(SHELL_SLUGS) == len(CATALOG)
    families = {CATALOG[slug].schema for slug in IMPLEMENTED_SLUGS}
    assert families == {"document", "account", "receipt"}
    assert all(CATALOG[slug].maturity == "shell" for slug in SHELL_SLUGS)


@pytest.mark.parametrize("slug", IMPLEMENTED_SLUGS)
def test_qualify_all_119_implemented_catalog_providers(slug: str, tmp_path: Path) -> None:
    prov = CATALOG[slug]
    source = _make_provider_source(tmp_path, slug, prov)
    pdf_ok = str(tmp_path / "Statements" / f"{slug}-2025-01.pdf")
    pdf_nokey = str(tmp_path / "Statements" / f"{slug}-2025-02.pdf")

    if prov.schema == "document":
        headers = DOC_HEADERS + ["Document Key"]
        key_raw = f"{slug}:2025-01:stmt-1"
        _write_csv(
            source.index,
            headers,
            [
                {
                    "Account Holder": "Synthetic Holder",
                    "Document Date": "2025-01-31",
                    "Category": "Statements",
                    "Document Summary": "Monthly statement",
                    "Document Title": "January Statement",
                    "Period": "2025-01",
                    "PDF Filename": f"{slug}-2025-01.pdf",
                    "PDF Full Path": pdf_ok,
                    "PDF File Size": "4096",
                    "PDF Page Count": "2",
                    "Processing Status": "Completed",
                    "Notes": "",
                    "Document Key": document_key_digest(key_raw),
                },
                {
                    "Account Holder": "Synthetic Holder",
                    "Document Date": "2025-02-28",
                    "Category": "Statements",
                    "Document Summary": "Historical no-key statement",
                    "Document Title": "February Statement",
                    "Period": "2025-02",
                    "PDF Filename": f"{slug}-2025-02.pdf",
                    "PDF Full Path": pdf_nokey,
                    "PDF File Size": "2048",
                    "PDF Page Count": "1",
                    "Processing Status": "PDF Verified",
                    "Notes": "",
                    "Document Key": "",
                },
                {
                    "Account Holder": "Synthetic Holder",
                    "Document Date": "2025-03-31",
                    "Category": "Statements",
                    "Document Summary": "Covered elsewhere",
                    "Document Title": "March Statement",
                    "Period": "2025-03",
                    "PDF Filename": "",
                    "PDF Full Path": "",
                    "Processing Status": "Completed",
                    "Notes": "the same statement as one saved under another account; Saved under another account",
                    "Document Key": "",
                },
            ],
        )
        assert discover(source.index)[0].provider == slug
        inv = adapter.scan(source)
        assert inv.records == 3
        assert inv.warnings == ()
        assert [(c.raw_path, c.account, c.disposition, c.reason) for c in inv.candidates] == [
            (pdf_ok, "", "eligible", ""),
            (pdf_nokey, "", "eligible", ""),
            ("", "", "reference", "saved_under_another_account_no_path"),
        ]
        assert inv.candidates[0].record == f"key:{document_key_digest(key_raw)}"
        assert inv.candidates[1].record == ""

    elif prov.schema == "account":
        headers = ACCOUNT_DOC_HEADERS + ["Document Key"]
        key_raw = f"{slug}:acct-1:2025-01"
        _write_csv(
            source.index,
            headers,
            [
                {
                    "Account Holder": "Synthetic Holder",
                    "Document Date": "2025-01-31",
                    "Category": "Statements",
                    "Document Summary": "Account statement",
                    "Document Title": "January Statement",
                    "Account": "Brokerage ...9876",
                    "Period": "2025-01",
                    "PDF Filename": f"{slug}-2025-01.pdf",
                    "PDF Full Path": pdf_ok,
                    "PDF File Size": "8192",
                    "PDF Page Count": "5",
                    "Processing Status": "PDF Verified",
                    "Notes": "",
                    "Document Key": document_key_digest(key_raw),
                },
                {
                    "Account Holder": "Synthetic Holder",
                    "Document Date": "2025-02-28",
                    "Category": "Statements",
                    "Document Summary": "Historical no-key statement",
                    "Document Title": "February Statement",
                    "Account": "Brokerage ...9876",
                    "Period": "2025-02",
                    "PDF Filename": f"{slug}-2025-02.pdf",
                    "PDF Full Path": pdf_nokey,
                    "PDF File Size": "4096",
                    "PDF Page Count": "3",
                    "Processing Status": "Completed",
                    "Notes": "",
                    "Document Key": "",
                },
            ],
        )
        assert discover(source.index)[0].provider == slug
        inv = adapter.scan(source)
        assert inv.records == 2
        assert inv.warnings == ()
        assert [(c.raw_path, c.account, c.disposition) for c in inv.candidates] == [
            (pdf_ok, "Brokerage ...9876", "eligible"),
            (pdf_nokey, "Brokerage ...9876", "eligible"),
        ]
        assert inv.candidates[0].record == f"key:{document_key_digest(key_raw)}"
        assert inv.candidates[1].record == ""

    else:
        assert prov.schema == "receipt"
        _write_csv(
            source.index,
            RECEIPT_HEADERS,
            [
                {
                    "Account Holder": "Synthetic Holder",
                    "Purchase Date": "2025-01-15",
                    "Purchase Type": "Online",
                    "Order or Receipt Number": f"{slug.upper()}-1001",
                    "Order Total": "42.50",
                    "Purchase Summary": "Synthetic order",
                    "PDF Filename": f"{slug}-2025-01.pdf",
                    "PDF Full Path": pdf_ok,
                    "Document Type": "Invoice",
                    "Receipt Status": "Downloaded",
                    "Receipt Count": "1",
                    "PDF File Size": "3072",
                    "PDF Page Count": "1",
                    "Processing Status": "Completed",
                    "Notes": "",
                },
                {
                    "Account Holder": "Synthetic Holder",
                    "Purchase Date": "2025-01-16",
                    "Purchase Type": "Online",
                    "Order or Receipt Number": f"{slug.upper()}-1002",
                    "Order Total": "19.99",
                    "Purchase Summary": "Bad receipt status",
                    "PDF Filename": f"{slug}-2025-02.pdf",
                    "PDF Full Path": pdf_nokey,
                    "Document Type": "Receipt",
                    "Receipt Status": "Validation Failed",
                    "Receipt Count": "1",
                    "PDF File Size": "1024",
                    "PDF Page Count": "1",
                    "Processing Status": "Completed",
                    "Notes": "",
                },
            ],
        )
        assert discover(source.index)[0].provider == slug
        inv = adapter.scan(source)
        assert inv.records == 2
        assert "conflicting_receipt_status" in inv.warnings
        assert [(c.record, c.raw_path, c.account, c.disposition, c.reason) for c in inv.candidates] == [
            (f"receipt:Online|{slug.upper()}-1001|2025-01-15", pdf_ok, "", "eligible", ""),
            (
                f"receipt:Online|{slug.upper()}-1002|2025-01-16",
                pdf_nokey,
                "",
                "review",
                "conflicting_receipt_status",
            ),
        ]


@pytest.mark.parametrize(
    "slug",
    [slug for slug in IMPLEMENTED_SLUGS if CATALOG[slug].schema == "account"],
)
def test_account_schema_missing_account_header_fails_closed(slug: str, tmp_path: Path) -> None:
    prov = CATALOG[slug]
    source = _make_provider_source(tmp_path, slug, prov)
    # Write a document CSV missing the required Account column for an account-schema provider.
    _write_csv(
        source.index,
        DOC_HEADERS,
        [
            {
                "Document Date": "2025-01-31",
                "Category": "Statements",
                "Document Title": "Monthly",
                "PDF Full Path": str(tmp_path / "2025-01.pdf"),
                "Processing Status": "Completed",
            }
        ],
    )
    with pytest.raises(ValueError) as exc:
        adapter.scan(source)
    assert str(exc.value) == "missing_account_header"


@pytest.mark.parametrize(
    ("receipt_status", "expected_disp"),
    [
        ("Downloaded", "eligible"),
        ("Verified", "eligible"),
        ("Validation Failed", "review"),
        ("Wrong document", "review"),
        ("Capture failed", "review"),
        ("Canceled", "review"),
        ("No printable receipt available", "review"),
        ("No receipt link on the row", "review"),
        ("No longer listed", "review"),
        ("Purchase record, Apple refused the receipt", "review"),
        ("", "review"),
    ],
)
def test_receipt_status_runtime_variants(
    receipt_status: str, expected_disp: str, tmp_path: Path
) -> None:
    prov = CATALOG["amazon"]
    source = _make_provider_source(tmp_path, "amazon", prov)
    pdf_path = str(tmp_path / "r1.pdf")
    _write_csv(
        source.index,
        RECEIPT_HEADERS,
        [
            {
                "Purchase Date": "2025-04-01",
                "Purchase Type": "Online",
                "Order or Receipt Number": "AMZ-001",
                "Purchase Summary": "Item",
                "PDF Filename": "r1.pdf",
                "PDF Full Path": pdf_path,
                "Document Type": "Invoice",
                "Receipt Status": receipt_status,
                "Receipt Count": "1",
                "Processing Status": "Completed",
                "Notes": "",
            }
        ],
    )
    inv = adapter.scan(source)
    assert len(inv.candidates) == 1
    assert inv.candidates[0].disposition == expected_disp
    if expected_disp == "review":
        assert inv.candidates[0].reason == "conflicting_receipt_status"
        assert "conflicting_receipt_status" in inv.warnings


@pytest.mark.parametrize(
    ("slug", "variant"),
    [
        ("bofa", "saved_under_another_account"),
        ("chase", "waiting_sidecar_and_progress_companions"),
        ("schwab", "account_reordered_and_progress"),
        ("amazon", "receipt_split_invoices_and_waiting"),
    ],
)
def test_runtime_variants_across_three_schema_families(
    slug: str, variant: str, tmp_path: Path
) -> None:
    prov = CATALOG[slug]
    source = _make_provider_source(tmp_path, slug, prov)

    if variant == "saved_under_another_account":
        _write_csv(
            source.index,
            DOC_HEADERS,
            [
                {
                    "Document Date": "2025-05-31",
                    "Category": "Statements",
                    "Document Title": "Joint Statement",
                    "PDF Full Path": "",
                    "Processing Status": "Completed",
                    "Notes": "the same statement as one saved under another account 2025-05.pdf; Saved under another account",
                }
            ],
        )
        assert discover(source.index)[0].provider == slug
        inv = adapter.scan(source)
        assert inv.warnings == ()
        assert [(c.disposition, c.reason) for c in inv.candidates] == [
            ("reference", "saved_under_another_account_no_path")
        ]

    elif variant == "waiting_sidecar_and_progress_companions":
        p1 = str(tmp_path / "s1.pdf")
        p_extra = str(tmp_path / "s1-extra.pdf")
        p_wait = str(tmp_path / "s2-wait.pdf")
        key = "chase:stmt:1"
        _write_csv(
            source.index,
            DOC_HEADERS + ["Document Key"],
            [
                {
                    "Document Date": "2025-05-31",
                    "Category": "Statements",
                    "Document Title": "May",
                    "PDF Full Path": p1,
                    "Processing Status": "Completed",
                    "Document Key": document_key_digest(key),
                }
            ],
        )
        (tmp_path / "progress.json").write_text(
            json.dumps(
                {
                    key: {
                        "state": "Completed",
                        "downloaded_ok": True,
                        "pdf_path": p1,
                        "additional_files": [p_extra],
                    }
                }
            ),
            encoding="utf-8",
        )
        sidecar = source.index.with_name(source.index.stem + " (rows waiting).json")
        sidecar.write_text(
            json.dumps(
                {
                    "rows": [
                        {
                            "id": "w1",
                            "row": {
                                "Document Date": "2025-06-30",
                                "Category": "Statements",
                                "Document Title": "Jun",
                                "PDF Full Path": p_wait,
                                "Processing Status": "Completed",
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        assert discover(source.index)[0].provider == slug
        inv = adapter.scan(source)
        assert "waiting_rows_pending" in inv.warnings
        by_path = {c.raw_path: c for c in inv.candidates}
        assert by_path[p1].disposition == "eligible"
        assert by_path[p_extra].disposition == "eligible"
        assert by_path[p_wait].disposition == "pending"

    elif variant == "account_reordered_and_progress":
        p1 = str(tmp_path / "schwab-1.pdf")
        p_unidx = str(tmp_path / "schwab-2.pdf")
        key1 = "schwab:acct1:1"
        key2 = "schwab:acct2:2"
        _write_csv(
            source.index,
            list(reversed(ACCOUNT_DOC_HEADERS)) + ["Document Key"],
            [
                {
                    "Document Date": "2025-05-31",
                    "Category": "Statements",
                    "Document Title": "May",
                    "Account": "IRA ...1111",
                    "PDF Full Path": p1,
                    "Processing Status": "PDF Verified",
                    "Document Key": document_key_digest(key1),
                }
            ],
        )
        (tmp_path / "progress.json").write_text(
            json.dumps(
                {
                    key1: {
                        "state": "PDF Verified",
                        "downloaded_ok": True,
                        "account": "IRA ...1111",
                        "pdf_path": p1,
                    },
                    key2: {
                        "state": "Completed",
                        "downloaded_ok": True,
                        "account": "Brokerage ...2222",
                        "pdf_path": p_unidx,
                    },
                }
            ),
            encoding="utf-8",
        )
        assert discover(source.index)[0].provider == slug
        inv = adapter.scan(source)
        assert "unindexed_progress_records" in inv.warnings
        by_path = {c.raw_path: c for c in inv.candidates}
        assert by_path[p1].account == "IRA ...1111"
        assert by_path[p1].disposition == "eligible"
        assert by_path[p_unidx].account == "Brokerage ...2222"
        assert by_path[p_unidx].disposition == "eligible"

    else:
        assert variant == "receipt_split_invoices_and_waiting"
        inv1 = str(tmp_path / "amz-1.pdf")
        inv2 = str(tmp_path / "amz-2.pdf")
        inv3 = str(tmp_path / "amz-3.pdf")
        _write_csv(
            source.index,
            RECEIPT_HEADERS,
            [
                {
                    "Purchase Date": "2025-05-10",
                    "Purchase Type": "Online",
                    "Order or Receipt Number": "111-2222222-3333333",
                    "Purchase Summary": "Split shipment",
                    "PDF Filename": "amz-1.pdf",
                    "PDF Full Path": inv1,
                    "Document Type": "Invoice",
                    "Receipt Status": "Downloaded",
                    "Receipt Count": "2",
                    "Processing Status": "Completed",
                    "Notes": "",
                }
            ],
        )
        prog_a: dict[str, Any] = {
            "Online:111-2222222-3333333": {
                "state": "Completed",
                "purchase_type": "Online",
                "order_number": "111-2222222-3333333",
                "purchase_date": "2025-05-10",
                "pdf_path": inv1,
                "receipt_count": 2,
                "invoices": [
                    {"file": inv1, "part": "1 of 2", "kept": True},
                    {"file": inv2, "part": "2 of 2", "kept": True},
                ],
            }
        }
        (tmp_path / "progress.json").write_text(json.dumps(prog_a), encoding="utf-8")
        inv_a = adapter.scan(source)
        comp_a = {c.raw_path: (c.record, c.component) for c in inv_a.candidates}

        # Reorder invoices and add a third invoice: existing component keys stay identical!
        prog_b: dict[str, Any] = {
            "Online:111-2222222-3333333": {
                "state": "Completed",
                "purchase_type": "Online",
                "order_number": "111-2222222-3333333",
                "purchase_date": "2025-05-10",
                "pdf_path": inv1,
                "receipt_count": 3,
                "invoices": [
                    {"file": inv3, "part": "1 of 3", "kept": True},
                    {"file": inv2, "part": "2 of 3", "kept": True},
                    {"file": inv1, "part": "3 of 3", "kept": True},
                ],
            }
        }
        (tmp_path / "progress.json").write_text(json.dumps(prog_b), encoding="utf-8")
        inv_b = adapter.scan(source)
        comp_b = {c.raw_path: (c.record, c.component) for c in inv_b.candidates}
        assert comp_a[inv1] == comp_b[inv1]
        assert comp_a[inv2] == comp_b[inv2]
        assert inv3 in comp_b


@pytest.mark.parametrize("slug", ["chase", "schwab", "amazon"])
def test_progress_only_to_indexed_transition_preserves_key_digest_identity(
    slug: str, tmp_path: Path
) -> None:
    prov = CATALOG[slug]
    source = _make_provider_source(tmp_path, slug, prov)
    pdf_main = str(tmp_path / f"{slug}-main.pdf")
    pdf_extra = str(tmp_path / f"{slug}-extra.pdf")

    if prov.schema == "receipt":
        prog_key = f"Online:{slug.upper()}-9001"
        headers_pre = RECEIPT_HEADERS
        headers_dk = RECEIPT_HEADERS + ["Document Key"]
        prog_entry: dict[str, Any] = {
            "state": "Completed",
            "downloaded_ok": True,
            "purchase_type": "Online",
            "order_number": f"{slug.upper()}-9001",
            "purchase_date": "2025-07-01",
            "pdf_path": pdf_main,
            "additional_files": [pdf_extra],
        }
        base_row: dict[str, str] = {
            "Purchase Date": "2025-07-01",
            "Purchase Type": "Online",
            "Order or Receipt Number": f"{slug.upper()}-9001",
            "Purchase Summary": "Order",
            "PDF Filename": f"{slug}-main.pdf",
            "PDF Full Path": pdf_main,
            "Document Type": "Invoice",
            "Receipt Status": "Downloaded",
            "Receipt Count": "2",
            "Processing Status": "Completed",
            "Notes": "",
        }
    elif prov.schema == "account":
        prog_key = f"{slug}:acct-1:2025-07"
        headers_pre = ACCOUNT_DOC_HEADERS
        headers_dk = ACCOUNT_DOC_HEADERS + ["Document Key"]
        prog_entry = {
            "state": "PDF Verified",
            "downloaded_ok": True,
            "account": "Brokerage ...4321",
            "pdf_path": pdf_main,
            "additional_files": [pdf_extra],
        }
        base_row = {
            "Account": "Brokerage ...4321",
            "Document Date": "2025-07-31",
            "Category": "Statements",
            "Document Title": "July Statement",
            "PDF Full Path": pdf_main,
            "Processing Status": "PDF Verified",
        }
    else:
        prog_key = f"{slug}:2025-07:stmt-1"
        headers_pre = DOC_HEADERS
        headers_dk = DOC_HEADERS + ["Document Key"]
        prog_entry = {
            "state": "Completed",
            "downloaded_ok": True,
            "pdf_path": pdf_main,
            "additional_files": [pdf_extra],
        }
        base_row = {
            "Document Date": "2025-07-31",
            "Category": "Statements",
            "Document Title": "July Statement",
            "PDF Full Path": pdf_main,
            "Processing Status": "Completed",
        }

    digest = document_key_digest(prog_key)
    (tmp_path / "progress.json").write_text(json.dumps({prog_key: prog_entry}), encoding="utf-8")

    # 1. Progress-only
    _write_csv(source.index, headers_pre, [])
    assert discover(source.index)[0].provider == slug
    inv_prog = adapter.scan(source)
    map_prog = {c.raw_path: (c.record, c.component, c.account, c.disposition) for c in inv_prog.candidates}
    assert map_prog[pdf_main][0] == f"key:{digest}"
    assert map_prog[pdf_main][1] == "primary"
    assert map_prog[pdf_extra][0] == f"key:{digest}"

    # 2. Pre-Document Key CSV
    _write_csv(source.index, headers_pre, [base_row])
    inv_pre = adapter.scan(source)
    map_pre = {c.raw_path: (c.record, c.component, c.account, c.disposition) for c in inv_pre.candidates}
    assert map_pre == map_prog

    # 3. Indexed CSV with Document Key = document_key_digest(prog.key)
    _write_csv(source.index, headers_dk, [{**base_row, "Document Key": digest}])
    inv_dk = adapter.scan(source)
    map_dk = {c.raw_path: (c.record, c.component, c.account, c.disposition) for c in inv_dk.candidates}
    assert map_dk == map_prog


def test_recorded_evidence_matches_advertised_capabilities():
    from statement_fetch.paperpull.qualification import register
    from statement_fetch.paperpull.launch import QUALIFIED

    evidence = register()
    assert set(evidence["providers"]) == set(CATALOG)
    assert len(evidence["revision"].removeprefix("git:")) == 40
    assert len(evidence["shared"].removeprefix("sha256:")) == 64
    assert set(evidence["selectors"]) == set(QUALIFIED)
    for slug, provider in CATALOG.items():
        row = evidence["providers"][slug]
        assert len(row["implementation"].removeprefix("sha256:")) == 64 and row["schema"] == provider.schema
        assert row["archive"] == ("discovery_only" if provider.shell else "passed")
        assert row["execution"] == ("passed" if slug in QUALIFIED else "unqualified")
        if slug in QUALIFIED:
            cases = evidence["selectors"][slug]
            assert cases["all-default"] == 12
            for mode in ("pilot", "resume"):
                assert cases[f"{mode}-default"] == 5
                for n in range(1, 6):
                    assert cases[f"{mode}-{n}"] == n
