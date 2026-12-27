from dataclasses import replace
from pathlib import Path

import pytest

from statement_fetch.archives import reconciliation as rec
from statement_fetch.archives.delivery import Destination
from statement_fetch.archives.journal import Journal
from statement_fetch.archives.models import ArchiveSource, DocumentCandidate, Inventory
from statement_fetch.demo import DEMO_PDF


def setup(root: Path):
    upstream = root / "in"
    upstream.mkdir()
    pdf = upstream / "private.pdf"
    pdf.write_bytes(DEMO_PDF)
    source = ArchiveSource(
        "one", "chase", "default", upstream / "index.csv", (upstream,)
    )
    return source, pdf, DocumentCandidate("key", "primary", pdf.name)


def test_moves_replacements_recovery_and_tamper(tmp_path):
    source, pdf, item = setup(tmp_path)
    root = tmp_path / "out"

    def run(*items):
        return rec.reconcile(
            source, lambda _: Inventory(len(items), items), root, local=True
        )

    assert run(item).counts["new"] == 1
    assert run(item).counts["reused"] == 1
    pdf = pdf.rename(pdf.with_name("moved.pdf"))
    item = replace(item, raw_path=pdf.name)
    assert run(item).counts["moved"] == 1
    pdf.write_bytes(DEMO_PDF.replace(b"%PDF-1.4", b"%PDF-1.5"))
    assert run(item).counts["replacements"] == 1
    assert run(item, replace(item, record="distinct")).counts["new"] == 1
    assert len(list(root.glob("*/*.pdf"))) == 3
    for doc in root.glob("*/*.pdf"):
        if doc.read_bytes() != DEMO_PDF:
            doc.unlink()
    assert run(item).counts["recovered"] == 1
    (path,) = [p for p in root.glob("*/*.pdf") if p.read_bytes() != DEMO_PDF]
    path.write_bytes(b"tamper")
    assert "archive_integrity" in rec.inspect(root, verify=True).reasons
    assert path.read_bytes() == b"tamper"
    pdf.unlink()
    assert run(item).reasons["missing_file"]
    assert run().counts["removed"] >= 1
    assert path.exists()


def test_retry_after_lost_ack_and_missing_index(tmp_path, monkeypatch):
    source, pdf, item = setup(tmp_path)
    root = tmp_path / "out"
    dest = Destination("https://example.invalid", "test", "financial", "t" * 64)
    seen = []

    def send(target, provider, row, data):
        assert target == dest and data == DEMO_PDF
        seen.append(row["version"])
        if len(seen) == 1:
            raise ValueError("destination_unavailable")
        return "already_accepted"

    monkeypatch.setattr(rec, "send", send)

    def scan(_):
        if not pdf.exists():
            raise ValueError("index_not_found")
        return Inventory(1, (item,))

    assert (
        rec.reconcile(source, scan, root, destination=dest).counts["pending_delivery"]
        == 1
    )
    pdf.unlink()
    with pytest.raises(ValueError, match="destination_changed"):
        rec.reconcile(source, scan, root, destination=replace(dest, actor="other"))
    result = rec.reconcile(source, scan, root, destination=dest)
    assert result.counts["already_accepted"] == 1 and result.reasons["index_not_found"]
    assert len(seen) == 2 and seen[0] == seen[1]
    assert not list(root.glob("*/*.pdf"))


def test_limit_and_receipt_rebuild(tmp_path):
    source, pdf, item = setup(tmp_path)
    root = tmp_path / "out"

    def scan(_):
        return Inventory(3, tuple(replace(item, record=str(i)) for i in range(3)))

    for _ in range(3):
        assert rec.reconcile(source, scan, root, local=True, limit=1).counts["new"] == 1
    assert rec.inspect(root, verify=True).counts["verified"] == 3
    (root / "archive.sqlite3").unlink()
    with Journal(root) as journal, journal.lock(source):
        assert rec.rebuild(journal, source) == 3
    assert rec.inspect(root, verify=True).counts["verified"] == 3
    assert rec.reconcile(source, scan, root, local=True).counts["new"] == 0


