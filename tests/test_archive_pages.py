"""Exercise full passes across independent CLI and journal lifetimes."""

from dataclasses import replace
import json
import sqlite3
from contextlib import closing

import pytest

from statement_fetch.archives.models import ArchiveSource, DocumentCandidate, Inventory
from statement_fetch.archives.reconciliation import reconcile
from statement_fetch.cli import main
from statement_fetch.demo import DEMO_PDF


def test_reopen_full_pass_with_change_and_arrival(tmp_path):
    base = tmp_path / "source"
    base.mkdir()
    root = tmp_path / "archive"
    source = ArchiveSource("one", "chase", "default", base / "index", (base,))
    items = [DocumentCandidate(str(i), "main", f"{i}.pdf") for i in range(6)]
    for item in items:
        (base / item.raw_path).write_bytes(DEMO_PDF)
    reads = []

    def reader(_):
        reads.append(1)
        return Inventory(len(items), tuple(items))

    def page():
        return reconcile(source, reader, root, local=True, full=True, limit=2)

    assert page().counts["remaining"] == 4
    assert page().counts["remaining"] == 2
    assert len(reads) == 1
    for item in items:
        (base / item.raw_path).write_bytes(DEMO_PDF.replace(b"%PDF-1.4", b"%PDF-1.5"))
    items.append(replace(items[0], record="arrival"))
    result = page()
    assert result.reasons["work_limit"]
    assert len(reads) == 2
    while result.counts["remaining"]:
        result = page()
    assert len(reads) == 3
    assert not result.reasons
    assert len(list(root.glob("*/*.pdf"))) == 11


def test_offline_resume_preserves_failure_until_rechecked(tmp_path, capsys):
    base = tmp_path / "source"
    base.mkdir()
    root = tmp_path / "archive"
    source = ArchiveSource("one", "chase", "default", base / "index", (base,))
    (base / "x.pdf").write_bytes(DEMO_PDF)
    items = tuple(DocumentCandidate(str(i), "main", "x.pdf") for i in range(3))
    reconcile(source, lambda _: Inventory(3, items), root, local=True)

    def call(*args, code=4):
        assert main(["paperpull", *args, "--archive", str(root), "--json"]) == code
        return json.loads(capsys.readouterr().out)

    first = sorted(root.glob("*/*.pdf"))[0]
    first.write_bytes(b"broken")
    assert call("verify", "--limit", "1")["reasons"]["archive_integrity"] == 1
    assert call("verify", "--limit", "1")["counts"]["remaining"] == 1
    assert call("verify", "--limit", "1")["reasons"]["archive_integrity"] == 1
    assert call("status")["schema_version"] == 2
    first.write_bytes(DEMO_PDF)
    assert call("verify", "--limit", "3", code=0)["counts"]["verified"] == 3
    assert call("status", code=0)["sources"][0]["provider"] == "chase"


def test_interrupted_page_advances_only_completed_items(tmp_path):
    from statement_fetch.archives.pages import advance
    from statement_fetch.archives.journal import Journal
    from statement_fetch.archives.reconciliation import Report

    seen = []

    def perform(data):
        if len(seen) == 1 and not interrupted:
            raise KeyboardInterrupt
        seen.append(data)

    interrupted = False

    def inventory():
        return {str(i): ("stamp", str(i)) for i in range(3)}

    root = tmp_path / "root"
    with Journal(root) as j, pytest.raises(KeyboardInterrupt):
        advance(j.db, "sid", "local", "policy", 10, inventory, perform, Report())
    interrupted = True
    with Journal(root) as j:
        advance(j.db, "sid", "local", "policy", 10, inventory, perform, Report())
    assert seen == ["0", "1", "2"]
    with closing(sqlite3.connect(root / "archive.sqlite3")) as db:
        assert db.execute("select remaining from verification_runs").fetchone() == (0,)


def test_policy_change_replaces_an_inflight_inventory(tmp_path):
    from statement_fetch.archives.journal import Journal
    from statement_fetch.archives.pages import advance
    from statement_fetch.archives.reconciliation import Report

    seen = []
    passes = []

    def inventory():
        passes.append(1)
        return {str(i): ("stamp", str(i)) for i in range(6)}

    for policy in ["old", "new", "new", "new"]:
        with Journal(tmp_path / "root") as j:
            out = Report()
            advance(j.db, "scope", "local", policy, 2, inventory, seen.append, out)
    assert not out.reasons
    assert len(passes) == 3
    assert seen == list("01012345")


def test_ten_thousand_item_pass_enumerates_only_at_boundaries(tmp_path):
    from statement_fetch.archives.journal import Journal
    from statement_fetch.archives.pages import advance
    from statement_fetch.archives.reconciliation import Report

    manifest = {f"{n:05d}": ("original", str(n)) for n in range(10000)}
    enumerations = []
    checked = []

    def inventory():
        enumerations.append(len(manifest))
        return manifest

    for page in range(101):
        if page == 50:
            manifest["00000"] = ("changed", "replacement")
            manifest["10000"] = ("new", "arrival")
        with Journal(tmp_path / "private") as j:
            # Exercise process reopen semantics without a hardware flush for every synthetic item.
            j.db.execute("PRAGMA synchronous=OFF")
            out = Report()
            advance(
                j.db,
                "source",
                "upstream",
                "policy",
                100,
                inventory,
                checked.append,
                out,
            )
            if page < 100:
                assert out.reasons["work_limit"]
            else:
                assert not out.reasons
    assert enumerations == [10000, 10001, 10001]
    assert checked == [str(n) for n in range(10000)] + ["replacement", "arrival"]


def test_full_pass_retires_absent_failures_only_after_complete_inventory(tmp_path):
    base = tmp_path / "source"
    base.mkdir()
    root = tmp_path / "archive"
    source = ArchiveSource("one", "chase", "default", base / "index", (base,))
    item = DocumentCandidate("one", "main", "missing.pdf")

    def check(inventory):
        return reconcile(source, lambda _: inventory, root, local=True, full=True)

    assert check(Inventory(1, (item,))).reasons["missing_file"]
    assert check(Inventory(1, (), ("inconsistent_source_scan",))).reasons["missing_file"]
    (base / "fixed.pdf").write_bytes(DEMO_PDF)
    assert not check(Inventory(1, (replace(item, raw_path="fixed.pdf"),))).reasons


def test_scope_change_does_not_reuse_partial_scan_observations(tmp_path):
    base = tmp_path / "source"
    base.mkdir()
    root = tmp_path / "archive"
    source = ArchiveSource("one", "chase", "default", base / "old.csv", (base,))
    (base / "x.pdf").write_bytes(DEMO_PDF)
    items = tuple(DocumentCandidate(str(i), "main", "x.pdf") for i in range(2))
    first = reconcile(source, lambda _: Inventory(2, items), root, local=True, full=True, limit=1)
    assert first.counts["new"] == 1 and first.counts["remaining"] == 1
    moved = replace(source, index=base / "new.csv")
    last = reconcile(moved, lambda _: Inventory(0, ()), root, local=True, full=True)
    assert not last.reasons
    assert last.counts["removed"] == 1
