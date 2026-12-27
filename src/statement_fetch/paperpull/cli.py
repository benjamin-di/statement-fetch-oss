"""Offline PaperPull operations. Never invoke a portal or import provider code."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from .._contracts import EXIT_ERROR, EXIT_OK, EXIT_PARTIAL, EXIT_USAGE
from ..archives.acquisition import key, source_key
from ..archives.delivery import Destination
from ..archives.journal import Journal
from ..archives.models import ArchiveSource
from ..archives.reconciliation import (
    Report,
    check_root,
    inspect,
    reason,
    rebuild,
    reconcile,
)
from .adapter import scan
from .catalog import CATALOG, UPSTREAM_VERSION
from .discovery import discover, load_sources

_ACTIONS = {
    "work_limit": "Run reconcile again to continue the batch.",
    "missing_file": "Check the mount or add an explicit path map, then reconcile.",
    "index_not_found": "Restore the index or check the configured profile.",
    "archive_integrity": "Preserve the damaged copy and restore from a verified backup.",
    "pending_delivery": "Check the destination and credentials before retrying reconcile.",
    "unauthorized": "Check the configured actor and token.",
    "destination_changed": "Restore the original actor, ledger and endpoint for pending work.",
    "archive_endpoint_missing": "Upgrade accounts-library before uploading.",
    "unsupported_non_pdf": "Keep the original companion in PaperPull.",
    "private_state_required": "Use an owner-only archive directory with mode 0700.",
    "source_required": "Set --root or --config and select --all, --source or --provider.",
    "destination_required": "Choose --archive or --upload for the initial import.",
    "journal_missing": "Choose the previous archive or state directory.",
    "state_source_overlap": "Keep the journal and archive separate from every input directory.",
}


def configure(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="operation", required=True)
    for name, description in [
        ("list", "List catalog entries or discovered sources."),
        (
            "doctor",
            "Validate indexes and originals and print opaque routing selectors.",
        ),
        ("import", "Acquire PDFs from a selected archive."),
        ("reconcile", "Recheck changes and retry outstanding delivery."),
        ("status", "Report saved versions and pending delivery offline."),
        ("verify", "Check retained originals against committed digests."),
    ]:
        p = sub.add_parser(name, help=description, description=description)
        origin = p.add_mutually_exclusive_group()
        origin.add_argument(
            "--root",
            type=Path,
            help="PaperPull installation, output directory or index.",
        )
        origin.add_argument(
            "--config", type=Path, help="Private TOML source definitions."
        )
        select = p.add_mutually_exclusive_group()
        select.add_argument(
            "--all", action="store_true", help="Select all configured sources."
        )
        select.add_argument("--provider", help="Exact provider slug.")
        select.add_argument("--source", help="Configured alias or opaque source ID.")
        p.add_argument("--json", action="store_true", dest="json_output")
        if name not in {"list", "doctor"}:
            storage = p.add_mutually_exclusive_group()
            storage.add_argument(
                "--archive",
                type=Path,
                help="Private local archive including its journal.",
            )
            storage.add_argument(
                "--state-dir",
                type=Path,
                help="Existing journal or private direct-delivery state.",
            )
        if name in {"import", "reconcile", "doctor"}:
            p.add_argument(
                "--limit",
                type=int,
                default=1000,
                help="Maximum acquisitions and sends per source.",
            )
        if name in {"import", "reconcile"}:
            p.add_argument(
                "--upload",
                action="store_true",
                help="Deliver to the archive-only endpoint.",
            )
            p.add_argument(
                "--dry-run",
                action="store_true",
                help="Validate without saving state or uploading.",
            )
            p.add_argument(
                "--full", action="store_true", help="Read all source bytes again."
            )
        if name == "verify":
            p.add_argument(
                "--rebuild",
                action="store_true",
                help="Recover local evidence from batch receipts.",
            )


def _inputs(args: argparse.Namespace) -> list[ArchiveSource]:
    if args.root:
        # Auto-discovery aliases can recur in unrelated installations. Only a
        # configured, persistent alias can preserve identity across relocation.
        sources = [
            replace(s, id=key("discovered", str(s.index.resolve()), s.id))
            for s in discover(args.root)
        ]
    elif args.config:
        sources = load_sources(args.config)
    else:
        return []
    if not sources:
        raise ValueError("no_sources")
    return sources


def _run(args: argparse.Namespace, result: dict[str, Any]) -> Report:
    op = args.operation
    saved = op in ("status", "verify") and not getattr(args, "rebuild", False)
    if (
        not saved
        and not (args.root or args.config)
        and os.environ.get("STATEMENT_FETCH_PAPERPULL_CONFIG")
    ):
        args.config = Path(os.environ["STATEMENT_FETCH_PAPERPULL_CONFIG"])
    if args.provider and args.provider not in CATALOG:
        raise ValueError("unknown_provider")
    if op in ("import", "reconcile") and not (args.all or args.source or args.provider):
        raise ValueError("source_required")
    if not 1 <= getattr(args, "limit", 1) <= 100000:
        raise ValueError("invalid_limit")
    inputs = _inputs(args)
    sources = [
        s
        for s in inputs
        if (not args.provider or s.provider == args.provider)
        and (not args.source or args.source in (s.id, source_key(s)))
    ]
    if inputs and not sources:
        raise ValueError("source_not_found")
    out = Report()
    if op == "list" and not inputs and not args.source:
        result["providers"] = {
            slug: asdict(entry)
            for slug, entry in CATALOG.items()
            if not args.provider or args.provider == slug
        }
        return out
    archive = getattr(args, "archive", None)
    state = (
        archive
        or getattr(args, "state_dir", None)
        or Path(
            os.getenv("STATEMENT_FETCH_PAPERPULL_STATE")
            or Path.home() / ".local" / "state" / "statement-fetch" / "paperpull"
        )
    )
    if saved:
        sids = (
            {source_key(s) for s in sources}
            if inputs
            else ({args.source} if args.source else None)
        )
        out = inspect(
            state, verify=op == "verify", sids=sids, provider=args.provider or ""
        )
        if not out.counts["sources"]:
            raise ValueError("source_not_found")
        if out.counts["pending_delivery"]:
            out.reasons["pending_delivery"] += 1
        return out
    if not sources:
        raise ValueError("source_required")
    dry = op == "doctor" or getattr(args, "dry_run", False)
    if op == "import" and not (archive or args.upload or dry):
        raise ValueError("destination_required")
    dest = (
        Destination.from_env() if getattr(args, "upload", False) and not dry else None
    )
    if op != "list" and not dry:
        for source in inputs:
            check_root(state, source)
    for source in sources:
        sid = source_key(source)
        entry: dict[str, Any] = {"provider": source.provider, "source_id": sid}
        result["sources"].append(entry)
        out.counts["sources"] += 1
        if op == "list":
            continue
        report = Report()
        try:
            if op == "verify":
                with Journal(state) as j, j.lock(source):
                    report.counts["rebuilt"] = rebuild(j, source)
                verified = inspect(state, verify=True, sids={sid})
                report.counts["verified"] = verified.counts["verified"]
                report.reasons.update(verified.reasons)
            else:
                report = reconcile(
                    source,
                    scan,
                    state,
                    local=bool(archive),
                    destination=dest,
                    limit=args.limit,
                    full=getattr(args, "full", False),
                    dry_run=dry,
                    resume_upload=op == 'reconcile',
                )
        except (OSError, ValueError, sqlite3.Error) as exc:
            report.reasons[reason(exc)] += 1
        if op == "doctor":
            entry["selectors"] = sorted(report.selectors)
        entry.update(counts=report.counts, reasons=report.reasons)
        out.counts.update(report.counts)
        out.reasons.update(report.reasons)
    return out


def run(args: argparse.Namespace) -> int:
    result: dict[str, Any] = {
        "schema_version": 1,
        "command": "paperpull",
        "operation": args.operation,
        "upstream": UPSTREAM_VERSION,
        "sources": [],
        "portal_sync": False,
    }
    out = Report()
    try:
        out = _run(args, result)
        rc = EXIT_PARTIAL if out.reasons else EXIT_OK
    except (ValueError, OSError, sqlite3.Error) as exc:
        out.reasons[reason(exc)] += 1
        rc = EXIT_USAGE if isinstance(exc, ValueError) else EXIT_ERROR
    except KeyboardInterrupt:
        out.reasons["cancelled"] += 1
        rc = 130
    actions = {
        r: _ACTIONS.get(
            r,
            "Inspect this source in PaperPull and retry after resolving the reported condition.",
        )
        for r in out.reasons
    }
    result.update(
        exit_code=rc,
        ok=rc == 0,
        counts=out.counts,
        reasons=out.reasons,
        actions=actions,
    )
    if args.json_output:
        print(json.dumps(result, sort_keys=True))
    else:
        for slug, entry in result.get("providers", {}).items():
            print(slug, entry["schema"], entry["maturity"], entry["name"], sep="  ")
        for entry in result["sources"]:
            print(entry["provider"], entry["source_id"])
            for selector in entry.get("selectors", ()):
                print("  rel", selector)
        for label, count in out.counts.items():
            print(f"{label.replace('_', ' ').capitalize():32} {count}")
        for label, action in actions.items():
            print(f"{label} ({out.reasons[label]})  {action}")
        print("Portal synchronization unchanged.")
    return rc
