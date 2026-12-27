"""Independent sources of custody evidence, including journal loss."""

import hashlib
import json
import sqlite3
from contextlib import closing

from statement_fetch.archives.acquisition import Snapshot, key, source_key
from statement_fetch.archives.journal import Journal
from statement_fetch.archives.models import ArchiveSource
from statement_fetch.archives.receipts import export
from statement_fetch.cli import main
from statement_fetch.demo import DEMO_PDF


def populate(root, batches):
    source = ArchiveSource("a", "chase", "default", root.parent / "offline.csv", ())
    sid = source_key(source)
    with Journal(root) as j, j.lock(source) as folder:
        j.db.execute(
            "INSERT INTO archive_sources VALUES(?,?,'',1)", (sid, source.provider)
        )
        for batch, size in enumerate(batches):
            for n in range(size):
                record = key(sid, str(batch), str(n))
                path = folder / (".snapshot-" + record[:32] + ".pdf")
                path.write_bytes(DEMO_PDF)
                j.retain(
                    source,
                    Snapshot(
                        path,
                        record,
                        key(record, "primary"),
                        "",
                        hashlib.sha256(DEMO_PDF).hexdigest(),
                        len(DEMO_PDF),
                        False,
                    ),
                    local=True,
                    destination="",
                    scan=1,
                )
            export(j, sid)
    return folder


def run(root, capsys, *flags, expected=4):
    code = main(["paperpull", "verify", "--archive", str(root), "--json", *flags])
    data = json.loads(capsys.readouterr().out)
    assert code == expected, data
    return data


