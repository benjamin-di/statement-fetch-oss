"""Behavioral tests for immutable archive-receipts-v2 export, v1/v2 read_batch, and row restore."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from pdf_fixtures import make_pdf

from statement_fetch.archives.acquisition import POLICY, acquire, key, source_key
from statement_fetch.archives.journal import Journal
from statement_fetch.archives.models import ArchiveSource, DocumentCandidate
from statement_fetch.archives.receipts import export, read_batch, rebuild, restore

_SAFE_CODE_RE = re.compile(r"^[a-z][a-z_]{1,64}$")


def _write_batch(folder: Path, payload: dict) -> Path:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    path = folder / ("receipts-" + hashlib.sha256(raw).hexdigest() + ".json")
    path.write_bytes(raw)
    return path


def _make_v1_row(
    sid: str,
    pdf_bytes: bytes,
    *,
    record: str = "rec-1",
    component: str = "primary",
    account: str = "Checking",
    strong: int = 1,
    display_name: str = "statement.pdf",
) -> dict:
    account_ref = key("account", sid, account) if account else ""
    record_id = (
        key("record", sid, account_ref, record)
        if strong
        else key("weak", sid, account_ref, hashlib.sha256(pdf_bytes).hexdigest())
    )
    component_id = key("component", record_id, component)
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    version = key("version", component_id, digest)
    return {
        "record_id": record_id,
        "component_id": component_id,
        "account_ref": account_ref,
        "version": version,
        "digest": digest,
        "size": len(pdf_bytes),
        "restricted": 0,
        "policy": POLICY,
        "strong": strong,
        "display_name": display_name,
    }


def _make_v2_row(
    sid: str,
    pdf_bytes: bytes,
    *,
    record: str = "rec-v2",
    component: str = "primary",
    account: str = "Checking",
    strong: int = 1,
    display_name: str = "statement.pdf",
    wire_version: int = 2,
    evidence: str | None = None,
    legacy: str | None = None,
) -> dict:
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    account_ref = key("account", sid, account) if account else ""
    record_id = (
        key("record-v2", sid, record)
        if strong
        else key("weak-v2", sid, digest)
    )
    component_id = key("component", record_id, component)
    version = key("version", component_id, digest)
    if evidence is None:
        evidence = "label" if account_ref else "none"
    if legacy is None and wire_version == 2:
        old_record = (
            key("record", sid, account_ref, record)
            if strong
            else key("weak", sid, account_ref, digest)
        )
        legacy = json.dumps(
            {
                "sid": sid,
                "account_ref": account_ref,
                "record_id": old_record,
                "component_id": key("component", old_record, component),
            },
            separators=(",", ":"),
        )
    return {
        "record_id": record_id,
        "component_id": component_id,
        "account_ref": account_ref,
        "version": version,
        "digest": digest,
        "size": len(pdf_bytes),
        "restricted": 0,
        "policy": POLICY,
        "strong": strong,
        "display_name": display_name,
        "wire_version": wire_version,
        "evidence": evidence,
        "legacy": legacy,
    }


def test_export_writes_immutable_v2_batch_and_roundtrips_identities(tmp_path: Path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    source = ArchiveSource("acct", "ibkr", "primary", upstream / "index.csv", (upstream,))
    sid = source_key(source)
    state = tmp_path / "state"

    verified_pdf = make_pdf("Activity Statement\nAccount U0000001")
    label_pdf = make_pdf("Monthly Statement\nGeneral Summary")
    unlabeled_pdf = make_pdf("Generic Notice 2026")
    legacy_v1_pdf = make_pdf("Legacy V1 Statement 2025")

    (upstream / "verified.pdf").write_bytes(verified_pdf)
    (upstream / "label.pdf").write_bytes(label_pdf)
    (upstream / "unlabeled.pdf").write_bytes(unlabeled_pdf)
    (upstream / "legacy.pdf").write_bytes(legacy_v1_pdf)

    items = [
        (
            DocumentCandidate(
                "rec-verified",
                "primary",
                "verified.pdf",
                account="Account U0000001",
                reported_account_id="U0000001",
            ),
            True,
        ),
        (
            DocumentCandidate("rec-label", "primary", "label.pdf", account="Brokerage"),
            True,
        ),
        (
            DocumentCandidate("", "primary", "unlabeled.pdf", account=""),
            False,
        ),
    ]

    with Journal(state) as j, j.lock(source) as folder:
        with j.db:
            j.db.execute(
                "INSERT INTO archive_sources VALUES(?,?,'',1)", (sid, source.provider)
            )
        for cand, strong in items:
            with acquire(source, cand, folder) as snap:
                j.retain(
                    source,
                    snap,
                    local=True,
                    destination="",
                    scan=1,
                    display_name=cand.raw_path,
                    strong=strong,
                )
        # Also include a migrated v1-originated identity (wire_version=1, legacy=None).
        v1_cand = DocumentCandidate("rec-v1", "primary", "legacy.pdf", account="Old Label")
        with acquire(source, v1_cand, folder) as snap:
            j.retain(
                source,
                snap,
                local=True,
                destination="",
                scan=1,
                display_name="legacy.pdf",
                strong=True,
            )
            with j.db:
                j.db.execute(
                    "UPDATE identities SET wire_version=1, evidence='label', legacy=NULL WHERE version=?",
                    (snap.version,),
                )

        export(j, sid)
        # Second export is a no-op when all rows are already exported.
        batches = list(folder.glob("receipts-*.json"))
        assert len(batches) == 1
        export(j, sid)
        assert list(folder.glob("receipts-*.json")) == batches

        original_versions = {
            r["version"]: dict(r)
            for r in j.db.execute(
                """SELECT v.record_id, v.component_id, v.account_ref, v.version, v.digest,
                          v.size, v.restricted, v.policy, m.strong, m.display_name,
                          i.wire_version, i.evidence, i.legacy
                   FROM versions v
                   JOIN metadata m USING(version)
                   JOIN identities i USING(version)
                   WHERE v.sid=?""",
                (sid,),
            ).fetchall()
        }

    batch_path = batches[0]
    raw = batch_path.read_bytes()
    assert batch_path.name == f"receipts-{hashlib.sha256(raw).hexdigest()}.json"
    doc = json.loads(raw)
    assert doc["format"] == "archive-receipts-v2"
    assert doc["source"] == sid
    assert doc["provider"] == "ibkr"
    assert len(doc["versions"]) == 4

    # read_batch validates and normalizes without touching PDFs (isolated dir with no PDFs).
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    copied_batch = isolated / batch_path.name
    copied_batch.write_bytes(raw)
    # Works both with explicit provider and default provider=''.
    assert read_batch(copied_batch, sid) == read_batch(copied_batch, sid, "ibkr")
    normalized = read_batch(copied_batch, sid, "ibkr")
    assert len(normalized) == 4
    by_version = {row["version"]: row for row in normalized}
    assert {r["evidence"] for r in normalized} == {"verified", "label", "none"}
    assert {r["wire_version"] for r in normalized} == {1, 2}
    for ver, expected in original_versions.items():
        got = by_version[ver]
        assert got["sid"] == sid
        assert got["provider"] == "ibkr"
        for field_name, val in expected.items():
            assert got[field_name] == val

    # Drop the journal completely and rebuild from immutable v2 receipts.
    (state / "archive.sqlite3").unlink()
    with Journal(state) as j, j.lock(source):
        assert rebuild(j, source) == 4
        # Rebuilding again is idempotent.
        assert rebuild(j, source) == 0
        rebuilt_versions = {
            r["version"]: dict(r)
            for r in j.db.execute(
                """SELECT v.record_id, v.component_id, v.account_ref, v.version, v.digest,
                          v.size, v.restricted, v.policy, m.strong, m.display_name,
                          i.wire_version, i.evidence, i.legacy
                   FROM versions v
                   JOIN metadata m USING(version)
                   JOIN identities i USING(version)
                   WHERE v.sid=?""",
                (sid,),
            ).fetchall()
        }
        assert rebuilt_versions == original_versions
        assert j.db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
        assert j.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0] == 0
        assert (
            j.db.execute(
                "SELECT count(*) FROM metadata WHERE exported=1"
            ).fetchone()[0]
            == 4
        )


def test_read_batch_and_rebuild_v1_receipts_restore_wire_1_identities(tmp_path: Path):
    source = ArchiveSource("old", "chase", "default", tmp_path / "index.csv", (tmp_path,))
    sid = source_key(source)
    state = tmp_path / "state"
    pdf_labeled = make_pdf("Chase Statement Jan 2025")
    pdf_unlabeled = make_pdf("Chase Notice Feb 2025")

    row_labeled = _make_v1_row(sid, pdf_labeled, record="r1", account="Checking", strong=1)
    row_unlabeled = _make_v1_row(sid, pdf_unlabeled, record="", account="", strong=0)

    with Journal(state) as j, j.lock(source) as folder:
        batch_path = _write_batch(
            folder,
            {
                "format": "archive-receipts-v1",
                "source": sid,
                "versions": [row_labeled, row_unlabeled],
            },
        )
        # read_batch works before PDFs exist on disk (including with default provider='').
        normalized_default = read_batch(batch_path, sid)
        assert all(r["provider"] == "" for r in normalized_default)
        normalized = read_batch(batch_path, sid, source.provider)
        assert len(normalized) == 2
        by_ver = {r["version"]: r for r in normalized}
        assert by_ver[row_labeled["version"]]["wire_version"] == 1
        assert by_ver[row_labeled["version"]]["evidence"] == "label"
        assert by_ver[row_labeled["version"]]["legacy"] is None
        assert by_ver[row_unlabeled["version"]]["wire_version"] == 1
        assert by_ver[row_unlabeled["version"]]["evidence"] == "none"
        assert by_ver[row_unlabeled["version"]]["legacy"] is None

        (folder / (row_labeled["version"] + ".pdf")).write_bytes(pdf_labeled)
        (folder / (row_unlabeled["version"] + ".pdf")).write_bytes(pdf_unlabeled)
        assert rebuild(j, source) == 2

        ids = {
            r["version"]: (r["wire_version"], r["evidence"], r["legacy"])
            for r in j.db.execute("SELECT version, wire_version, evidence, legacy FROM identities")
        }
        assert ids == {
            row_labeled["version"]: (1, "label", None),
            row_unlabeled["version"]: (1, "none", None),
        }
        assert j.db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0


@pytest.mark.parametrize(
    "case,expected_code",
    [
        ("bad_filename_digest", "receipt_integrity"),
        ("malformed_json", "receipt_integrity"),
        ("unknown_format", "receipt_integrity"),
        ("source_mismatch", "receipt_source_mismatch"),
        ("provider_mismatch", "receipt_provider_mismatch"),
        ("missing_provider", "receipt_integrity"),
        ("empty_batch", "receipt_integrity"),
        ("too_many_versions", "receipt_integrity"),
        ("duplicate_version", "receipt_integrity"),
        ("bad_version_key", "receipt_integrity"),
        ("bad_policy", "receipt_integrity"),
        ("bad_wire_version", "receipt_integrity"),
        ("bool_wire_version", "receipt_integrity"),
        ("v1_verified_evidence", "receipt_integrity"),
        ("none_with_account_ref", "receipt_integrity"),
        ("verified_without_account_ref", "receipt_integrity"),
        ("v1_with_legacy", "receipt_integrity"),
        ("bad_legacy_json", "receipt_integrity"),
        ("legacy_wrong_sid", "receipt_source_mismatch"),
        ("bool_size", "receipt_integrity"),
        ("symlink_batch", "link_in_path"),
    ],
)
def test_read_batch_rejects_invalid_evidence_with_safe_codes(
    tmp_path: Path, case: str, expected_code: str
):
    sid = "a" * 64
    pdf = make_pdf(f"Synthetic case {case}")
    base_row = _make_v2_row(sid, pdf)
    payload: dict = {
        "format": "archive-receipts-v2",
        "source": sid,
        "provider": "chase",
        "versions": [dict(base_row)],
    }

    if case == "bad_filename_digest":
        raw = json.dumps(payload, separators=(",", ":")).encode()
        path = tmp_path / ("receipts-" + "0" * 64 + ".json")
        path.write_bytes(raw)
    elif case == "malformed_json":
        raw = b"{not-json"
        path = tmp_path / ("receipts-" + hashlib.sha256(raw).hexdigest() + ".json")
        path.write_bytes(raw)
    elif case == "symlink_batch":
        real = _write_batch(tmp_path, payload)
        path = tmp_path / "receipts-link.json"
        path.symlink_to(real)
    else:
        if case == "unknown_format":
            payload["format"] = "archive-receipts-v99"
        elif case == "source_mismatch":
            payload["source"] = "b" * 64
        elif case == "provider_mismatch":
            payload["provider"] = "ibkr"
        elif case == "missing_provider":
            del payload["provider"]
        elif case == "empty_batch":
            payload["versions"] = []
        elif case == "too_many_versions":
            payload["versions"] = [
                _make_v2_row(sid, make_pdf(f"doc-{i}"), record=f"r-{i}")
                for i in range(129)
            ]
        elif case == "duplicate_version":
            payload["versions"] = [dict(base_row), dict(base_row)]
        elif case == "bad_version_key":
            payload["versions"][0]["version"] = "f" * 64
        elif case == "bad_policy":
            payload["versions"][0]["policy"] = "other-policy"
        elif case == "bad_wire_version":
            payload["versions"][0]["wire_version"] = 3
        elif case == "bool_wire_version":
            payload["versions"][0]["wire_version"] = True
        elif case == "v1_verified_evidence":
            payload["versions"][0]["wire_version"] = 1
            payload["versions"][0]["evidence"] = "verified"
            payload["versions"][0]["legacy"] = None
        elif case == "none_with_account_ref":
            payload["versions"][0]["evidence"] = "none"
        elif case == "verified_without_account_ref":
            payload["versions"][0]["account_ref"] = ""
            payload["versions"][0]["evidence"] = "verified"
        elif case == "v1_with_legacy":
            payload["versions"][0]["wire_version"] = 1
        elif case == "bad_legacy_json":
            payload["versions"][0]["legacy"] = "{bad"
        elif case == "legacy_wrong_sid":
            parsed = json.loads(payload["versions"][0]["legacy"])
            parsed["sid"] = "c" * 64
            payload["versions"][0]["legacy"] = json.dumps(parsed, separators=(",", ":"))
        elif case == "bool_size":
            payload["versions"][0]["size"] = True
        path = _write_batch(tmp_path, payload)

    with pytest.raises(ValueError) as exc_info:
        read_batch(path, sid, "chase")
    code = str(exc_info.value)
    assert _SAFE_CODE_RE.fullmatch(code)
    assert code == expected_code


def test_restore_single_row_verifies_pdf_and_refuses_conflicts_without_overwriting(
    tmp_path: Path,
):
    source = ArchiveSource("main", "chase", "default", tmp_path / "index.csv", (tmp_path,))
    sid = source_key(source)
    state = tmp_path / "state"
    pdf = make_pdf("Single Row Restore Test")
    row = _make_v2_row(sid, pdf)
    row["sid"] = sid
    row["provider"] = "chase"

    with Journal(state) as j, j.lock(source) as folder:
        pdf_path = folder / (row["version"] + ".pdf")
        # Missing PDF fails without inserting anything.
        with pytest.raises(FileNotFoundError):
            restore(j, source, row)
        assert j.db.execute("SELECT count(*) FROM versions").fetchone()[0] == 0

        # Tampered bytes fail integrity check.
        pdf_path.write_bytes(b"not a real pdf" * 20)
        with pytest.raises(ValueError, match="^archive_integrity$"):
            restore(j, source, row)
        assert j.db.execute("SELECT count(*) FROM versions").fetchone()[0] == 0

        # Valid PDF restores cleanly in an independent transaction.
        pdf_path.write_bytes(pdf)
        # Mismatched restricted flag is rejected against the real PDF.
        with pytest.raises(ValueError, match="^archive_integrity$"):
            restore(j, source, dict(row, restricted=1))
        assert j.db.execute("SELECT count(*) FROM versions").fetchone()[0] == 0

        assert restore(j, source, row) == 1
        # Idempotent replay returns 0.
        assert restore(j, source, row) == 0

        # Conflicting metadata/identity for same version raises receipt_conflict and never overwrites.
        for field_name, conflicting_value in (
            ("display_name", "different.pdf"),
            ("strong", 0),
            ("evidence", "verified"),
            ("wire_version", 1),
            ("legacy", None),
        ):
            conflict = dict(row)
            conflict[field_name] = conflicting_value
            if field_name == "wire_version":
                conflict["legacy"] = None
            with pytest.raises(ValueError, match="^receipt_conflict$"):
                restore(j, source, conflict)

        saved_meta = j.db.execute(
            "SELECT display_name, strong, exported FROM metadata WHERE version=?",
            (row["version"],),
        ).fetchone()
        saved_id = j.db.execute(
            "SELECT wire_version, evidence, legacy FROM identities WHERE version=?",
            (row["version"],),
        ).fetchone()
        assert tuple(saved_meta) == (row["display_name"], row["strong"], 1)
        assert tuple(saved_id) == (row["wire_version"], row["evidence"], row["legacy"])

        # Provider mismatch against source or archive_sources is rejected.
        wrong_provider_row = dict(row, provider="ibkr")
        with pytest.raises(ValueError, match="^receipt_provider_mismatch$"):
            restore(j, source, wrong_provider_row)
        other_source = replace(source, provider="ibkr", persistent_id=sid)
        with pytest.raises(ValueError, match="^source_provider_changed$"):
            restore(j, other_source, dict(row, provider="ibkr"))

        # No remote acceptance or grants created.
        assert j.db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
        assert j.db.execute("SELECT count(*) FROM delivery_holds").fetchone()[0] == 0


def test_rebuild_with_reasons_reports_partial_failures_and_continues_per_batch_and_row(
    tmp_path: Path,
):
    source = ArchiveSource("main", "chase", "default", tmp_path / "index.csv", (tmp_path,))
    sid = source_key(source)
    state = tmp_path / "state"

    pdf_good_1 = make_pdf("Batch B Good Row 1")
    pdf_tampered = make_pdf("Batch B Tampered Row 2")
    pdf_missing = make_pdf("Batch B Missing Row 3")
    pdf_conflict = make_pdf("Batch C Conflict Row")
    pdf_good_2 = make_pdf("Batch C Good Row 2")

    row_good_1 = _make_v2_row(sid, pdf_good_1, record="good-1")
    row_tampered = _make_v2_row(sid, pdf_tampered, record="tampered-2")
    row_missing = _make_v2_row(sid, pdf_missing, record="missing-3")
    row_conflict_orig = _make_v2_row(sid, pdf_conflict, record="conflict-4", display_name="orig.pdf")
    row_conflict_bad = dict(row_conflict_orig, display_name="tampered-name.pdf")
    row_good_2 = _make_v2_row(sid, pdf_good_2, record="good-5")

    with Journal(state) as j, j.lock(source) as folder:
        # Seed pre-existing journal entry for conflict test.
        (folder / (row_conflict_orig["version"] + ".pdf")).write_bytes(pdf_conflict)
        assert restore(j, source, dict(row_conflict_orig, sid=sid, provider="chase")) == 1

        # Write PDFs for good rows and a tampered PDF for row_tampered (leave row_missing absent).
        (folder / (row_good_1["version"] + ".pdf")).write_bytes(pdf_good_1)
        (folder / (row_tampered["version"] + ".pdf")).write_bytes(b"corrupted-bytes")
        (folder / (row_good_2["version"] + ".pdf")).write_bytes(pdf_good_2)

        # Batch A: corrupt JSON with valid digest filename.
        bad_raw = b"{corrupt"
        (folder / f"receipts-{hashlib.sha256(bad_raw).hexdigest()}.json").write_bytes(bad_raw)

        # Batch B: 1 good, 1 tampered PDF, 1 missing PDF.
        _write_batch(
            folder,
            {
                "format": "archive-receipts-v2",
                "source": sid,
                "provider": "chase",
                "versions": [row_good_1, row_tampered, row_missing],
            },
        )

        # Batch C: 1 conflict against pre-existing journal row, 1 good new row.
        _write_batch(
            folder,
            {
                "format": "archive-receipts-v2",
                "source": sid,
                "provider": "chase",
                "versions": [row_conflict_bad, row_good_2],
            },
        )

        # With reasons Counter, rebuild reports partial failures and continues across batches/rows.
        reasons: Counter[str] = Counter()
        restored = rebuild(j, source, reasons=reasons)
        assert restored == 2
        assert reasons == Counter(
            {
                "receipt_integrity": 1,
                "archive_integrity": 1,
                "missing_file": 1,
                "receipt_conflict": 1,
            }
        )

        # Without reasons, rebuild raises on the first invalid batch or row.
        with pytest.raises(ValueError):
            rebuild(j, source)

        # Both good rows are committed; conflicting row kept its original display_name.
        versions = {
            r["version"]: r["display_name"]
            for r in j.db.execute(
                "SELECT v.version, m.display_name FROM versions v JOIN metadata m USING(version)"
            )
        }
        assert versions == {
            row_conflict_orig["version"]: "orig.pdf",
            row_good_1["version"]: row_good_1["display_name"],
            row_good_2["version"]: row_good_2["display_name"],
        }
        assert j.db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
