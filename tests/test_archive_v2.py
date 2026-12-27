import sqlite3
from dataclasses import replace

import pytest

from statement_fetch.archives.acquisition import acquire, source_key
from statement_fetch.archives.journal import Journal
from statement_fetch.archives.models import ArchiveSource, DocumentCandidate
from statement_fetch.archives.reconciliation import inspect
from statement_fetch.demo import DEMO_PDF


def test_label_change_keeps_version_and_pending_request(tmp_path):
    source = ArchiveSource("test", "schwab", "first", tmp_path / "index", (tmp_path,))
    item = DocumentCandidate("key:stable", "primary", "doc.pdf", "original")
    (tmp_path / item.raw_path).write_bytes(DEMO_PDF)
    with Journal(tmp_path / "state") as j, j.lock(source) as folder:
        for label in ("original", "renamed"):
            with acquire(source, replace(item, account=label), folder) as snap:
                j.retain(source, snap, local=True, destination="remote", scan=1)
                if label == "original":
                    first = snap
                else:
                    assert snap.version == first.version
                    assert snap.account_ref != first.account_ref
        (pending,) = j.pending(source, "remote")
        assert pending["account_ref"] == first.account_ref
        assert pending["wire_version"] == 2
        assert pending["strong"] == 1
        assert pending["evidence"] == "label"
        renamed = replace(
            source, id="new", profile="new", persistent_id=source_key(source)
        )
        assert source_key(renamed) == source_key(source)


def test_reader_refuses_future_journal(tmp_path):
    with Journal(tmp_path / "state") as j:
        j.db.execute("PRAGMA user_version=999")
    for verify in (False, True):
        with pytest.raises(ValueError, match="unknown_journal_version"):
            inspect(tmp_path / "state", verify=verify)


def test_migration_retains_v1_pending_and_preserves_pre_upgrade_state(tmp_path):
    source = ArchiveSource("test", "schwab", "first", tmp_path / "index", (tmp_path,))
    item = DocumentCandidate("key:stable", "primary", "doc.pdf", "original")
    (tmp_path / item.raw_path).write_bytes(DEMO_PDF)
    root = tmp_path / "state"
    with Journal(root) as j, j.lock(source) as folder:
        with acquire(source, item, folder) as snap:
            j.retain(source, snap, local=False, destination="remote", scan=1)
        j.db.execute("DROP TABLE IF EXISTS identities")
        j.db.execute("ALTER TABLE archive_sources RENAME TO sources")
        j.db.execute("PRAGMA user_version=1")
    with Journal(root) as j:
        (row,) = j.pending(source, "remote")
        assert row["wire_version"] == 1 and j.payload(row) == DEMO_PDF
        assert j.db.execute("PRAGMA user_version").fetchone()[0] == 2
    with sqlite3.connect(root / "archive-v1.backup.sqlite3") as original:
        assert original.execute("PRAGMA user_version").fetchone()[0] == 1
        assert (
            original.execute("SELECT status FROM deliveries").fetchone()[0] == "pending"
        )


def test_exact_legacy_delivery_retires_only_after_matching_ack(tmp_path):
    import json
    from statement_fetch.archives.acquisition import Snapshot

    source = ArchiveSource("test", "schwab", "first", tmp_path / "index", (tmp_path,))
    item = DocumentCandidate("key:stable", "primary", "doc.pdf", "original")
    (tmp_path / item.raw_path).write_bytes(DEMO_PDF)
    with Journal(tmp_path / "state") as j, j.lock(source) as folder:
        with acquire(source, item, folder) as snap:
            proof = json.loads(snap.legacy)
            old = Snapshot(
                snap.path,
                proof["record_id"],
                proof["component_id"],
                snap.account_ref,
                snap.digest,
                snap.size,
                False,
                snap.cleanup,
            )
            saved = j.retain(source, old, local=False, destination="remote", scan=1)
            with j.db:
                j.db.execute("UPDATE identities SET wire_version=1")
        with acquire(source, item, folder) as snap:
            j.retain(source, snap, local=False, destination="remote", scan=2)
        assert j.payload(saved) == DEMO_PDF
        (current,) = j.pending(source, "remote")
        assert current["wire_version"] == 2
        j.acknowledge(current, "remote", "already_accepted")
        assert not j.pending(source, "remote")
        assert not j.location(saved).exists()
        assert not j.location(current).exists()


def test_private_source_pin_survives_configuration_rename(tmp_path):
    from statement_fetch.paperpull.discovery import DiscoveryError, load_sources

    config = tmp_path / "source.toml"

    def load(name, profile, pin=""):
        config.write_text(
            f"""[[sources]]
id="{name}"
type="paperpull"
provider="chase"
profile="{profile}"
persistent_id="{pin}"
index_root="{tmp_path.as_posix()}"
""",
            encoding="utf-8",
        )
        (source,) = load_sources(config)
        return source_key(source)

    original = load("first", "default")
    assert load("renamed", "secondary", original) == original
    with pytest.raises(DiscoveryError, match="invalid_persistent_id"):
        load("renamed", "secondary", "../other")