def test_independent_batches_and_orphans(tmp_path, capsys):
    root = tmp_path / "archive"
    folder = populate(root, [100, 100])
    a, b = folder.glob("receipts-*.json")
    db = root / "archive.sqlite3"
    db.unlink()
    b.write_bytes(b"{")
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    dry = run(root, capsys, "--rebuild", "--dry-run")
    assert dry["counts"]["recoverable"] == 100
    assert dry["counts"]["physical_pdfs"] == 200
    assert dry["reasons"]["orphan_pdf"] == 100
    assert dry["reasons"]["receipt_integrity"] == 1
    assert before == {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    result = run(root, capsys, "--rebuild")
    assert result["counts"]["rebuilt"] == 100
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("select count(*) from identities").fetchone()[0] == 100
        assert conn.execute("select count(*) from deliveries").fetchone()[0] == 0
    b.unlink()
    assert run(root, capsys, "--rebuild")["reasons"]["orphan_pdf"] == 100
    assert run(root, capsys)["reasons"]["orphan_pdf"] == 100
    assert a.is_file()


def test_missing_receipts_and_untracked_source(tmp_path, capsys):
    root = tmp_path / "archive"
    folder = populate(root, [1])
    next(folder.glob("receipts-*.json")).unlink()
    other = root / ("b" * 64)
    other.mkdir()
    (other / "unidentified.pdf").write_bytes(DEMO_PDF)
    result = run(root, capsys)
    assert result["reasons"]["receipt_missing"] == 1
    assert result["reasons"]["orphan_pdf"] == 1
    assert result["reasons"]["untracked_source"] == 1
    (root / "archive.sqlite3").unlink()
    result = run(root, capsys, "--rebuild", "--dry-run")
    assert result["reasons"]["orphan_pdf"] == 2
    assert not (root / "archive.sqlite3").exists()


def test_interrupted_conflict_preserves_evidence(tmp_path, capsys):
    root = tmp_path / "archive"
    folder = populate(root, [1])
    pdf = next(folder.glob("*.pdf"))
    tmp = folder / (".snapshot-" + "f" * 32 + ".pdf")
    pdf.rename(tmp)
    pdf.write_bytes(b"corrupt")
    with Journal(root) as j, j.db:
        j.db.execute("update versions set staged=?", (tmp.name,))
    result = run(root, capsys, "--rebuild")
    assert result["reasons"]["interrupted_publication"]
    assert tmp.read_bytes() == DEMO_PDF
    assert pdf.read_bytes() == b"corrupt"


def test_recovery_never_selects_between_conflicting_provider_headers(tmp_path, capsys):
    root = tmp_path / "archive"
    folder = populate(root, [1, 1])
    (root / "archive.sqlite3").unlink()
    path = next(folder.glob("receipts-*.json"))
    content = json.loads(path.read_bytes())
    content["provider"] = "schwab"
    raw = json.dumps(content).encode()
    path.unlink()
    (folder / ("receipts-" + hashlib.sha256(raw).hexdigest() + ".json")).write_bytes(
        raw
    )
    for slug in ("chase", "schwab"):
        result = run(root, capsys, "--rebuild", "--provider", slug)
        assert result["reasons"]["receipt_provider_mismatch"]
        assert not (root / "archive.sqlite3").exists()


def test_dry_run_and_verification_check_all_frozen_fields(tmp_path, capsys):
    import shutil

    root = tmp_path / "archive"
    populate(root, [1])
    for i, statement in enumerate(
        [
            "UPDATE identities SET wire_version=1",
            "UPDATE identities SET evidence='label'",
            "UPDATE identities SET legacy='{}'",
            "UPDATE metadata SET strong=0",
            "UPDATE metadata SET display_name='other'",
            "UPDATE versions SET policy='unverified'",
            "DELETE FROM identities",
            "DELETE FROM metadata",
        ]
    ):
        copy = shutil.copytree(root, tmp_path / str(i))
        with closing(sqlite3.connect(copy / "archive.sqlite3")) as conn, conn:
            conn.execute(statement)
        code = (
            "journal_entry_missing"
            if statement.startswith("DELETE")
            else "receipt_conflict"
        )
        assert run(copy, capsys, "--rebuild", "--dry-run")["reasons"][code]
        assert run(copy, capsys)["reasons"][code]
        if code == "receipt_conflict":
            assert run(copy, capsys, "--rebuild")["reasons"][code]
        else:
            run(copy, capsys, "--rebuild", expected=0)
            run(copy, capsys, expected=0)


def test_previous_direct_ack_cannot_discard_newer_local_receipt(tmp_path, capsys):
    root = tmp_path / "archive"
    folder = populate(root, [1])
    pdf = next(folder.glob("*.pdf"))
    path = next(folder.glob("receipts-*.json"))
    batch = json.loads(path.read_bytes())
    batch.pop("provider")
    batch["format"] = "archive-receipts-v1"
    for name in ("wire_version", "evidence", "legacy"):
        batch["versions"][0].pop(name)
    raw = json.dumps(batch).encode()
    path.unlink()
    (folder / ("receipts-" + hashlib.sha256(raw).hexdigest() + ".json")).write_bytes(raw)
    with closing(sqlite3.connect(root / "archive.sqlite3")) as db:
        db.executescript("""
            ALTER TABLE archive_sources RENAME TO sources;
            DROP TABLE identities;
            UPDATE versions SET local=0;
            INSERT INTO deliveries SELECT version,'remote','created',1 FROM versions;
            PRAGMA user_version=1;
        """)
    dry = run(root, capsys, "--rebuild", "--dry-run")
    assert dry["counts"]["recoverable"] == 1
    assert dry["reasons"] == {"migration_required": 1}
    assert run(root, capsys, "--rebuild", expected=0)["counts"]["rebuilt"] == 1
    assert pdf.read_bytes() == DEMO_PDF
    with Journal(root) as j:
        assert j.db.execute("SELECT local FROM versions").fetchone()[0] == 1
        assert j.db.execute("SELECT status FROM deliveries").fetchone()[0] == "created"


def test_pending_delivery_does_not_fail_local_verification(tmp_path, capsys):
    root = tmp_path / "archive"
    populate(root, [1])
    with Journal(root) as j, j.db:
        j.db.execute("INSERT INTO deliveries SELECT version,'remote','pending',1 FROM versions")
    assert run(root, capsys)["reasons"] == {"pending_delivery": 1}
    assert main(["paperpull", "status", "--archive", str(root), "--json"]) == 4
    data = json.loads(capsys.readouterr().out)
    assert "local_verification_failed" not in data["reasons"]
    assert data["sources"][0]["verification"]["local"]["last_success_unix"]


def test_restored_pending_ack_preserves_independent_custody(tmp_path):
    root = tmp_path / "archive"
    folder = populate(root, [1])
    pdf = next(folder.glob("*.pdf"))
    source = ArchiveSource("a", "chase", "default", tmp_path / "offline.csv", ())
    with Journal(root) as j, j.db:
        j.db.execute("UPDATE versions SET local=0")
        j.db.execute("INSERT INTO deliveries SELECT version,'remote','pending',1 FROM versions")
    with Journal(root) as j, j.lock(source):
        (row,) = j.pending(source, "remote")
        j.acknowledge(row, "remote", "already_accepted")
    with Journal(root) as j, j.lock(source):
        assert pdf.read_bytes() == DEMO_PDF
        assert not j.pending(source, "remote")
