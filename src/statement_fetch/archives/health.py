"""Read-only offline archive health status."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from .reconciliation import Report

__all__ = ["status"]

_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,64}")
_VERIFICATION_KINDS = ("upstream", "local")


def _safe_reason(value: Any, fallback: str) -> str:
    if isinstance(value, str) and _REASON_RE.fullmatch(value):
        return value
    return fallback


def _to_unix_seconds(value: Any) -> int | None:
    if value is None:
        return None
    ts = int(value)
    if ts >= 1_000_000_000_000:
        return ts // 1_000_000_000
    return ts


def _scan_summary(
    conn: sqlite3.Connection, sid: str, reasons: Counter[str]
) -> dict[str, Any]:
    latest = conn.execute(
        "SELECT started, finished, complete FROM scans WHERE sid=? ORDER BY id DESC LIMIT 1",
        (sid,),
    ).fetchone()
    last_success = conn.execute(
        "SELECT MAX(finished) FROM scans WHERE sid=? AND complete=1 AND finished IS NOT NULL",
        (sid,),
    ).fetchone()[0]
    if latest is None:
        state = "never_run"
        started = None
        finished = None
    else:
        started = int(latest["started"])
        finished = int(latest["finished"]) if latest["finished"] is not None else None
        if finished is None:
            state = "interrupted"
            reasons["interrupted_scan"] += 1
        elif latest["complete"]:
            state = "completed"
        else:
            state = "partial"
            reasons["incomplete_scan"] += 1
    return {
        "state": state,
        "last_attempt_unix": started,
        "last_finished_unix": finished,
        "last_success_unix": int(last_success) if last_success is not None else None,
    }


def _verification_summary(
    conn: sqlite3.Connection,
    sid: str,
    *,
    has_runs: bool,
    has_failures: bool,
    out: Report,
    reasons: Counter[str],
) -> dict[str, dict[str, Any]]:
    runs: dict[str, sqlite3.Row] = {}
    if has_runs:
        for row in conn.execute(
            "SELECT kind, started, finished, last_success, remaining FROM verification_runs WHERE sid=?",
            (sid,),
        ):
            runs[str(row["kind"])] = row
    failures: dict[str, Counter[str]] = {}
    if has_failures:
        for row in conn.execute(
            "SELECT kind, reason FROM verification_failures WHERE sid=?",
            (sid,),
        ):
            kind = str(row["kind"])
            code = _safe_reason(row["reason"], "verification_failed")
            failures.setdefault(kind, Counter())[code] += 1

    result: dict[str, dict[str, Any]] = {}
    for kind in _VERIFICATION_KINDS:
        row = runs.get(kind)
        fail_reasons = dict(sorted(failures.get(kind, Counter()).items()))
        fail_count = sum(fail_reasons.values())
        if row is None and fail_count == 0:
            result[kind] = {
                "state": "never_run",
                "started_unix": None,
                "finished_unix": None,
                "last_success_unix": None,
                "remaining": 0,
                "active": False,
                "failures": 0,
                "failure_reasons": {},
            }
            continue
        started = (
            int(row["started"])
            if row is not None and row["started"] is not None
            else None
        )
        finished = (
            int(row["finished"])
            if row is not None and row["finished"] is not None
            else None
        )
        last_success = (
            int(row["last_success"])
            if row is not None and row["last_success"] is not None
            else None
        )
        remaining = (
            max(0, int(row["remaining"]))
            if row is not None and row["remaining"] is not None
            else 0
        )
        active = bool(row is not None and (finished is None or remaining > 0))
        interrupted = row is not None and finished is None
        incomplete = remaining > 0
        failed = fail_count > 0 or (
            row is not None
            and finished is not None
            and not incomplete
            and (last_success is None or last_success < finished)
        )
        if interrupted:
            state = "interrupted"
            reasons[f"{kind}_verification_interrupted"] += 1
        elif incomplete:
            state = "partial"
            reasons[f"{kind}_verification_incomplete"] += 1
        elif failed:
            state = "partial"
        else:
            state = "completed"
        if failed:
            reasons[f"{kind}_verification_failed"] += fail_count or 1
        if fail_count:
            out.counts["verification_failures"] += fail_count
        if remaining:
            out.counts["verification_remaining"] += remaining
        if active:
            out.counts["active_verifications"] += 1
        result[kind] = {
            "state": state,
            "started_unix": started,
            "finished_unix": finished,
            "last_success_unix": last_success,
            "remaining": remaining,
            "active": active,
            "failures": fail_count,
            "failure_reasons": fail_reasons,
        }
    return result


def _destinations_summary(
    conn: sqlite3.Connection,
    sid: str,
    configured: str,
    *,
    has_holds: bool,
    out: Report,
    reasons: Counter[str],
) -> dict[str, dict[str, Any]]:
    destinations: dict[str, dict[str, Any]] = {}

    def ensure(dest_id: str) -> dict[str, Any]:
        entry = destinations.get(dest_id)
        if entry is None:
            entry = {
                "configured": dest_id == configured,
                "pending": 0,
                "held": 0,
                "statuses": {},
                "hold_reasons": {},
                "last_activity_unix": None,
            }
            destinations[dest_id] = entry
        return entry

    if configured:
        ensure(configured)

    source_pending = 0
    for row in conn.execute(
        """SELECT d.destination, d.status, COUNT(*) AS n, MAX(d.updated) AS last_updated
           FROM deliveries d
           JOIN versions v ON v.version = d.version
           WHERE v.sid = ?
           GROUP BY d.destination, d.status
           ORDER BY d.destination, d.status""",
        (sid,),
    ):
        dest_id = str(row["destination"])
        st = _safe_reason(row["status"], "unknown")
        count = int(row["n"])
        entry = ensure(dest_id)
        entry["statuses"][st] = entry["statuses"].get(st, 0) + count
        if st == "pending":
            entry["pending"] += count
            out.counts["pending_delivery"] += count
            source_pending += count
        else:
            out.counts[st] += count
        ts = _to_unix_seconds(row["last_updated"])
        if ts is not None:
            prev = entry["last_activity_unix"]
            entry["last_activity_unix"] = ts if prev is None else max(prev, ts)

    source_held = 0
    if has_holds:
        for row in conn.execute(
            """SELECT h.destination, h.reason, COUNT(*) AS n
               FROM delivery_holds h
               JOIN versions v ON v.version = h.version
               WHERE v.sid = ?
               GROUP BY h.destination, h.reason
               ORDER BY h.destination, h.reason""",
            (sid,),
        ):
            dest_id = str(row["destination"])
            hold_reason = _safe_reason(row["reason"], "delivery_held")
            count = int(row["n"])
            entry = ensure(dest_id)
            entry["held"] += count
            entry["hold_reasons"][hold_reason] = (
                entry["hold_reasons"].get(hold_reason, 0) + count
            )
            source_held += count

    if source_held:
        out.counts["held"] += source_held
        reasons["delivery_held"] += source_held
    if source_pending:
        reasons["pending_delivery"] += 1

    return dict(sorted(destinations.items()))


def status(
    root: Path,
    *,
    sids: set[str] | None = None,
    provider: str = "",
) -> tuple[Report, list[dict[str, Any]]]:
    """Read committed archive health offline without mutating state."""
    out = Report()
    entries: list[dict[str, Any]] = []
    db = root.absolute() / "archive.sqlite3"
    if not db.is_file() or db.is_symlink():
        raise ValueError("journal_missing")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        schema = conn.execute("PRAGMA user_version").fetchone()[0]
        if schema not in (1, 2):
            raise ValueError("unknown_journal_version")
        if schema == 1:
            out.reasons["migration_required"] += 1
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        has_holds = schema == 2 and "delivery_holds" in tables
        has_runs = "verification_runs" in tables
        has_failures = "verification_failures" in tables
        source_table = "sources" if schema == 1 else "archive_sources"

        any_completed_scan = False
        any_partial_reconcile = False
        any_destination = False

        for src in conn.execute(f"SELECT * FROM {source_table} ORDER BY sid"):
            sid = str(src["sid"])
            src_provider = str(src["provider"])
            if (sids is not None and sid not in sids) or (
                provider and src_provider != provider
            ):
                continue
            out.counts["sources"] += 1
            source_reasons: Counter[str] = Counter()

            scan = _scan_summary(conn, sid, source_reasons)
            if scan["state"] == "completed":
                any_completed_scan = True
            elif scan["state"] in ("interrupted", "partial"):
                any_partial_reconcile = True

            custody_row = conn.execute(
                """SELECT
                     COUNT(*) AS versions,
                     COALESCE(SUM(CASE WHEN local != 0 THEN 1 ELSE 0 END), 0) AS local_versions,
                     COALESCE(SUM(CASE WHEN restricted != 0 THEN 1 ELSE 0 END), 0) AS restricted,
                     COALESCE(SUM(CASE WHEN staged <> '' THEN 1 ELSE 0 END), 0) AS staged
                   FROM versions
                   WHERE sid = ?""",
                (sid,),
            ).fetchone()
            versions = int(custody_row["versions"])
            local_versions = int(custody_row["local_versions"])
            restricted = int(custody_row["restricted"])
            staged = int(custody_row["staged"])
            if versions:
                out.counts["versions"] += versions
                out.counts["restricted"] += restricted
            if staged:
                out.counts["staged"] += staged
                source_reasons["interrupted_publication"] += staged
                any_partial_reconcile = True

            configured_dest = str(src["destination"] or "")
            destinations = _destinations_summary(
                conn,
                sid,
                configured_dest,
                has_holds=has_holds,
                out=out,
                reasons=source_reasons,
            )
            if destinations:
                any_destination = True

            verification = _verification_summary(
                conn,
                sid,
                has_runs=has_runs,
                has_failures=has_failures,
                out=out,
                reasons=source_reasons,
            )

            if (
                scan["state"] == "interrupted"
                or staged > 0
                or any(v["state"] == "interrupted" for v in verification.values())
            ):
                source_state = "interrupted"
            elif source_reasons:
                source_state = "partial"
            elif scan["state"] == "completed" or any(
                v["state"] == "completed" for v in verification.values()
            ):
                source_state = "completed"
            else:
                source_state = "never_run"

            out.reasons.update(source_reasons)
            entries.append(
                {
                    "source_id": sid,
                    "provider": src_provider,
                    "state": source_state,
                    "last_attempt_unix": scan["last_attempt_unix"],
                    "last_finished_unix": scan["last_finished_unix"],
                    "last_success_unix": scan["last_success_unix"],
                    "scan": scan,
                    "custody": {
                        "local_enabled": bool(src["local"]),
                        "versions": versions,
                        "local": local_versions,
                        "restricted": restricted,
                        "staged": staged,
                        "failures": verification["local"]["failures"],
                    },
                    "destinations": destinations,
                    "verification": verification,
                    "reasons": dict(sorted(source_reasons.items())),
                }
            )

        if entries:
            if any_partial_reconcile:
                out.reconciliation = "partial"
            elif any_completed_scan:
                out.reconciliation = "complete"
            if out.counts["pending_delivery"]:
                out.delivery = "pending"
            elif any_destination:
                out.delivery = "complete"
            else:
                out.delivery = "local_only"

    return out, entries
