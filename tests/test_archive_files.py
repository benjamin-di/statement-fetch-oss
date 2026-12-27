import os
from pathlib import Path

import pytest

from statement_fetch.archives.files import read_file, resolve_file
from statement_fetch.archives.models import ArchiveSource


def test_relocated_pdf_paths_are_component_scoped(tmp_path: Path):
    root = tmp_path / "mounted"
    root.mkdir()
    doc = root / "a b.pdf"
    doc.write_bytes(b"example")
    src = ArchiveSource("a", "chase", "primary", root / "index.csv", (root,),
                        ((r"C:\Docs", root), ("/data/docs", root)))
    for raw in [r"c:\DOCS\a b.pdf", "/data/docs/a b.pdf", "a b.pdf", str(doc)]:
        path = resolve_file(src, raw)
        assert path == doc
        assert read_file(path, src.roots, 7) == b"example"
    for raw in [r"C:\Docs2\a.pdf", "../a.pdf", r"\\bad\docs\a.pdf", "Logs/a.pdf",
                "Manual Review/a.pdf", "a.pdf:stream", "/data/docs/../private.pdf"]:
        with pytest.raises(ValueError):
            resolve_file(src, raw)
    with pytest.raises(ValueError):
        read_file(doc, src.roots, 6)


def test_no_link_or_nonregular_reads(tmp_path: Path):
    root = tmp_path / "ok"
    root.mkdir()
    outside = tmp_path / "private"
    outside.write_bytes(b"private")
    with pytest.raises(ValueError):
        read_file(outside, (root,), 80)
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    (root / "alias").symlink_to(outside)
    for path in (root / "alias", root / "link" / "private", root):
        with pytest.raises((OSError, ValueError)):
            read_file(path, (root,), 80)
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "fifo")
        with pytest.raises((OSError, ValueError)):
            read_file(root / "fifo", (root,), 80)


def test_detect_source_replaced_during_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / "file"
    source.write_bytes(b"one")
    read = os.read

    def replace(fd, size):
        data = read(fd, size)
        if data:
            (tmp_path / "tmp").write_bytes(b"two")
            os.replace(tmp_path / "tmp", source)
        return data

    monkeypatch.setattr(os, "read", replace)
    with pytest.raises(ValueError):
        read_file(source, (tmp_path,), 99)
