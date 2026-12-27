"""One private, local archive journal. No raw input paths or profile names in keys."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .._pdf import DEFAULT_MAX_PDF_BYTES
from .._staging import open_private_exclusive, publish_exclusive_file
from .acquisition import POLICY, Snapshot, source_key
from .files import read_file
from .models import ArchiveSource

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
  sid TEXT PRIMARY KEY, provider TEXT NOT NULL, destination TEXT NOT NULL, local INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cursors(sid TEXT PRIMARY KEY, next_item INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scans(
  id INTEGER PRIMARY KEY, sid TEXT NOT NULL, started INTEGER NOT NULL, finished INTEGER,
  complete INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS versions(
  version TEXT PRIMARY KEY, sid TEXT NOT NULL, record_id TEXT NOT NULL, component_id TEXT NOT NULL,
  account_ref TEXT NOT NULL, digest TEXT NOT NULL, size INTEGER NOT NULL, restricted INTEGER NOT NULL,
  policy TEXT NOT NULL, local INTEGER NOT NULL, first_scan INTEGER NOT NULL, staged TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS versions_source ON versions(sid,component_id);
CREATE TABLE IF NOT EXISTS observations(
  sid TEXT NOT NULL, location TEXT NOT NULL, version TEXT NOT NULL REFERENCES versions(version),
  scan INTEGER NOT NULL, hint TEXT NOT NULL, PRIMARY KEY(sid,location,version));
CREATE INDEX IF NOT EXISTS recent ON observations(sid,version,scan);
CREATE TABLE IF NOT EXISTS metadata(
  version TEXT PRIMARY KEY REFERENCES versions(version), display_name TEXT NOT NULL,
  strong INTEGER NOT NULL, exported INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS export_queue ON metadata(exported,version);
CREATE TABLE IF NOT EXISTS deliveries(
  version TEXT NOT NULL REFERENCES versions(version), destination TEXT NOT NULL, status TEXT NOT NULL,
  updated INTEGER NOT NULL, PRIMARY KEY(version,destination));
PRAGMA user_version=1;
"""


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    for part in [path, *path.parents]:
        info = part.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("unsafe_state_directory")
    if os.name != "nt" and (
        path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077
    ):
        raise ValueError("private_state_required")


