"""Inventory independent evidence even if the original source is offline."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Any

from .._pdf import DEFAULT_MAX_PDF_BYTES, validate_pdf_file
from .acquisition import POLICY, key, source_key
from .files import fingerprint, read_file
from .journal import Journal
from .models import ArchiveSource
from .pages import Manifest, advance
from .receipts import _legacy_equal, read_batch, restore
from .reconciliation import Report, reason


def _plain(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and not getattr(info, "st_file_attributes", 0)
        & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _receipts(
    folder: Path, files: list[Path], provider: str, out: Report
) -> tuple[str, dict[str, dict[str, Any]]]:
    evidence: dict[str, dict[str, Any]] = {}
    conflicts = set()
    candidates = []
    for path in sorted(files):
        if not path.name.startswith("receipts-") or path.suffix != ".json":
            continue
        out.counts["receipt_batches"] += 1
        try:
            candidates.extend(read_batch(path, folder.name))
        except (ValueError, OSError, RecursionError):
            out.reasons["receipt_integrity"] += 1
    providers = {r["provider"] for r in candidates if r["provider"]}
    if not provider and len(providers) > 1:
        out.reasons["receipt_provider_mismatch"] += 1
        return "", {}
    if not provider and providers:
        provider = providers.pop()
    for row in candidates:
        if row["provider"] and row["provider"] != provider:
            out.reasons["receipt_provider_mismatch"] += 1
            continue
        row["provider"] = provider
        version = row["version"]
        if version in conflicts:
            continue
        if version in evidence and evidence[version] != row:
            conflicts.add(version)
            del evidence[version]
            out.reasons["receipt_conflict"] += 1
        else:
            evidence[version] = row
    return provider, evidence


def _check(folder: Path, row: dict[str, Any], *, validate: bool) -> None:
    version = row["version"]
    if not re.fullmatch("[a-f0-9]{64}", version):
        raise ValueError("invalid_archive_key")
    path = folder / (version + ".pdf")
    data = read_file(path, (folder,), DEFAULT_MAX_PDF_BYTES)
    if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["digest"]:
        raise ValueError("archive_integrity")
    if validate:
        check = validate_pdf_file(path)
        if not check.valid or int(check.restricted) != row["restricted"]:
            raise ValueError("archive_integrity")


def _records(db: sqlite3.Connection, schema: int, sid: str = "") -> sqlite3.Cursor:
    proof = (
        "i.wire_version,i.evidence,i.legacy"
        if schema == 2
        else "1 AS wire_version,CASE WHEN v.account_ref='' THEN 'none' ELSE 'label' END AS evidence,NULL AS legacy"
    )
    join = "LEFT JOIN identities i USING(version)" if schema == 2 else ""
    query = f"""SELECT v.*,m.display_name,m.strong,{proof},
        EXISTS(SELECT 1 FROM deliveries d WHERE d.version=v.version AND d.status='pending') AS pending
        FROM versions v LEFT JOIN metadata m USING(version) {join}"""
    return db.execute(query + " WHERE v.sid=?", (sid,)) if sid else db.execute(query)


def _conflict(entry: dict[str, Any], receipt: dict[str, Any]) -> bool:
    if any(
        entry[k] != receipt[k]
        for k in (
            "digest",
            "record_id",
            "component_id",
            "account_ref",
            "size",
            "restricted",
            "policy",
        )
    ):
        return True
    if entry["strong"] is not None and any(
        entry[k] != receipt[k] for k in ("strong", "display_name")
    ):
        return True
    return entry["wire_version"] is not None and (
        any(entry[k] != receipt[k] for k in ("wire_version", "evidence"))
        or not _legacy_equal(entry["legacy"], receipt["legacy"])
    )


def _source(
    root: Path,
    sid: str,
    provider: str,
    records: dict[str, dict[str, Any]],
    out: Report,
    *,
    tracked: bool,
    rebuild: bool,
    dry: bool,
    selected: str,
    manifest: Manifest | None = None,
) -> None:
    folder = root / sid
    files = list(folder.iterdir()) if folder.exists() and _plain(folder) else []
    local = Report()
    provider, batches = _receipts(folder, files, provider, local)
    if selected and provider and selected != provider:
        return
    out.counts.update(local.counts)
    out.reasons.update(local.reasons)
    out.counts["sources"] += 1
    if not tracked and not (rebuild and provider and batches):
        out.reasons["untracked_source"] += 1
    if not provider and batches and rebuild:
        out.reasons["source_required"] += 1
    known = set(records) | set(batches)
    originals = set()
    for path in files:
        if path.name.startswith((".snapshot-", ".receipt-")):
            out.reasons["interrupted_publication"] += 1
        elif path.suffix.lower() == ".pdf":
            out.counts["physical_pdfs"] += 1
            originals.add(path.name)
            if path.stem not in known or path.suffix != ".pdf":
                out.reasons["orphan_pdf"] += 1
    out.counts["journal_versions"] += len(records)
    out.counts["receipt_versions"] += len(batches)
    for version, entry in records.items():
        if entry["pending"]:
            out.counts["pending_delivery"] += 1
            out.reasons["pending_delivery"] += 1
        if entry["local"] and version not in batches:
            out.reasons["receipt_missing"] += 1
        if entry["staged"] and not any(p.name == entry["staged"] for p in files):
            out.reasons["interrupted_publication"] += 1
        if (entry["strong"] is None or entry["wire_version"] is None) and not (
            rebuild and not dry and version in batches and provider
        ):
            out.reasons["journal_entry_missing"] += 1
        if version in batches and _conflict(entry, batches[version]):
            entry["conflict"] = True
            out.reasons["receipt_conflict"] += 1
            del batches[version]
        if (
            not entry["local"]
            and not entry["pending"]
            and version + ".pdf" in originals
            and not (rebuild and provider and version in batches)
        ):
            out.reasons["unreleased_snapshot"] += 1
    if rebuild and not dry and provider and (batches or tracked):
        source = ArchiveSource(sid, provider, "", folder, (), persistent_id=sid)
        with Journal(root) as j, j.lock(source, recover=False):
            j._recover(sid, errors=out.reasons)
            with j.db:
                j.db.execute(
                    "INSERT OR IGNORE INTO archive_sources VALUES(?,?,'',1)",
                    (sid, provider),
                )
                if (
                    j.db.execute(
                        "SELECT provider FROM archive_sources WHERE sid=?", (sid,)
                    ).fetchone()[0]
                    != provider
                ):
                    raise ValueError("source_mismatch")
            for entry in batches.values():
                try:
                    out.counts["rebuilt"] += restore(j, source, entry)
                    out.counts["verified"] += 1
                    out.counts["restricted"] += entry["restricted"]
                except (OSError, ValueError, sqlite3.Error) as exc:
                    out.reasons[reason(exc)] += 1
    for version in known:
        if version in batches and rebuild and not dry and provider:
            continue
        row = records.get(version) or batches[version]
        if version in records and not (row["local"] or row["pending"] or version in batches):
            continue
        if version not in records and not rebuild:
            out.reasons["journal_entry_missing"] += 1
        if manifest is not None:
            if not re.fullmatch("[0-9a-f]{64}", version):
                out.reasons["invalid_archive_key"] += 1
                continue
            if row.get("conflict"):
                continue
            body = json.dumps(
                {
                    k: row[k]
                    for k in ("version", "size", "digest", "policy", "restricted")
                }
            )
            manifest[version] = (_stamp(folder, version, body), body)
            continue
        try:
            _check(folder, row, validate=rebuild and version in batches)
            out.counts["verified"] += 1
            out.counts["restricted"] += row["restricted"]
            if version in batches and (version not in records or not row["local"]):
                out.counts["recoverable"] += 1
        except (ValueError, OSError) as exc:
            out.reasons[reason(exc)] += 1


def _stamp(folder: Path, version: str, body: str) -> str:
    try:
        hint = fingerprint(folder / (version + ".pdf"))
    except (OSError, ValueError) as exc:
        hint = reason(exc)
    return key(hint, body)


def _local_pass(root: Path, sid: str, provider: str, limit: int) -> Report:
    source = ArchiveSource(sid, provider, "", root, (), persistent_id=sid)
    out = Report()
    out.counts["sources"] = 1
    with Journal(root) as j, j.lock(source, recover=False) as folder:

        def inventory() -> Manifest:
            rows = _records(j.db, 2, sid)
            report = Report()
            manifest: Manifest = {}
            _source(
                root,
                sid,
                provider,
                {r["version"]: dict(r) for r in rows},
                report,
                tracked=True,
                rebuild=False,
                dry=False,
                selected="",
                manifest=manifest,
            )
            for k, v in report.counts.items():
                out.counts[k] = v
            out.reasons |= report.reasons
            return manifest

        def perform(body: str) -> str:
            row = json.loads(body)
            version = row["version"]
            before = _stamp(folder, version, body)
            stale = row["policy"] != POLICY
            _check(folder, row, validate=stale)
            if stale:
                with j.db:
                    j.db.execute(
                        "UPDATE versions SET policy=? WHERE sid=? AND version=? AND digest=?",
                        (POLICY, sid, version, row["digest"]),
                    )
            out.counts["verified"] += 1
            out.counts["restricted"] += row["restricted"]
            return before

        advance(j.db, sid, "local", POLICY, limit, inventory, perform, out)
    return out


def assess(
    root: Path,
    sources: list[ArchiveSource],
    *,
    rebuild: bool,
    dry: bool,
    sid: str = "",
    provider: str = "",
    include_unknown: bool = True,
    limit: int = 1000,
) -> Report:
    root = root.absolute()
    out = Report()
    if not root.exists():
        out.reasons["journal_missing"] += 1
        return out
    if not all(_plain(p) for p in (root, *root.parents)):
        raise ValueError("unsafe_state_directory")
    selected = {source_key(s): s.provider for s in sources}
    journal: dict[str, str] = {}
    records: dict[str, dict[str, dict[str, Any]]] = {}
    paged = False
    path = root / "archive.sqlite3"
    if path.is_symlink():
        raise ValueError("unsafe_state_file")
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                schema = db.execute("PRAGMA user_version").fetchone()[0]
                if schema not in (1, 2):
                    raise ValueError("unknown_journal_version")
                if schema == 1 and (dry or not rebuild):
                    out.reasons["migration_required"] += 1
                journal = dict(
                    db.execute(
                        "SELECT sid,provider FROM sources"
                        if schema == 1
                        else "SELECT sid,provider FROM archive_sources"
                    )
                )
                paged = schema == 2 and not rebuild
                if not paged:
                    rows = _records(db, schema)
                    for row in rows:
                        records.setdefault(row["sid"], {})[row["version"]] = dict(row)
                else:
                    # Seek past each known source using the leading column of
                    # versions_source, without walking every journal row per page.
                    cursor = ""
                    while True:
                        next_id = db.execute(
                            "SELECT min(sid) FROM versions WHERE sid>?", (cursor,)
                        ).fetchone()[0]
                        if not next_id:
                            break
                        cursor = next_id
                        if cursor not in journal:
                            for row in _records(db, schema, cursor):
                                records.setdefault(cursor, {})[row["version"]] = dict(
                                    row
                                )
        except sqlite3.Error:
            paged = False
            out.reasons["journal_unreadable"] += 1
            dry = True
    elif not rebuild:
        out.reasons["journal_missing"] += 1
    physical = set()
    for folder in root.iterdir():
        if re.fullmatch("[0-9a-f]{64}", folder.name):
            if _plain(folder):
                physical.add(folder.name)
            else:
                out.reasons["unsafe_state_directory"] += 1
        elif folder.suffix.lower() == ".pdf":
            out.counts["physical_pdfs"] += 1
            out.reasons["orphan_pdf"] += 1
        elif _plain(folder):
            for item in folder.iterdir():
                if item.suffix.lower() == ".pdf":
                    out.counts["physical_pdfs"] += 1
                    out.reasons["orphan_pdf"] += 1
    for identifier in sorted(
        physical | journal.keys() | records.keys() | selected.keys()
    ):
        if (sid and identifier != sid) or (
            not include_unknown and identifier not in selected
        ):
            continue
        if not re.fullmatch("[0-9a-f]{64}", identifier):
            out.reasons["invalid_archive_key"] += 1
            continue
        if (
            identifier in selected
            and journal.get(identifier, selected[identifier]) != selected[identifier]
        ):
            out.reasons["source_mismatch"] += 1
            continue
        try:
            if paged and identifier in journal:
                if provider and journal[identifier] != provider:
                    continue
                result = _local_pass(root, identifier, journal[identifier], limit)
                out.counts.update(result.counts)
                out.reasons.update(result.reasons)
                continue
            _source(
                root,
                identifier,
                journal.get(identifier, selected.get(identifier, "")),
                records.get(identifier, {}),
                out,
                tracked=identifier in journal,
                rebuild=rebuild,
                dry=dry,
                selected=provider,
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            out.reasons[reason(exc)] += 1
    if not out.counts["sources"]:
        out.reasons["source_not_found"] += 1
    return out
