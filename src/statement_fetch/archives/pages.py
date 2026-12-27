"""Crash-resumable bounded passes over a private frozen inventory."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .reconciliation import Report

SCHEMA = """
CREATE TABLE IF NOT EXISTS full_scans(sid TEXT PRIMARY KEY,scan INTEGER);
CREATE TABLE IF NOT EXISTS verification_runs(
 sid TEXT,kind TEXT,started INTEGER,finished INTEGER,last_success INTEGER,remaining INTEGER,
 PRIMARY KEY(sid,kind));
CREATE TABLE IF NOT EXISTS verification_failures(
 sid TEXT,kind TEXT,item TEXT,reason TEXT,PRIMARY KEY(sid,kind,item));
CREATE TABLE IF NOT EXISTS verification_context(
 sid TEXT,kind TEXT,scope TEXT,PRIMARY KEY(sid,kind));
CREATE TABLE IF NOT EXISTS verification_items(
 sid TEXT,kind TEXT,item TEXT,stamp TEXT,payload TEXT,done INTEGER,PRIMARY KEY(sid,kind,item));
CREATE INDEX IF NOT EXISTS next_verification ON verification_items(sid,kind,done,item);
"""

Manifest = dict[str, tuple[str, str]]


def _freeze(
    db: sqlite3.Connection, pair: tuple[str, str], items: Manifest, *, first: bool
) -> int:
    previous = (
        {}
        if first
        else dict(
            db.execute(
                "SELECT item,stamp FROM verification_items WHERE sid=? AND kind=?", pair
            )
        )
    )
    pending = [
        (*pair, k, stamp, body, 0)
        for k, (stamp, body) in items.items()
        if previous.get(k) != stamp
    ]
    with db:
        if first:
            db.execute("DELETE FROM verification_items WHERE sid=? AND kind=?", pair)
        else:
            db.executemany(
                "DELETE FROM verification_items WHERE sid=? AND kind=? AND item=?",
                ((*pair, k) for k in previous.keys() - items.keys()),
            )
        db.executemany(
            "INSERT OR REPLACE INTO verification_items VALUES(?,?,?,?,?,?)", pending
        )
        db.execute(
            "UPDATE verification_runs SET remaining=? WHERE sid=? AND kind=?",
            (len(pending), *pair),
        )
    return len(pending)


def advance(
    db: sqlite3.Connection,
    sid: str,
    kind: str,
    scope: str,
    limit: int,
    inventory: Callable[[], Manifest],
    perform: Callable[[str], str | None],
    out: Report,
) -> None:
    """Commit each result before advancing. Only re-enumerate at a pass boundary."""
    from .reconciliation import reason

    pair = (sid, kind)

    def enumerate_items() -> Manifest:
        items = inventory()
        # Inventory-level findings (for example an orphan receipt) persist until
        # the next actual enumeration. Only a complete inventory can retire
        # errors for items that moved or left custody. Present items still
        # require a successful read, even across policy changes.
        failures = set(out.reasons) - {"pending_delivery"}
        with db:
            db.execute(
                "DELETE FROM verification_failures WHERE sid=? AND kind=? AND item LIKE '@%'",
                pair,
            )
            if not failures:
                prior = db.execute(
                    "SELECT item FROM verification_failures WHERE sid=? AND kind=?", pair
                ).fetchall()
                db.executemany(
                    "DELETE FROM verification_failures WHERE sid=? AND kind=? AND item=?",
                    ((*pair, item) for (item,) in prior if item not in items),
                )
            db.executemany(
                "INSERT INTO verification_failures VALUES(?,?,?,?)",
                (
                    (*pair, "@" + code, code)
                    for code in failures
                ),
            )
        return items

    active = db.execute(
        """SELECT scope,remaining FROM verification_runs JOIN verification_context
        USING(sid,kind) WHERE sid=? AND kind=? AND (finished IS NULL OR remaining>0)""",
        pair,
    ).fetchone()
    if not active or active[0] != scope or active[1] < 0:
        with db:
            db.execute(
                """INSERT INTO verification_runs VALUES(?,?,?,NULL,NULL,-1)
              ON CONFLICT(sid,kind) DO UPDATE SET started=excluded.started,finished=NULL,remaining=-1""",
                (*pair, int(time.time())),
            )
            db.execute(
                "INSERT OR REPLACE INTO verification_context VALUES(?,?,?)",
                (*pair, scope),
            )
        remaining = _freeze(db, pair, enumerate_items(), first=True)
    else:
        remaining = active[1]
        with db:
            db.execute(
                "UPDATE verification_runs SET finished=NULL WHERE sid=? AND kind=?",
                pair,
            )
    while True:
        rows = db.execute(
            """SELECT item,payload FROM verification_items
           WHERE sid=? AND kind=? AND done=0 ORDER BY item LIMIT ?""",
            (*pair, limit),
        ).fetchall()
        for item, body in rows:
            problem = ""
            stamp = None
            try:
                stamp = perform(body)
            except (ValueError, OSError) as exc:
                problem = reason(exc)
            with db:
                if problem:
                    db.execute(
                        "INSERT OR REPLACE INTO verification_failures VALUES(?,?,?,?)",
                        (*pair, item, problem),
                    )
                else:
                    db.execute(
                        "DELETE FROM verification_failures WHERE sid=? AND kind=? AND item=?",
                        (*pair, item),
                    )
                db.execute(
                    """UPDATE verification_items SET done=1,stamp=coalesce(?,stamp),payload=''
                    WHERE sid=? AND kind=? AND item=?""",
                    (stamp, *pair, item),
                )
                remaining -= 1
                db.execute(
                    "UPDATE verification_runs SET remaining=? WHERE sid=? AND kind=?",
                    (remaining, *pair),
                )
            limit -= 1
        if remaining:
            break
        remaining = _freeze(db, pair, enumerate_items(), first=False)
        if not remaining or not limit:
            break
    for code, count in db.execute(
        """SELECT reason,count(*) FROM verification_failures
            WHERE sid=? AND kind=? GROUP BY reason""",
        pair,
    ):
        out.reasons[code] = max(out.reasons[code], count)
    out.counts["remaining"] += remaining
    if remaining:
        out.reasons["work_limit"] += remaining
        with db:
            db.execute(
                "UPDATE verification_runs SET finished=? WHERE sid=? AND kind=?",
                (int(time.time()), *pair),
            )
    else:
        now = int(time.time())
        with db:
            db.execute(
                """UPDATE verification_runs SET finished=?,
                last_success=CASE WHEN ? THEN last_success ELSE ? END WHERE sid=? AND kind=?""",
                (now, int(bool(set(out.reasons) - {"pending_delivery"})), now, *pair),
            )
            db.execute("DELETE FROM verification_items WHERE sid=? AND kind=?", pair)
