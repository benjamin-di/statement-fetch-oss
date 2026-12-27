"""Run one trusted external app, then reconcile its archive under the same lock."""

from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path
from typing import Any

from ..archives.acquisition import key
from ..archives.delivery import Destination
from ..archives.journal import exclusive_lock, private_directory
from ..archives.models import ArchiveSource
from ..archives.reconciliation import Report, check_root, reconcile
from .adapter import scan
from .launch import plan
from .supervisor import execute

_REQUIRED = ("failed", "manual_review", "validation_failures", "new_files")
_OPTIONAL = ("stopped", "wrong_document", "list_not_read", "part", "rows_waiting")


class _Result:
    """Drain potentially sensitive stdout, retaining only this run's completion counts."""

    def __init__(self) -> None:
        self.mark = secrets.token_hex(16)
        self.counts: dict[str, int] | None = None

    def drain(self, fd: int) -> None:
        prefix = f"PAPERPULL_RUN_RESULT {self.mark} ".encode()
        seen = False
        with os.fdopen(fd, "rb") as stream:
            while line := stream.readline(4096):
                if not line.endswith(b"\n"):
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(4096)
                    continue
                if not line.startswith(prefix):
                    continue
                if seen:
                    self.counts = None
                    continue
                seen = True
                try:
                    record = json.loads(line[len(prefix) :])
                except (ValueError, RecursionError):
                    continue
                if not isinstance(record, dict) or not all(
                    k in record for k in _REQUIRED
                ):
                    continue
                values = {k: record.get(k, 0) for k in _REQUIRED + _OPTIONAL}
                if all(type(v) is int and 0 <= v <= 2**31 - 1 for v in values.values()):
                    self.counts = values


def _collect(
    argv: tuple[str, ...], app: Path, timeout: int, info: dict[str, Any]
) -> str | None:
    result = _Result()
    read, write = os.pipe()
    reader = threading.Thread(target=result.drain, args=(read,), daemon=True)
    reader.start()
    try:
        try:
            rc = execute(argv, app, timeout, stdout=write, mark=result.mark)
        finally:
            os.close(write)
            reader.join(timeout=2)
    except TimeoutError:
        info["status"] = "timed_out"
        return "provider_timeout"
    except KeyboardInterrupt:
        info["status"] = "cancelled"
        return "cancelled"
    except OSError:
        info["status"] = "launch_failed"
        raise
    info["exit_code"] = rc
    if rc in (130, -2):
        info["status"] = "cancelled"
        return "cancelled"
    if rc:
        info["status"] = "failed"
        return "provider_sign_in_required" if rc in (3, 7) else "provider_failed"
    if reader.is_alive() or result.counts is None:
        info["status"] = "unconfirmed"
        return "provider_result_missing"
    info["counts"] = result.counts
    if any(v for k, v in result.counts.items() if k != "new_files"):
        info["status"] = "partial"
        return "provider_partial"
    info["status"] = "completed"
    return None


def run_external(
    source: ArchiveSource,
    state: Path,
    mode: str,
    timeout: int,
    dry_run: bool,
    local: bool,
    destination: Destination | None,
    limit: int,
    info: dict[str, Any],
) -> Report:
    root = os.environ.get("STATEMENT_FETCH_PAPERPULL_HOME")
    if not root:
        raise ValueError("installation_required")
    argv, app = plan(source, Path(root), mode)
    if dry_run:
        info["status"] = "planned"
        return Report()
    if not local and not destination and not (state / "archive.sqlite3").is_file():
        raise ValueError("destination_required")
    # Separate journals can point at the same output. Serialize producers for
    # the whole scan without putting locks in PaperPull's own directories.
    locks = Path.home() / ".local" / "state" / "statement-fetch" / "paperpull-runs"
    check_root(locks, source)
    private_directory(locks)
    output_id = key("output", os.path.normcase(str(source.index.parent.resolve())))
    with exclusive_lock(locks / (output_id + ".lock")):
        return reconcile(
            source,
            scan,
            state,
            local=local,
            destination=destination,
            limit=limit,
            before_scan=lambda: _collect(argv, app, timeout, info),
        )