def _sync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def exclusive_lock(lock: Path) -> Iterator[None]:
    """Hold a nonblocking lock in an already validated private directory."""
    if lock.is_symlink():
        raise ValueError("unsafe_lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("unsafe_lock")
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("source_busy") from None
        yield
    finally:
        os.close(fd)


class Journal:
    def __init__(self, root: Path):
        self.root = root.absolute()
        private_directory(self.root)
        db = self.root / "archive.sqlite3"
        try:
            with open_private_exclusive(db):
                pass
        except FileExistsError:
            st = db.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError("unsafe_state_file") from None
        self.db = sqlite3.connect(db, timeout=5)
        self.db.row_factory = sqlite3.Row
        try:
            if self.db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise ValueError("unknown_journal_version")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript(_SCHEMA)
        except BaseException:
            self.db.close()
            raise

    def __enter__(self) -> Journal:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.db.close()

    @contextmanager
    def lock(self, source: ArchiveSource) -> Iterator[Path]:
        sid = source_key(source)
        folder = self.root / sid
        private_directory(folder)
        lock = folder / "writer.lock"
        with exclusive_lock(lock):
            self._recover(sid)
            yield folder

    def _recover(self, sid: str) -> None:
        for row in self.db.execute(
            "SELECT * FROM versions WHERE sid=? AND staged<>''", (sid,)
        ).fetchall():
            if not re.fullmatch(r"\.snapshot-[a-f0-9]{32}\.pdf", row["staged"]):
                raise ValueError("invalid_snapshot_reference")
            tmp = self.root / sid / row["staged"]
            dest = self.location(row)
            if tmp.exists() and not dest.exists():
                self._check(tmp, row)
                publish_exclusive_file(tmp, dest)
                _sync_dir(dest.parent)
            # Never overwrite a conflicting published file. It is checked by
            # verification and before every delivery, independently of this lock.
            tmp.unlink(missing_ok=True)
            self._published(row["version"])
        # A crash between ACK and cleanup may leave a redundant temporary copy.
        for row in self.db.execute(
            """SELECT * FROM versions v WHERE sid=? AND local=0
               AND NOT EXISTS(SELECT 1 FROM deliveries d WHERE d.version=v.version AND d.status='pending')""",
            (sid,),
        ):
            self.location(row).unlink(missing_ok=True)
        for orphan in (self.root / sid).glob(".snapshot-*.pdf"):
            if re.fullmatch(r"\.snapshot-[a-f0-9]{32}\.pdf", orphan.name):
                orphan.unlink(missing_ok=True)

    def _published(self, version: str) -> None:
        with self.db:
            self.db.execute("UPDATE versions SET staged='' WHERE version=?", (version,))

    def location(self, row: sqlite3.Row) -> Path:
        if not all(re.fullmatch("[a-f0-9]{64}", row[k]) for k in ("sid", "version")):
            raise ValueError("invalid_archive_key")
        return self.root / row["sid"] / (row["version"] + ".pdf")

    def _check(self, path: Path, row: sqlite3.Row) -> bytes:
        data = read_file(path, (self.root,), DEFAULT_MAX_PDF_BYTES)
        if (
            len(data) != row["size"]
            or hashlib.sha256(data).hexdigest() != row["digest"]
        ):
            raise ValueError("archive_integrity")
        return data

    def payload(self, row: sqlite3.Row) -> bytes:
        return self._check(self.location(row), row)

    def retain(
        self,
        source: ArchiveSource,
        snap: Snapshot,
        *,
        local: bool,
        destination: str,
        scan: int,
        display_name: str = "",
        strong: bool = True,
    ) -> sqlite3.Row:
        """Commit publication intent before the rename, ACK before removing the only snapshot."""
        if not local and not destination:
            raise ValueError("destination_required")
        sid = source_key(source)
        with self.db:
            self.db.execute(
                """INSERT INTO versions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(version) DO UPDATE SET local=max(local, excluded.local),
                policy=excluded.policy, restricted=excluded.restricted, staged=excluded.staged""",
                (
                    snap.version,
                    sid,
                    snap.record_id,
                    snap.component_id,
                    snap.account_ref,
                    snap.digest,
                    snap.size,
                    int(snap.restricted),
                    POLICY,
                    int(local),
                    scan,
                    snap.path.name,
                ),
            )
            self.db.execute(
                "INSERT OR IGNORE INTO metadata VALUES(?,?,?,0)",
                (snap.version, display_name, int(strong)),
            )
            if destination:
                self.db.execute(
                    "INSERT OR IGNORE INTO deliveries VALUES(?,?,'pending',?)",
                    (snap.version, destination, time.time_ns()),
                )
        # After durable intent, recovery owns the snapshot even if publication fails.
        snap.cleanup.pop_all()
        row: sqlite3.Row = self.db.execute(
            "SELECT * FROM versions WHERE version=?", (snap.version,)
        ).fetchone()
        dest = self.location(row)
        if dest.is_symlink():
            raise ValueError("archive_integrity")
        if dest.exists():
            self.payload(row)
        elif row["local"] or self._outstanding(row):
            publish_exclusive_file(snap.path, dest)
            _sync_dir(dest.parent)
        snap.path.unlink(missing_ok=True)
        self._published(snap.version)
        return row

    def _outstanding(self, row: sqlite3.Row) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM deliveries WHERE version=? AND status='pending'",
                (row["version"],),
            ).fetchone()
        )

    def pending(self, source: ArchiveSource, destination: str) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT v.* FROM deliveries d JOIN versions v USING(version)
               WHERE v.sid=? AND d.destination=? AND d.status='pending' ORDER BY d.updated,v.rowid""",
            (source_key(source), destination),
        ).fetchall()

    def acknowledge(self, row: sqlite3.Row, destination: str, status: str) -> None:
        if status not in {
            "created",
            "linked",
            "already_accepted",
            "private_review",
            "suppressed",
        }:
            raise ValueError("invalid_acknowledgement")
        with self.db:
            result = self.db.execute(
                "UPDATE deliveries SET status=?,updated=? WHERE version=? AND destination=? AND status='pending'",
                (status, time.time_ns(), row["version"], destination),
            )
            if result.rowcount != 1:
                raise ValueError("unexpected_acknowledgement")
        if not row["local"] and not self._outstanding(row):
            self.location(row).unlink(missing_ok=True)
