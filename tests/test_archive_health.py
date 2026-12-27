"""Offline read-only archive health status tests."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from statement_fetch.archives import health
from statement_fetch.archives import reconciliation as rec
from statement_fetch.archives.acquisition import Snapshot, key, source_key
from statement_fetch.archives.delivery import Destination
from statement_fetch.archives.journal import Journal
from statement_fetch.archives.models import ArchiveSource, DocumentCandidate, Inventory
from statement_fetch.demo import DEMO_PDF


def _snapshot(folder: Path, sid: str, record: str, *, restricted: bool = False) -> Snapshot:
    record_id = key("rec", sid, record)
    component_id = key("comp", record_id, "primary")
    path = folder / f".snapshot-{record_id[:32]}.pdf"
    path.write_bytes(DEMO_PDF)
    return Snapshot(
        path=path,
        record_id=record_id,
        component_id=component_id,
        account_ref="",
        digest=hashlib.sha256(DEMO_PDF).hexdigest(),
        size=len(DEMO_PDF),
        restricted=restricted,
    )


def test_status_fences_missing_symlink_v1_and_unknown_version(tmp_path: Path):
    empty = tmp_path / "missing"
    empty.mkdir()
    with pytest.raises(ValueError, match="journal_missing"):
        health.status(empty)

    real_root = tmp_path / "real"
    source = ArchiveSource("s1", "chase", "default", tmp_path / "index.csv", (tmp_path,))
    sid = source_key(source)
    with Journal(real_root) as j, j.lock(source) as folder:
        with j.db:
            j.db.execute(
                "INSERT INTO archive_sources VALUES(?,?,?,?)", (sid, "chase", "", 1)
            )
            j.db.execute(
                "INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)",
                (sid, 1_700_000_000, 1_700_000_010, 1),
            )
        j.retain(source, _snapshot(folder, sid, "r1", restricted=True), local=True, destination="dest-v1", scan=1)

    sym_root = tmp_path / "sym"
    sym_root.mkdir()
    (sym_root / "archive.sqlite3").symlink_to(real_root / "archive.sqlite3")
    with pytest.raises(ValueError, match="journal_missing"):
        health.status(sym_root)

    # Convert to v1 schema (sources table, no delivery_holds/identities/verification tables).
    with sqlite3.connect(real_root / "archive.sqlite3") as conn:
        conn.execute("DROP TABLE delivery_holds")
        conn.execute("DROP TABLE identities")
        conn.execute("ALTER TABLE archive_sources RENAME TO sources")
        conn.execute("PRAGMA user_version=1")

    before_bytes = (real_root / "archive.sqlite3").read_bytes()
    report, entries = health.status(real_root)
    assert (real_root / "archive.sqlite3").read_bytes() == before_bytes
    assert not (real_root / "archive-v1.backup.sqlite3").exists()
    assert report.reasons["migration_required"] == 1
    assert report.reasons["pending_delivery"] == 1
    assert report.counts["sources"] == 1
    assert report.counts["versions"] == 1
    assert report.counts["restricted"] == 1
    assert report.counts["pending_delivery"] == 1
    assert "last_complete_scan_unix" not in report.counts
    assert len(entries) == 1
    assert entries[0]["source_id"] == sid
    assert entries[0]["provider"] == "chase"
    assert entries[0]["destinations"]["dest-v1"]["pending"] == 1
    assert entries[0]["destinations"]["dest-v1"]["held"] == 0

    # Unknown / future versions must fail closed.
    for bad_version in (0, 3, 999):
        with sqlite3.connect(real_root / "archive.sqlite3") as conn:
            conn.execute(f"PRAGMA user_version={bad_version}")
        with pytest.raises(ValueError, match="unknown_journal_version"):
            health.status(real_root)


def test_status_real_reconcile_offline_readonly_and_privacy(tmp_path: Path, monkeypatch):
    upstream = tmp_path / "private-mount-path"
    upstream.mkdir()
    pdf = upstream / "private-account-9999.pdf"
    pdf.write_bytes(DEMO_PDF)
    source = ArchiveSource(
        "private-alias", "schwab", "private-profile", upstream / "index.csv", (upstream,)
    )
    sid = source_key(source)
    dest = Destination("https://example.invalid", "alice", "financial", "t" * 64)
    item = DocumentCandidate("rec:1", "primary", pdf.name, "Private Checking 123456")

    monkeypatch.setattr(rec, "send", lambda *args: "created")
    root = tmp_path / "archive"
    rec_report = rec.reconcile(
        source, lambda _: Inventory(1, (item,)), root, local=True, destination=dest
    )
    assert not rec_report.reasons
    assert rec_report.counts["created"] == 1

    # Remove upstream completely to prove offline operation.
    pdf.unlink()
    upstream.rmdir()

    db_path = root / "archive.sqlite3"
    before_bytes = db_path.read_bytes()
    before_files = sorted(p.relative_to(root) for p in root.rglob("*"))

    report, entries = health.status(root)
    assert db_path.read_bytes() == before_bytes
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before_files

    assert not report.reasons
    assert report.counts["sources"] == 1
    assert report.counts["versions"] == 1
    assert report.counts["created"] == 1
    assert "last_complete_scan_unix" not in report.counts

    assert len(entries) == 1
    entry = entries[0]
    assert entry["source_id"] == sid
    assert entry["provider"] == "schwab"
    assert entry["state"] == "completed"
    assert isinstance(entry["last_attempt_unix"], int)
    assert isinstance(entry["last_success_unix"], int)
    assert entry["custody"] == {
        "local_enabled": True,
        "versions": 1,
        "local": 1,
        "restricted": 0,
        "staged": 0,
        "failures": 0,
    }
    dest_info = entry["destinations"][dest.id]
    assert dest_info["configured"] is True
    assert dest_info["pending"] == 0
    assert dest_info["held"] == 0
    assert dest_info["statuses"] == {"created": 1}
    assert dest_info["hold_reasons"] == {}
    assert isinstance(dest_info["last_activity_unix"], int)
    assert 1_000_000_000 < dest_info["last_activity_unix"] < 10_000_000_000

    # Privacy: no raw paths, filenames, profile names, or account labels in JSON or Report.
    serialized = json.dumps({"counts": dict(report.counts), "reasons": dict(report.reasons), "sources": entries})
    for secret in (
        "private-mount-path",
        "private-account-9999",
        "private-alias",
        "private-profile",
        "Private Checking",
        "123456",
        "example.invalid",
        "alice",
    ):
        assert secret not in serialized

    # Filtering by sids and provider.
    f_report, f_entries = health.status(root, sids={sid}, provider="schwab")
    assert f_report.counts["sources"] == 1 and len(f_entries) == 1
    empty_report, empty_entries = health.status(root, provider="chase")
    assert empty_report.counts["sources"] == 0 and empty_entries == []
    empty_sid_report, empty_sid_entries = health.status(root, sids={"0" * 64})
    assert empty_sid_report.counts["sources"] == 0 and empty_sid_entries == []


def test_status_no_double_counting_across_multiple_destinations(tmp_path: Path):
    root = tmp_path / "archive"
    source = ArchiveSource("multi", "ibkr", "default", tmp_path / "idx.csv", (tmp_path,))
    sid = source_key(source)
    dest_a = key("dest", "a")
    dest_b = key("dest", "b")

    with Journal(root) as j, j.lock(source) as folder:
        with j.db:
            j.db.execute(
                "INSERT INTO archive_sources VALUES(?,?,?,?)", (sid, "ibkr", dest_a, 1)
            )
            j.db.execute(
                "INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)",
                (sid, 1_700_000_100, 1_700_000_120, 1),
            )
        r1 = j.retain(source, _snapshot(folder, sid, "v1", restricted=True), local=True, destination=dest_a, scan=1)
        r2 = j.retain(source, _snapshot(folder, sid, "v2", restricted=False), local=True, destination=dest_a, scan=1)
        j.acknowledge(r1, dest_a, "created")
        with j.db:
            # Deliver both versions to a second destination as well.
            j.db.execute(
                "INSERT INTO deliveries VALUES(?,?,?,?)",
                (r1["version"], dest_b, "already_accepted", 1_700_000_200 * 1_000_000_000),
            )
            j.db.execute(
                "INSERT INTO deliveries VALUES(?,?,?,?)",
                (r2["version"], dest_b, "pending", 1_700_000_250 * 1_000_000_000),
            )
            j.db.execute(
                "INSERT INTO delivery_holds VALUES(?,?,?)",
                (r2["version"], dest_b, "delivery_conflict"),
            )

    report, entries = health.status(root)
    assert report.counts["sources"] == 1
    assert report.counts["versions"] == 2
    assert report.counts["restricted"] == 1
    assert report.counts["created"] == 1
    assert report.counts["already_accepted"] == 1
    assert report.counts["pending_delivery"] == 2
    assert report.counts["held"] == 1
    assert report.reasons["pending_delivery"] == 1
    assert report.reasons["delivery_held"] == 1

    (entry,) = entries
    assert entry["state"] == "partial"
    assert entry["custody"]["versions"] == 2
    assert entry["custody"]["restricted"] == 1
    assert entry["custody"]["local"] == 2
    assert entry["custody"]["staged"] == 0

    assert set(entry["destinations"]) == {dest_a, dest_b}
    assert entry["destinations"][dest_a]["configured"] is True
    assert entry["destinations"][dest_a]["pending"] == 1
    assert entry["destinations"][dest_a]["held"] == 0
    assert entry["destinations"][dest_a]["statuses"] == {"created": 1, "pending": 1}

    assert entry["destinations"][dest_b]["configured"] is False
    assert entry["destinations"][dest_b]["pending"] == 1
    assert entry["destinations"][dest_b]["held"] == 1
    assert entry["destinations"][dest_b]["statuses"] == {"already_accepted": 1, "pending": 1}
    assert entry["destinations"][dest_b]["hold_reasons"] == {"delivery_conflict": 1}
    assert entry["destinations"][dest_b]["last_activity_unix"] == 1_700_000_250


def test_status_per_source_timestamps_scan_states_and_staged(tmp_path: Path):
    root = tmp_path / "archive"
    src_a = ArchiveSource("a", "chase", "p1", tmp_path / "a.csv", (tmp_path,))
    src_b = ArchiveSource("b", "schwab", "p2", tmp_path / "b.csv", (tmp_path,))
    src_c = ArchiveSource("c", "ibkr", "p3", tmp_path / "c.csv", (tmp_path,))
    sid_a, sid_b, sid_c = source_key(src_a), source_key(src_b), source_key(src_c)

    with Journal(root) as j, j.lock(src_c) as folder_c:
        with j.db:
            j.db.execute("INSERT INTO archive_sources VALUES(?,?,?,?)", (sid_a, "chase", "", 1))
            j.db.execute("INSERT INTO archive_sources VALUES(?,?,?,?)", (sid_b, "schwab", "", 1))
            j.db.execute("INSERT INTO archive_sources VALUES(?,?,?,?)", (sid_c, "ibkr", "dest-empty", 1))
            # Source A: failed earlier, then completed cleanly.
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_a, 1000, 1010, 0))
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_a, 1990, 2000, 1))
            # Source B: succeeded earlier, latest scan interrupted (finished NULL).
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_b, 900, 1000, 1))
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_b, 3000, None, 0))
            # Source C: succeeded earlier, latest scan partial (finished NOT NULL, complete=0).
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_c, 1400, 1500, 1))
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_c, 2400, 2500, 0))
        row_c = j.retain(src_c, _snapshot(folder_c, sid_c, "staged-doc"), local=True, destination="", scan=1)
        with j.db:
            j.db.execute(
                "UPDATE versions SET staged=? WHERE version=?",
                (".snapshot-deadbeefdeadbeefdeadbeefdeadbeef.pdf", row_c["version"]),
            )

    report, entries = health.status(root)
    assert "last_complete_scan_unix" not in report.counts
    assert report.counts["sources"] == 3
    assert report.counts["staged"] == 1
    assert report.reasons["interrupted_scan"] == 1
    assert report.reasons["incomplete_scan"] == 1
    assert report.reasons["interrupted_publication"] == 1

    by_sid = {e["source_id"]: e for e in entries}
    assert by_sid[sid_a]["state"] == "completed"
    assert by_sid[sid_a]["last_attempt_unix"] == 1990
    assert by_sid[sid_a]["last_finished_unix"] == 2000
    assert by_sid[sid_a]["last_success_unix"] == 2000
    assert by_sid[sid_a]["reasons"] == {}

    assert by_sid[sid_b]["state"] == "interrupted"
    assert by_sid[sid_b]["last_attempt_unix"] == 3000
    assert by_sid[sid_b]["last_finished_unix"] is None
    assert by_sid[sid_b]["last_success_unix"] == 1000
    assert by_sid[sid_b]["reasons"] == {"interrupted_scan": 1}

    assert by_sid[sid_c]["state"] == "interrupted"
    assert by_sid[sid_c]["last_attempt_unix"] == 2400
    assert by_sid[sid_c]["last_finished_unix"] == 2500
    assert by_sid[sid_c]["last_success_unix"] == 1500
    assert by_sid[sid_c]["custody"]["staged"] == 1
    assert by_sid[sid_c]["destinations"]["dest-empty"] == {
        "configured": True,
        "pending": 0,
        "held": 0,
        "statuses": {},
        "hold_reasons": {},
        "last_activity_unix": None,
    }
    assert ".snapshot-deadbeef" not in json.dumps(entries)


def test_status_optional_verification_runs_and_failures(tmp_path: Path):
    root = tmp_path / "archive"
    src_ok = ArchiveSource("ok", "chase", "p1", tmp_path / "ok.csv", (tmp_path,))
    src_work = ArchiveSource("work", "schwab", "p2", tmp_path / "work.csv", (tmp_path,))
    sid_ok, sid_work = source_key(src_ok), source_key(src_work)

    with Journal(root) as j:
        with j.db:
            j.db.execute("INSERT INTO archive_sources VALUES(?,?,?,?)", (sid_ok, "chase", "", 1))
            j.db.execute("INSERT INTO archive_sources VALUES(?,?,?,?)", (sid_work, "schwab", "", 1))
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_ok, 100, 110, 1))
            j.db.execute("INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)", (sid_work, 100, 110, 1))

    # Prior v2 schema without verification tables must work cleanly.
    pre_report, pre_entries = health.status(root)
    assert not pre_report.reasons
    for entry in pre_entries:
        for kind in ("upstream", "local"):
            assert entry["verification"][kind] == {
                "state": "never_run",
                "started_unix": None,
                "finished_unix": None,
                "last_success_unix": None,
                "remaining": 0,
                "active": False,
                "failures": 0,
                "failure_reasons": {},
            }

    # Populate completed, active, interrupted, and failed states.
    with sqlite3.connect(root / "archive.sqlite3") as conn:
        conn.execute(
            "INSERT INTO verification_runs VALUES(?,?,?,?,?,?)",
            (sid_ok, "upstream", 200, 220, 220, 0),
        )
        conn.execute(
            "INSERT INTO verification_runs VALUES(?,?,?,?,?,?)",
            (sid_ok, "local", 230, 240, 240, 0),
        )
        # Active upstream verification with remaining work.
        conn.execute(
            "INSERT INTO verification_runs VALUES(?,?,?,?,?,?)",
            (sid_work, "upstream", 300, 310, 150, 5),
        )
        # Interrupted local verification with remaining work and two failures (one containing a raw path).
        conn.execute(
            "INSERT INTO verification_runs VALUES(?,?,?,?,?,?)",
            (sid_work, "local", 400, None, 160, 3),
        )
        conn.execute(
            "INSERT INTO verification_failures VALUES(?,?,?,?)",
            (sid_work, "local", "item-1", "archive_integrity"),
        )
        conn.execute(
            "INSERT INTO verification_failures VALUES(?,?,?,?)",
            (sid_work, "local", "/home/private/secret-statement.pdf", "OSError: /home/private/secret.pdf"),
        )

    report, entries = health.status(root)
    assert report.counts["verification_failures"] == 2
    assert report.counts["verification_remaining"] == 8
    assert report.counts["active_verifications"] == 2
    assert report.reasons["upstream_verification_incomplete"] == 1
    assert report.reasons["local_verification_interrupted"] == 1
    assert report.reasons["local_verification_failed"] == 2

    by_sid = {e["source_id"]: e for e in entries}
    assert by_sid[sid_ok]["state"] == "completed"
    assert by_sid[sid_ok]["reasons"] == {}
    assert by_sid[sid_ok]["verification"]["upstream"] == {
        "state": "completed",
        "started_unix": 200,
        "finished_unix": 220,
        "last_success_unix": 220,
        "remaining": 0,
        "active": False,
        "failures": 0,
        "failure_reasons": {},
    }
    assert by_sid[sid_ok]["verification"]["local"]["state"] == "completed"

    work = by_sid[sid_work]
    assert work["state"] == "interrupted"
    assert work["custody"]["failures"] == 2
    assert work["verification"]["upstream"] == {
        "state": "partial",
        "started_unix": 300,
        "finished_unix": 310,
        "last_success_unix": 150,
        "remaining": 5,
        "active": True,
        "failures": 0,
        "failure_reasons": {},
    }
    assert work["verification"]["local"] == {
        "state": "interrupted",
        "started_unix": 400,
        "finished_unix": None,
        "last_success_unix": 160,
        "remaining": 3,
        "active": True,
        "failures": 2,
        "failure_reasons": {"archive_integrity": 1, "verification_failed": 1},
    }
    raw_json = json.dumps(entries)
    assert "secret-statement.pdf" not in raw_json
    assert "/home/private" not in raw_json


def test_status_verification_failed_without_failure_rows_and_never_run_source(
    tmp_path: Path,
):
    root = tmp_path / "archive"
    src_never = ArchiveSource("never", "chase", "p1", tmp_path / "n.csv", (tmp_path,))
    src_fail = ArchiveSource("fail", "ibkr", "p2", tmp_path / "f.csv", (tmp_path,))
    sid_never, sid_fail = source_key(src_never), source_key(src_fail)

    with Journal(root) as j:
        with j.db:
            j.db.execute(
                "INSERT INTO archive_sources VALUES(?,?,?,?)", (sid_never, "chase", "", 1)
            )
            j.db.execute(
                "INSERT INTO archive_sources VALUES(?,?,?,?)", (sid_fail, "ibkr", "", 1)
            )
            j.db.execute(
                "INSERT INTO scans(sid, started, finished, complete) VALUES(?,?,?,?)",
                (sid_fail, 500, 510, 1),
            )

    with sqlite3.connect(root / "archive.sqlite3") as conn:
        # Verification finished with remaining=0, but last_success stayed older than finished.
        conn.execute(
            "INSERT INTO verification_runs VALUES(?,?,?,?,?,?)",
            (sid_fail, "upstream", 600, 620, 510, 0),
        )

    report, entries = health.status(root)
    assert report.counts["sources"] == 2
    assert report.reasons["upstream_verification_failed"] == 1
    by_sid = {e["source_id"]: e for e in entries}

    assert by_sid[sid_never]["state"] == "never_run"
    assert by_sid[sid_never]["last_attempt_unix"] is None
    assert by_sid[sid_never]["last_success_unix"] is None
    assert by_sid[sid_never]["reasons"] == {}

    assert by_sid[sid_fail]["state"] == "partial"
    assert by_sid[sid_fail]["verification"]["upstream"]["state"] == "partial"
    assert by_sid[sid_fail]["verification"]["upstream"]["active"] is False
    assert by_sid[sid_fail]["reasons"] == {"upstream_verification_failed": 1}