def test_competing_labels_on_one_identity_are_not_silently_merged(tmp_path):
    from statement_fetch.archives.models import Inventory
    from statement_fetch.archives.reconciliation import reconcile

    docs = tmp_path / "docs"
    docs.mkdir()
    source = ArchiveSource("test", "schwab", "first", docs / "index", (docs,))
    items = tuple(
        DocumentCandidate("key:shared", "primary", name + ".pdf", name)
        for name in ("one", "two")
    )
    for item in items:
        (docs / item.raw_path).write_bytes(DEMO_PDF)
    result = reconcile(
        source, lambda _: Inventory(2, items), tmp_path / "archive", local=True
    )
    assert result.reasons["ambiguous_record_scope"] == 2
    assert result.counts["new"] == 0


def test_unchanged_v1_observation_is_requalified_once(tmp_path):
    from statement_fetch.archives.acquisition import POLICY, key
    from statement_fetch.archives.files import fingerprint
    from statement_fetch.archives.models import Inventory
    from statement_fetch.archives.reconciliation import reconcile

    docs = tmp_path / "docs"
    docs.mkdir()
    source = ArchiveSource("test", "chase", "primary", docs / "index", (docs,))
    pdf = docs / "first.pdf"
    pdf.write_bytes(DEMO_PDF)
    item = DocumentCandidate("record", "primary", pdf.name)
    root = tmp_path / "archive"

    def run():
        return reconcile(source, lambda _: Inventory(1, (item,)), root, local=True)

    import json
    from statement_fetch.archives.acquisition import Snapshot

    with Journal(root) as j, j.lock(source) as folder:
        with acquire(source, item, folder) as snap:
            proof = json.loads(snap.legacy)
            old = Snapshot(
                snap.path,
                proof["record_id"],
                proof["component_id"],
                snap.account_ref,
                snap.digest,
                snap.size,
                False,
                snap.cleanup,
            )
            j.retain(source, old, local=True, destination="", scan=0)
        with j.db:
            sid = source_key(source)
            location = key("location", sid, str(pdf), "", item.record, item.component)
            hint = key("hint", fingerprint(pdf), "None", "None", POLICY)
            j.db.execute(
                "INSERT INTO observations VALUES(?,?,?,0,?)",
                (sid, location, old.version, hint),
            )
            j.db.execute("UPDATE identities SET wire_version=1")
    assert not run().reasons
    with Journal(root) as j:
        assert j.db.execute("SELECT original,current FROM legacy_links").fetchone()[
            :
        ] == (old.version, snap.version)
    assert run().counts["reused"] == 1


@pytest.mark.parametrize(
    "provider,account_id,pdf_id,expected",
    [
        ("ibkr", "U0000001", "U0000001", True),
        ("ibkr", "U0000001", "U0000002", False),
        ("ibkr", "U0000001", "U0000001\nAccount U0000002", False),
        ("ibkr", "...0001", "U0000001", False),
        ("schwab", "U0000001", "U0000001", False),
    ],
)
def test_doctor_requires_provider_and_independent_pdf_proof(
    tmp_path, provider, account_id, pdf_id, expected
):
    import csv
    import json
    from pdf_fixtures import make_pdf
    from statement_fetch.archives.acquisition import key
    from statement_fetch.archives.reconciliation import reconcile
    from statement_fetch.paperpull.adapter import scan
    from statement_fetch.paperpull.catalog import CATALOG
    from statement_fetch.paperpull.progress import document_key_digest

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(make_pdf("Activity Statement\nAccount " + pdf_id))
    src = ArchiveSource(
        "test", provider, "primary", tmp_path / CATALOG[provider].filename, (tmp_path,)
    )
    label = "Account " + account_id
    with src.index.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            "Account Holder,Document Date,Category,Document Summary,Document Title,Account,Period,PDF Filename,PDF Full Path,PDF File Size,PDF Page Count,Source URL,Classification Confidence,Downloaded At,Verified At,Processing Status,Notes,Document Key".split(
                ","
            )
        )
        writer.writerow(
            [
                "Synthetic",
                "2026-01-31",
                "Statement",
                "",
                "Activity Statement",
                label,
                "2026-01",
                pdf.name,
                pdf.name,
                pdf.stat().st_size,
                1,
                "",
                "",
                "",
                "",
                "Completed",
                "",
                document_key_digest("stable"),
            ]
        )
    (tmp_path / "progress.json").write_text(
        json.dumps(
            {
                "stable": {
                    "state": "PDF Verified",
                    "downloaded_ok": True,
                    "account": label,
                    "account_id": account_id,
                    "pdf_path": pdf.name,
                }
            }
        )
    )
    report = reconcile(src, scan, tmp_path / "unused", dry_run=True)
    assert report.counts["eligible"] == 1
    sid = source_key(src)
    selector = f"v2:{sid}:" + key("ibkr-account-v1", sid, account_id)
    assert report.selectors == ({selector} if expected else set())
    assert (
        report.counts["verified_account" if expected else "private_review_required"]
        == 1
    )
    assert account_id not in repr(report)
    if expected:
        # A path match without a Document Key is sufficient for recovery only.
        src.index.write_text(
            src.index.read_text().replace(document_key_digest("stable"), "")
        )
        by_path = reconcile(src, scan, tmp_path / "unused", dry_run=True)
        assert not by_path.selectors
        assert by_path.counts["private_review_required"] == 1
