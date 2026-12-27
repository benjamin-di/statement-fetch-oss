"""Run one trusted external app, then reconcile its archive under the same lock."""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
import threading
from pathlib import Path
from typing import Any

from .._staging import open_private_exclusive
from ..archives.files import read_file
from ..archives.acquisition import key, source_key
from ..archives.delivery import Destination
from ..archives.journal import exclusive_lock, private_directory
from ..archives.models import ArchiveSource
from ..archives.reconciliation import Report, check_root, reconcile
from .adapter import scan
from .launch import Launch, prepare_launch
from .qualification import require_execution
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


def _resources(paths: tuple[Path, ...], port: int) -> dict[str, list[str]]:
    exact = {key("port", str(port))} if port else set()
    ancestors: set[str] = set()
    for path in paths:
        canonical = path.resolve()
        exact.add(key("path", os.path.normcase(str(canonical))))
        ancestors.update(
            key("path", os.path.normcase(str(p))) for p in canonical.parents
        )
    return {"exact": sorted(exact), "ancestors": sorted(ancestors)}


def _claim(locks: Path, resources: dict[str, list[str]]) -> None:
    # The short registry lock serializes check-and-register. A live process
    # holds its own lease through collection AND reconciliation. A crashed
    # process leaves an unlocked lease, so the next opener can clean up.
    for folder in locks.glob("run-*"):
        if not re.fullmatch("run-[0-9a-f]{32}", folder.name):
            continue
        private_directory(folder)
        try:
            with exclusive_lock(folder / "lease"):
                pass
        except ValueError as exc:
            if str(exc) != "source_busy":
                raise
            try:
                other = json.loads(
                    read_file(folder / "resources", (locks,), 1024 * 1024)
                )
                if set(resources["exact"]).intersection(
                    other["exact"] + other["ancestors"]
                ) or set(resources["ancestors"]).intersection(other["exact"]):
                    raise ValueError("source_busy")
            except (TypeError, KeyError, json.JSONDecodeError, RecursionError):
                raise ValueError("invalid_run_registry") from None
            continue
        for path in folder.iterdir():
            if path.name in ("lease", "resources") or re.fullmatch(
                r"config(?:\.[a-zA-Z0-9._-]+)?\.json", path.name
            ):
                path.unlink(missing_ok=True)
        folder.rmdir()


@contextmanager
def _snapshot(locks: Path, launch: Launch) -> Iterator[tuple[str, ...]]:
    resources = _resources(launch.paths, launch.port)
    private_directory(locks)
    with ExitStack() as stack:
        with exclusive_lock(locks / "registry.lock"):
            _claim(locks, resources)
            folder = locks / ("run-" + secrets.token_hex(16))
            folder.mkdir(mode=0o700)
            stack.enter_context(exclusive_lock(folder / "lease"))
            with open_private_exclusive(folder / "resources") as out:
                out.write(json.dumps(resources).encode())
        config = folder / Path(launch.argv[-1]).name
        try:
            with open_private_exclusive(config) as out:
                out.write(launch.config)
            yield (*launch.argv[:-1], str(config))
        finally:
            config.unlink(missing_ok=True)


def _scope(
    state: Path, source: ArchiveSource, local: bool, upload: bool
) -> dict[str, Any]:
    info = dict(local=local, upload=upload, pending=0)
    db = state.absolute() / "archive.sqlite3"
    if not db.exists():
        return info
    if db.is_symlink() or not db.is_file() or db.stat().st_nlink != 1:
        raise ValueError("unsafe_state_file")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (1, 2):
            raise ValueError("unknown_journal_version")
        sid = source_key(source)
        saved = conn.execute(
            "SELECT local,destination,provider FROM "
            + ("sources" if version == 1 else "archive_sources")
            + " WHERE sid=?",
            (sid,),
        ).fetchone()
        if saved:
            if saved[2] != source.provider:
                raise ValueError("source_provider_changed")
            info.update(local=bool(local or saved[0]), upload=bool(upload or saved[1]))
            info["pending"] = conn.execute(
                """SELECT count(*) FROM deliveries JOIN versions USING(version)
                WHERE sid=? AND status='pending'""",
                (sid,),
            ).fetchone()[0]
    return info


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
    *,
    budget: int | None = None,
    upload: bool = False,
) -> Report:
    root = os.environ.get("STATEMENT_FETCH_PAPERPULL_HOME")
    if not root:
        raise ValueError("installation_required")
    launch = prepare_launch(source, Path(root), mode, budget)
    require_execution(Path(root), source.provider)
    scope = _scope(state, source, local, upload or destination is not None)
    info.update(
        budget=launch.budget,
        unit="orders" if source.provider == "amazon" else "documents",
        archive_limit=limit,
        includes_existing=True,
        destinations=scope,
        process="not_started",
        listing="unknown",
        remaining=None,
        reconciliation="not_started",
        delivery="not_started",
    )
    locks = Path.home() / ".local" / "state" / "statement-fetch" / "paperpull-runs"
    for protected in (locks, state):
        check_root(protected, source)
        target = protected.resolve()
        if any(
            target.is_relative_to(p) or p.is_relative_to(target) for p in launch.paths
        ):
            raise ValueError("state_source_overlap")
    if dry_run:
        info["status"] = "planned"
        return Report()
    if not scope["local"] and not scope["upload"]:
        raise ValueError("destination_required")
    with _snapshot(locks, launch) as argv:

        def collect() -> str | None:
            issue = _collect(argv, launch.app, timeout, info)
            info["process"] = (
                "succeeded" if info.get("exit_code") == 0 else info["status"]
            )
            counts = info.get("counts", {})
            if counts.get("list_not_read") or counts.get("part"):
                info["listing"] = "incomplete"
            # PaperPull 0.82's successful marker cannot distinguish the last
            # bounded batch from a full batch with more records still waiting.
            if not issue:
                info["status"] = "batch_completed"
            return issue

        report = reconcile(
            source,
            scan,
            state,
            local=local,
            destination=destination,
            limit=limit,
            before_scan=collect,
        )
        info["reconciliation"] = report.reconciliation
        info["delivery"] = report.delivery
        return report