def test_preview_never_touches_journal_or_upstream(tmp_path):
    source, pdf, item = setup(tmp_path)
    root = tmp_path / "out"
    report = rec.reconcile(source, lambda _: Inventory(1, (item,)), root, dry_run=True)
    assert report.counts["eligible"] == 1 and not root.exists()
    assert list(pdf.parent.iterdir()) == [pdf]
    with pytest.raises(ValueError, match="overlap"):
        rec.reconcile(
            source, lambda _: Inventory(0, ()), pdf.parent / "out", local=True
        )
    assert not (pdf.parent / "out").exists()


def test_interrupted_publication_preserves_the_only_snapshot(tmp_path, monkeypatch):
    from statement_fetch.archives import journal

    source, pdf, item = setup(tmp_path)
    root = tmp_path / "out"
    dest = Destination("https://example.invalid", "test", "financial", "t" * 64)

    def interrupted(*args):
        raise OSError("temporary failure")

    with monkeypatch.context() as patch:
        patch.setattr(journal, "publish_exclusive_file", interrupted)
        report = rec.reconcile(
            source, lambda _: Inventory(1, (item,)), root, destination=dest
        )
        assert report.counts["pending_delivery"] == 1
    pdf.unlink()
    with Journal(root) as j, j.lock(source):
        (row,) = j.pending(source, dest.id)
        assert j.payload(row) == DEMO_PDF


def test_limit_allows_progress_after_bad_candidates(tmp_path):
    source, pdf, item = setup(tmp_path)
    bad = pdf.with_name("malformed.pdf")
    bad.write_bytes(b"bad")

    def reader(_):
        return Inventory(2, (replace(item, raw_path=bad.name), item))

    first = rec.reconcile(source, reader, tmp_path / "out", local=True, limit=1)
    assert first.reasons["invalid_pdf"] and first.reasons["work_limit"]
    assert (
        rec.reconcile(source, reader, tmp_path / "out", local=True, limit=1).counts[
            "new"
        ]
        == 1
    )


def test_reconcile_restores_both_saved_destinations_and_reuses_pending(
    tmp_path, monkeypatch
):
    source, pdf, item = setup(tmp_path)
    root = tmp_path / "out"
    dest = Destination("https://example.invalid", "test", "financial", "x" * 64)

    def reader(_):
        return Inventory(1, (item,))

    monkeypatch.setattr(Destination, "from_env", lambda: dest)
    acknowledged = []

    def send(target, provider, row, data):
        assert target == dest
        acknowledged.append(row["version"])
        if len(acknowledged) == 1:
            raise ValueError("destination_unavailable")
        return "created"

    monkeypatch.setattr(rec, "send", send)
    assert (
        rec.reconcile(source, reader, root, local=True, destination=dest).counts[
            "pending_delivery"
        ]
        == 1
    )
    result = rec.reconcile(source, reader, root, local=True)
    assert result.counts["accepted"] == 1 and result.counts["reused"] == 1
    pdf.write_bytes(DEMO_PDF.replace(b"%PDF-1.4", b"%PDF-1.5"))
    result = rec.reconcile(source, reader, root, destination=dest)
    assert result.counts["accepted"] == 1
    assert rec.inspect(root, verify=True).counts["verified"] == 2
    assert len(list(root.glob("*/*.pdf"))) == 2


def test_pending_snapshot_does_not_consume_new_work_limit(tmp_path, monkeypatch):
    source, _, item = setup(tmp_path)
    dest = Destination("https://example.invalid", "test", "financial", "x" * 64)
    root = tmp_path / "state"

    def offline(*args):
        raise ValueError("destination_unavailable")

    monkeypatch.setattr(rec, "send", offline)
    rec.reconcile(source, lambda _: Inventory(1, (item,)), root, destination=dest)
    second = replace(item, record="other")
    result = rec.reconcile(
        source, lambda _: Inventory(2, (second, item)), root, destination=dest, limit=1
    )
    assert result.counts["reused"] == 1
    assert result.counts["pending_delivery"] == 2
    assert result.counts["new"] == 1
