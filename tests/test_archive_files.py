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


@pytest.mark.parametrize("change", ["none", "path", "handle", "identity", "mtime"])
def test_windows_path_and_handle_timestamps(tmp_path, monkeypatch, change):
    """Windows path and handle metadata can expose different ctime values."""
    from types import SimpleNamespace

    from statement_fetch.archives import files

    path = tmp_path / "stable"
    path.write_bytes(b"abc")
    calls = {"path": 0, "handle": 0}

    def observed(info, api):
        calls[api] += 1
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_dev=info.st_dev,
            st_ino=info.st_ino + int(change == "identity" and api == "handle"),
            st_size=info.st_size,
            st_mtime_ns=info.st_mtime_ns + int(change == "mtime" and api == "handle"),
            st_ctime_ns=(1 if api == "path" else 2) + int(change == api and calls[api] > 1),
        )

    class Windows:
        name = "nt"

        def fstat(self, fd):
            return observed(os.fstat(fd), "handle")

        def __getattr__(self, key):
            return getattr(os, key)

    monkeypatch.setattr(files, "os", Windows())
    monkeypatch.setattr(files, "_plain_stat", lambda p: observed(p.lstat(), "path"))
    if change == "none":
        assert read_file(path, (tmp_path,), 3) == b"abc"
    else:
        with pytest.raises(ValueError, match="source_changed"):
            read_file(path, (tmp_path,), 3)
