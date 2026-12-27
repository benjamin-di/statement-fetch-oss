from pathlib import Path

import pytest

from statement_fetch.archives.acquisition import acquire
from statement_fetch.archives.journal import Journal
from statement_fetch.archives.models import ArchiveSource, DocumentCandidate
from statement_fetch.demo import DEMO_PDF


def test_publish_and_recover_without_overwriting(tmp_path: Path):
    source = ArchiveSource("p", "chase", "primary", tmp_path / "x.csv", (tmp_path,))
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(DEMO_PDF)
    root = tmp_path / "state"
    item = DocumentCandidate("row", "part", pdf.name)
    with Journal(root) as j, j.lock(source) as folder:
        with pytest.raises(ValueError, match="busy"):
            with j.lock(source):
                pytest.fail("concurrent writer")
        with acquire(source, item, folder) as snap:
            record = j.retain(source, snap, local=True, destination="remote", scan=1)
            version = snap.version
            assert j.payload(record) == DEMO_PDF
            path = j.location(record)
            assert path.stat().st_mode & 0o077 == 0
        assert j.pending(source, "different") == []
    with Journal(root) as j, j.lock(source):
        pending, = j.pending(source, "remote")
        assert pending["version"] == version
        j.acknowledge(pending, "remote", "created")
        assert path.exists() and not j.pending(source, "remote")
        path.write_bytes(b"changed")
        with acquire(source, item, path.parent) as snap, pytest.raises(ValueError, match="integrity"):
            j.retain(source, snap, local=True, destination="remote", scan=2)
        assert path.read_bytes() == b"changed"


def test_remote_snapshot_survives_restart_then_releases(tmp_path: Path):
    source = ArchiveSource("p", "chase", "primary", tmp_path / "x.csv", (tmp_path,))
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(DEMO_PDF)
    root = tmp_path / "state"
    with Journal(root) as j, j.lock(source) as folder:
        with acquire(source, DocumentCandidate("row", "part", pdf.name), folder) as snap:
            j.retain(source, snap, local=False, destination="remote", scan=1)
        pdf.unlink()
    with Journal(root) as j, j.lock(source):
        row, = j.pending(source, "remote")
        assert j.payload(row) == DEMO_PDF
        j.acknowledge(row, "remote", "linked")
        assert not j.location(row).exists()
