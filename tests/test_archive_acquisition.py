from pathlib import Path

import pytest
from pypdf import PdfWriter

from statement_fetch.archives.acquisition import acquire, source_key
from statement_fetch.archives.models import ArchiveSource, DocumentCandidate
from statement_fetch.demo import DEMO_PDF


def test_validate_snapshot_and_scope(tmp_path: Path):
    src = ArchiveSource("one", "chase", "primary", tmp_path / "index.csv", (tmp_path,))
    doc = tmp_path / "one.pdf"
    doc.write_bytes(DEMO_PDF)
    item = DocumentCandidate("opaque-row", "primary", doc.name, "synthetic-account-987")
    with acquire(src, item, tmp_path) as snap:
        doc.write_bytes(b"changed")
        assert snap.path.read_bytes() == DEMO_PDF
        assert not snap.restricted
        assert "synthetic-account-987" not in str(snap)
        ids = snap.record_id, snap.component_id, snap.digest
        assert snap.path.stat().st_mode & 0o077 == 0
    assert not snap.path.exists()
    with pytest.raises(ValueError, match="invalid_pdf"):
        with acquire(src, item, tmp_path):
            pytest.fail("invalid input published")
    doc.write_bytes(DEMO_PDF)
    doc.rename(tmp_path / "two.pdf")
    moved = DocumentCandidate("opaque-row", "primary", "two.pdf", "synthetic-account-987")
    with acquire(src, moved, tmp_path) as saved:
        assert (saved.record_id, saved.component_id, saved.digest) == ids
    for profile in ("p2", "secondary"):
        other = ArchiveSource("one", "chase", profile, src.index, src.roots)
        assert source_key(other) != source_key(src)
        with acquire(other, moved, tmp_path) as other_doc:
            assert other_doc.record_id != ids[0]


def test_restricted_and_inconsistent_facts(tmp_path: Path):
    src = ArchiveSource("one", "chase", "primary", tmp_path / "index.csv", (tmp_path,))
    pdf = tmp_path / "doc.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    writer.encrypt("synthetic")
    writer.write(pdf)
    with acquire(src, DocumentCandidate("", "primary", pdf.name), tmp_path) as snap:
        assert snap.restricted and snap.account_ref == ""
    pdf.write_bytes(DEMO_PDF)
    for fact in [DocumentCandidate("", "primary", pdf.name, size=2),
                 DocumentCandidate("", "primary", pdf.name, pages=72)]:
        with pytest.raises(ValueError, match="mismatch"):
            with acquire(src, fact, tmp_path):
                pytest.fail("contradictory evidence")
