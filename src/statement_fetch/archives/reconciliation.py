"""Repeatable reconciliation of one read-only source into private local state."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from .._pdf import DEFAULT_MAX_PDF_BYTES
from .acquisition import POLICY, acquire, key, source_key
from .delivery import Destination, send
from .files import fingerprint, read_file, resolve_file
from .journal import Journal
from .models import ArchiveSource, DocumentCandidate, Inventory
from .pages import Manifest, advance
from .receipts import export, rebuild

__all__ = ["Report", "inspect", "rebuild", "reconcile"]


def reason(exc: Exception) -> str:
    if isinstance(exc, FileNotFoundError):
        return "missing_file"
    if isinstance(exc, ValueError) and re.fullmatch("[a-z][a-z_]{1,64}", str(exc)):
        return str(exc)
    return "operation_failed"


@dataclass
class Report:
    counts: Counter[str] = field(default_factory=Counter)
    reasons: Counter[str] = field(default_factory=Counter)
    selectors: set[str] = field(default_factory=set)
    reconciliation: str = "not_started"
    delivery: str = "not_started"


def _inventory(
    source: ArchiveSource, reader: Callable[[ArchiveSource], Inventory], out: Report
) -> list[DocumentCandidate]:
    try:
        for attempt in range(3):
            try:
                inventory = reader(source)
                break
            except ValueError as exc:
                if reason(exc) != "inconsistent_source_scan" or attempt == 2:
                    raise
                time.sleep(0.05 * 2**attempt)
    except (ValueError, OSError) as exc:
        out.reasons[reason(exc)] += 1
        return []
    out.counts["records"] += inventory.records
    out.reasons.update(inventory.warnings)
    eligible = []
    scopes: dict[str, set[str]] = {}
    for item in inventory.candidates:
        if item.record:
            scopes.setdefault(item.record, set()).add(item.account)
    for item in inventory.candidates:
        if item.raw_path:
            out.counts["files"] += 1
        if item.disposition != "eligible":
            out.counts[item.disposition] += 1
            if item.disposition != "reference":
                out.reasons[item.reason or item.disposition] += 1
            continue
        if item.record and len(scopes[item.record]) > 1:
            out.counts["review"] += 1
            out.reasons["ambiguous_record_scope"] += 1
            continue
        eligible.append(item)
    return eligible


def _observe(
    j: Journal,
    source: ArchiveSource,
    item: DocumentCandidate,
    folder: Path,
    scan: int,
    local: bool,
    destination: str,
    full: bool,
    out: Report,
    allow_work: bool,
) -> bool:
    sid = source_key(source)
    original = resolve_file(source, item.raw_path)
    location = key(
        "location", sid, str(original), item.account, item.record, item.component
    )
    hint = key(
        "hint-v2", fingerprint(original), str(item.size), str(item.pages), POLICY
    )
    previous = j.db.execute(
        """SELECT v.*,o.hint FROM observations o JOIN versions v USING(version)
        WHERE o.sid=? AND location=? ORDER BY scan DESC LIMIT 1""",
        (sid, location),
    ).fetchone()
    delivery = None
    if previous and destination:
        delivery = j.db.execute(
            "SELECT status FROM deliveries WHERE version=? AND destination=?",
            (previous["version"], destination),
        ).fetchone()
    if (
        previous
        and not full
        and hint == previous["hint"]
        and previous["policy"] == POLICY
        and (not local or (previous["local"] and j.location(previous).is_file()))
        and (
            not destination
            or (
                delivery
                and (delivery["status"] != "pending" or j.location(previous).is_file())
            )
        )
    ):
        version = previous["version"]
        out.counts["reused"] += 1
        used = False
    else:
        if not allow_work:
            out.reasons["work_limit"] += 1
            return False
        with acquire(source, item, folder) as snap:
            if hint != key(
                "hint-v2",
                fingerprint(original),
                str(item.size),
                str(item.pages),
                POLICY,
            ):
                raise ValueError("source_changed")
            version = snap.version
            existing = j.db.execute(
                "SELECT * FROM versions WHERE version=?", (version,)
            ).fetchone()
            event = "new"
            if existing:
                if existing["local"] and not j.location(existing).exists():
                    event = "recovered"
                elif not previous or previous["version"] != version:
                    event = "moved"
                else:
                    event = "reused"
            elif (
                item.record
                and j.db.execute(
                    "SELECT 1 FROM versions WHERE sid=? AND component_id=?",
                    (sid, snap.component_id),
                ).fetchone()
            ):
                event = "replacements"
            j.retain(
                source,
                snap,
                local=local,
                destination=destination,
                scan=scan,
                display_name=original.name,
                strong=bool(item.record),
            )
            out.counts[event] += 1
            used = True
    with j.db:
        j.db.execute(
            "INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?)",
            (sid, location, version, scan, hint),
        )
    return used


def _deliver(
    j: Journal,
    source: ArchiveSource,
    dest: Destination,
    out: Report,
    limit: int,
    retry_held: bool,
) -> None:
    pending = j.pending(source, dest.id)
    for row in [r for r in pending if retry_held or not r["hold_reason"]][:limit]:
        try:
            if row["policy"] != POLICY:
                raise ValueError("revalidation_required")
            status = send(dest, source.provider, row, j.payload(row))
            j.acknowledge(row, dest.id, status)
            out.counts[status] += 1
            if status != "suppressed":
                out.counts["accepted"] += 1
        except (ValueError, OSError) as exc:
            code = reason(exc)
            out.reasons[code] += 1
            with j.db:
                if code in ("delivery_conflict", "legacy_delivery_unresolved"):
                    j.db.execute(
                        "INSERT OR REPLACE INTO delivery_holds VALUES(?,?,?)",
                        (row["version"], dest.id, code),
                    )
                j.db.execute(
                    "UPDATE deliveries SET updated=? WHERE version=? AND destination=?",
                    (time.time_ns(), row["version"], dest.id),
                )
            if code not in {
                "archive_integrity",
                "missing_file",
                "upload_size_limit",
                "delivery_conflict",
                "legacy_delivery_unresolved",
                "revalidation_required",
            }:
                break
    pending = j.pending(source, dest.id)
    out.counts["held"] = sum(bool(r["hold_reason"]) for r in pending)
    if out.counts["held"]:
        out.reasons["delivery_held"] += out.counts["held"]
    out.counts["pending_delivery"] = len(pending)
    if out.counts["pending_delivery"]:
        out.reasons["pending_delivery"] += 1


def check_root(root: Path, source: ArchiveSource) -> None:
    resolved = root.resolve()
    if any(
        resolved.is_relative_to(p.resolve()) or p.resolve().is_relative_to(resolved)
        for p in (*source.roots, source.index.parent)
    ):
        raise ValueError("state_source_overlap")


def _full_scope(source: ArchiveSource, local: bool, target: str) -> str:
    return key(
        POLICY,
        str(local),
        target,
        str(source.index),
        repr(source.roots),
        repr(source.path_maps),
    )


def _full_pass(
    j: Journal,
    source: ArchiveSource,
    reader: Callable[[ArchiveSource], Inventory],
    folder: Path,
    scan: int,
    local: bool,
    target: str,
    limit: int,
    out: Report,
) -> None:
    sid = source_key(source)
    def stamp(item: DocumentCandidate, body: str) -> str:
        try:
            hint = fingerprint(resolve_file(source, item.raw_path))
        except (OSError, ValueError) as exc:
            hint = reason(exc)
        return key(body, hint)

    def inventory() -> Manifest:
        report = Report()
        items = _inventory(source, reader, report)
        out.counts.update({k: v - out.counts[k] for k, v in report.counts.items()})
        out.reasons |= report.reasons
        manifest = {}
        for item in items:
            body = json.dumps(asdict(item), separators=(",", ":"))
            ident = key(sid, item.record, item.component, item.raw_path, item.account)
            manifest[ident] = (stamp(item, body), body)
        return manifest

    def perform(body: str) -> str:
        item = DocumentCandidate(**json.loads(body))
        before = stamp(item, body)
        _observe(j, source, item, folder, scan, local, target, True, out, True)
        return before

    advance(j.db, sid, "upstream", _full_scope(source, local, target), limit, inventory, perform, out)


def reconcile(
    source: ArchiveSource,
    reader: Callable[[ArchiveSource], Inventory],
    root: Path,
    *,
    local: bool = False,
    destination: Destination | None = None,
    limit: int = 1000,
    full: bool = False,
    dry_run: bool = False,
    resume_upload: bool = True,
    retry_held: bool = False,
    before_scan: Callable[[], str | None] | None = None,
) -> Report:
    out = Report()
    if limit < 1:
        raise ValueError("invalid_limit")
    if dry_run:
        items = _inventory(source, reader, out)
        with TemporaryDirectory() as temp:
            for item in items[:limit]:
                try:
                    with acquire(source, item, Path(temp)) as snap:
                        out.counts["eligible"] += 1
                        if snap.verified_account:
                            out.selectors.add(
                                f"v2:{source_key(source)}:{snap.account_ref}"
                            )
                            out.counts["verified_account"] += 1
                        else:
                            out.counts["private_review_required"] += 1
                            out.counts[
                                "label_only" if item.account else "no_account_proof"
                            ] += 1
                        out.counts["restricted"] += int(snap.restricted)
                except (OSError, ValueError) as exc:
                    out.reasons[reason(exc)] += 1
            if len(items) > limit:
                out.reasons["work_limit"] += len(items) - limit
        return out
    check_root(root, source)
    sid = source_key(source)
    with Journal(root) as j, j.lock(source) as folder:
        saved = j.db.execute(
            "SELECT * FROM archive_sources WHERE sid=?", (sid,)
        ).fetchone()
        if saved:
            if saved["provider"] != source.provider:
                raise ValueError("source_provider_changed")
            local = local or bool(saved["local"])
            if saved["destination"] and (resume_upload or destination):
                destination = destination or Destination.from_env()
                if saved["destination"] != destination.id:
                    raise ValueError("destination_changed")
        if not local and not destination:
            raise ValueError("destination_required")
        target = destination.id if destination else ""
        with j.db:
            j.db.execute(
                """INSERT INTO archive_sources VALUES(?,?,?,?) ON CONFLICT(sid) DO UPDATE SET
                local=max(local,excluded.local),destination=CASE WHEN destination='' THEN excluded.destination
                ELSE destination END""",
                (sid, source.provider, target, int(local)),
            )
            previous = (
                j.db.execute(
                    """SELECT scan FROM full_scans JOIN verification_runs USING(sid)
                JOIN verification_context USING(sid,kind)
                WHERE sid=? AND kind='upstream' AND scope=? AND (finished IS NULL OR remaining>0)""",
                    (sid, _full_scope(source, local, target)),
                ).fetchone()
                if full
                else None
            )
            if previous:
                scan = int(previous[0])
            else:
                inserted = j.db.execute(
                    "INSERT INTO scans(sid,started) VALUES(?,?)",
                    (sid, int(time.time())),
                ).lastrowid
                assert inserted is not None
                scan = inserted
                if full:
                    j.db.execute(
                        "INSERT OR REPLACE INTO full_scans VALUES(?,?)", (sid, scan)
                    )
        # A producer runs once under the writer lock, after destination checks.
        # Incomplete collection can still yield valid files, never a complete scan.
        if before_scan is not None:
            issue = before_scan()
            if issue:
                out.reasons[issue] += 1
        prior = out.reasons.copy()
        if full:
            _full_pass(j, source, reader, folder, scan, local, target, limit, out)
        else:
            items = _inventory(source, reader, out)
            cursor = j.db.execute(
                "SELECT next_item FROM cursors WHERE sid=?", (sid,)
            ).fetchone()
            start = cursor[0] % len(items) if cursor and items else 0
            used = 0
            next_item = 0
            for offset in range(len(items)):
                pos = (offset + start) % len(items)
                item = items[pos]
                if used < limit:
                    next_item = pos + 1
                try:
                    used += int(
                        _observe(
                            j,
                            source,
                            item,
                            folder,
                            scan,
                            local,
                            target,
                            full,
                            out,
                            used < limit,
                        )
                    )
                except (OSError, ValueError) as exc:
                    used += 1
                    out.reasons[reason(exc)] += 1
            with j.db:
                j.db.execute(
                    "INSERT OR REPLACE INTO cursors VALUES(?,?)", (sid, next_item)
                )
        export(j, sid)
        if not out.reasons:
            out.counts["removed"] = j.db.execute(
                """SELECT count(*) FROM versions v WHERE sid=?
                AND EXISTS(SELECT 1 FROM observations o WHERE o.sid=v.sid AND o.version=v.version)
                AND NOT EXISTS(SELECT 1 FROM observations o WHERE o.sid=v.sid AND o.version=v.version AND scan=?)""",
                (sid, scan),
            ).fetchone()[0]
        with j.db:
            j.db.execute(
                "UPDATE scans SET finished=?,complete=? WHERE id=?",
                (
                    int(time.time()),
                    int(not out.reasons),
                    scan,
                ),
            )
        out.reconciliation = "complete" if out.reasons == prior else "partial"
        out.delivery = "local_only"
        if destination:
            _deliver(j, source, destination, out, limit, retry_held)
            out.delivery = "pending" if out.counts["pending_delivery"] else "complete"
    return out


def inspect(
    root: Path,
    *,
    verify: bool = False,
    sids: set[str] | None = None,
    provider: str = "",
) -> Report:
    """Read committed state independently of the upstream mount, without repairing it."""
    out = Report()
    db = root.absolute() / "archive.sqlite3"
    if not db.is_file() or db.is_symlink():
        raise ValueError("journal_missing")
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        schema = conn.execute("PRAGMA user_version").fetchone()[0]
        if schema not in (1, 2):
            raise ValueError("unknown_journal_version")
        if schema == 1:
            out.reasons["migration_required"] += 1
        for src in conn.execute(
            "SELECT * FROM sources" if schema == 1 else "SELECT * FROM archive_sources"
        ):
            sid = src["sid"]
            if (sids is not None and sid not in sids) or (
                provider and src["provider"] != provider
            ):
                continue
            out.counts["sources"] += 1
            if schema == 2:
                held = conn.execute(
                    """SELECT count(*) FROM delivery_holds h
                       JOIN versions v USING(version) WHERE v.sid=?""",
                    (sid,),
                ).fetchone()[0]
                if held:
                    out.counts["held"] += held
                    out.reasons["delivery_held"] += held
            last = conn.execute(
                "SELECT max(finished) FROM scans WHERE sid=? AND complete=1", (sid,)
            ).fetchone()[0]
            if last:
                out.counts["last_complete_scan_unix"] = max(
                    last, out.counts["last_complete_scan_unix"]
                )
            for row in conn.execute(
                """SELECT v.*,d.status FROM versions v LEFT JOIN deliveries d USING(version)
                                         WHERE sid=?""",
                (sid,),
            ):
                out.counts["versions"] += 1
                out.counts["restricted"] += row["restricted"]
                if row["status"]:
                    out.counts[
                        "pending_delivery"
                        if row["status"] == "pending"
                        else row["status"]
                    ] += 1
                if verify and (row["local"] or row["status"] == "pending"):
                    try:
                        if not all(
                            re.fullmatch("[a-f0-9]{64}", row[k])
                            for k in ("sid", "version")
                        ):
                            raise ValueError("invalid_archive_key")
                        data = read_file(
                            db.parent / sid / (row["version"] + ".pdf"),
                            (db.parent,),
                            DEFAULT_MAX_PDF_BYTES,
                        )
                        if (
                            len(data) != row["size"]
                            or hashlib.sha256(data).hexdigest() != row["digest"]
                        ):
                            raise ValueError("archive_integrity")
                        out.counts["verified"] += 1
                    except (OSError, ValueError) as exc:
                        out.reasons[reason(exc)] += 1
    finally:
        conn.close()
    return out
