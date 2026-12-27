"""Offline archive commands and an explicitly enabled external producer."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from .._contracts import EXIT_OK, EXIT_PARTIAL, EXIT_USAGE
from ..archives.acquisition import key, source_key
from ..archives.delivery import Destination
from ..archives.recovery import assess
from ..archives.models import ArchiveSource
from ..archives.reconciliation import (
    Report,
    check_root,
    reason,
    reconcile,
)
from .adapter import scan
from .catalog import CATALOG, UPSTREAM_VERSION
from .discovery import discover, load_sources

_ACTIONS = {
    "qualification_stale": "Restore the qualified upstream version and code or use offline archive import.",
    "receipt_integrity": "Keep the affected batch and restore it from backup before retrying.",
    "orphan_pdf": "Preserve unmatched originals and restore missing receipts or the matching journal.",
    "receipt_missing": "Restore matching receipt batches from backup.",
    "interrupted_publication": "Preserve all snapshots and check the proposed recovery with verify --rebuild --dry-run.",
    "untracked_source": "Locate the matching private source configuration or backup.",
    "delivery_held": "After resolving identity conflicts, use reconcile --retry-held for that source.",
    "persistent_source_required": "Use --config with a stable source identifier for delivery.",
    "ambiguous_record_scope": "Resolve conflicting accounts for one record before importing it.",
    "unknown_journal_version": "Use the matching archive reader. Keep all journal files and receipts.",
    "migration_required": "Back up the complete private archive before the first v2 write.",
    "legacy_delivery_unresolved": "Restore the original source and reconcile it to confirm this delivery.",
    "delivery_conflict": "Keep the pending copy and resolve the historical identity before retrying.",
    "execution_disabled": "Enable trusted external execution explicitly before running.",
    "installation_required": "Set STATEMENT_FETCH_PAPERPULL_HOME to the trusted checkout.",
    "execution_config_required": "Select a private sources TOML with --config.",
    "provider_partial": "Review the incomplete run in PaperPull and retry with --resume.",
    "provider_failed": "Check the external PaperPull installation and retry.",
    "provider_sign_in_required": "Sign in using PaperPull, then retry.",
    "provider_result_missing": "Check the PaperPull version and run summary before retrying.",
    "provider_timeout": "Review the saved files and use --resume or increase --timeout.",
    "invalid_timeout": "Set --timeout to 1 through 3600 seconds.",
    "cancelled": "Review saved files before resuming the interrupted run.",
    "source_busy": "Wait for the other writer to finish before retrying.",
    "work_limit": "Repeat the same command to continue the batch.",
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


def _storage(p: argparse.ArgumentParser) -> None:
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


def _delivery(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--limit",
        type=int,
        default=1000,
        help="Maximum archive acquisitions and sends per source.",
    )
    p.add_argument(
        "--upload",
        action="store_true",
        help="Deliver to the archive-only endpoint.",
    )


def configure(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="operation", required=True)
    run_parser = sub.add_parser(
        "run",
        allow_abbrev=False,
        help="Run one enabled external provider and reconcile its output.",
        description="Run an externally installed Chase, Schwab or Amazon app. The default is a pilot.",
    )
    run_parser.add_argument("provider", help="Exact provider slug.")
    run_parser.add_argument(
        "--profile", help="Exact configured profile, required when ambiguous."
    )
    run_parser.add_argument(
        "--config", type=Path, help="Private TOML source definitions."
    )
    modes = run_parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--pilot",
        action="store_const",
        const="pilot",
        dest="mode",
        help="Run PaperPull's pilot (default).",
    )
    modes.add_argument(
        "--resume",
        action="store_const",
        const="resume",
        dest="mode",
        help="Resume an interrupted run.",
    )
    modes.add_argument(
        "--all",
        action="store_const",
        const="all",
        dest="mode",
        help="Confirm and download all in-scope documents for this profile without prompting.",
    )
    run_parser.add_argument(
        "--budget",
        type=int,
        choices=range(1, 6),
        help="Upstream documents or orders per pilot or resume, 1 through 5.",
    )
    run_parser.set_defaults(mode="pilot", root=None, source=None)
    run_parser.add_argument(
        "--timeout", type=int, default=900, help="Provider runtime in seconds (1–3600)."
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check the plan without launching or writing.",
    )
    run_parser.add_argument("--json", action="store_true", dest="json_output")
    _storage(run_parser)
    _delivery(run_parser)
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
            _storage(p)
        if name == "doctor":
            p.add_argument(
                "--limit",
                type=int,
                default=1000,
                help="Maximum files to check per source.",
            )
        if name in {"import", "reconcile"}:
            _delivery(p)
            p.add_argument(
                "--dry-run",
                action="store_true",
                help="Validate without saving state or uploading.",
            )
            p.add_argument(
                "--full", action="store_true", help="Read all source bytes again."
            )
        if name == "reconcile":
            p.add_argument(
                "--retry-held",
                action="store_true",
                help="Retry held deliveries after resolving historical identity conflicts.",
            )
        if name == "verify":
            p.add_argument(
                "--limit",
                type=int,
                default=1000,
                help="Maximum local files per verification page. Rebuild assesses every batch.",
            )
            p.add_argument(
                "--dry-run",
                action="store_true",
                help="Assess recovery without writing or taking a writer lock.",
            )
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
    if op == "run":
        if os.getenv("STATEMENT_FETCH_PAPERPULL_EXECUTE") != "1":
            raise ValueError("execution_disabled")
        if not args.config:
            raise ValueError("execution_config_required")
        if not 1 <= args.timeout <= 3600:
            raise ValueError("invalid_timeout")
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
    if op == "run":
        from .launch import select_source

        sources = [select_source(inputs, args.provider, args.profile)]
    if inputs and not sources:
        raise ValueError("source_not_found")
    out = Report()
    if op == "list" and not inputs and not args.source:
        from .qualification import register

        evidence = register()
        result["upstream_revision"] = evidence["revision"]
        result["providers"] = {
            slug: {
                **asdict(entry),
                "archive": evidence["providers"][slug]["archive"],
                "execution": evidence["providers"][slug]["execution"],
            }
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
    if op == "verify":
        if args.dry_run and not args.rebuild:
            raise ValueError("rebuild_required")
        if args.rebuild and not args.dry_run:
            for source in inputs:
                check_root(state, source)
        return assess(
            state,
            sources,
            rebuild=args.rebuild,
            limit=args.limit,
            dry=args.dry_run,
            sid=args.source if not inputs and args.source else "",
            provider=args.provider or "",
            include_unknown=not (inputs and (args.source or args.provider)),
        )
    if saved:
        sids = (
            {source_key(s) for s in sources}
            if inputs
            else ({args.source} if args.source else None)
        )
        from ..archives.health import status

        out, result["sources"] = status(state, sids=sids, provider=args.provider or "")
        if not out.counts["sources"]:
            raise ValueError("source_not_found")
        return out
    if not sources:
        raise ValueError("source_required")
    dry = op == "doctor" or getattr(args, "dry_run", False)
    if args.root and getattr(args, "upload", False):
        raise ValueError("persistent_source_required")
    if op == "import" and not (archive or args.upload or dry):
        raise ValueError("destination_required")
    dest = (
        Destination.from_env() if getattr(args, "upload", False) and not dry else None
    )
    if op == "run" or (op != "list" and not dry):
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
        if op == "run":
            from .runner import run_external

            execution: dict[str, Any] = {"mode": args.mode}
            result["execution"] = execution
            report = run_external(
                source,
                state,
                args.mode,
                args.timeout,
                dry,
                bool(archive),
                dest,
                args.limit,
                execution,
                budget=args.budget,
                upload=args.upload,
            )
        else:
            report = _offline(args, source, state, archive, dest, dry)
        if op == "doctor":
            entry["selectors"] = sorted(report.selectors)
        entry.update(counts=report.counts, reasons=report.reasons)
        out.counts.update(report.counts)
        out.reasons.update(report.reasons)
    return out


def _offline(
    args: argparse.Namespace,
    source: ArchiveSource,
    state: Path,
    archive: Path | None,
    dest: Destination | None,
    dry: bool,
) -> Report:
    report = Report()
    op = args.operation
    try:
        report = reconcile(
            source,
            scan,
            state,
            local=bool(archive),
            destination=dest,
            limit=args.limit,
            full=getattr(args, "full", False),
            dry_run=dry,
            resume_upload=op == "reconcile",
            retry_held=getattr(args, "retry_held", False),
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        report.reasons[reason(exc)] += 1
    return report


def run(args: argparse.Namespace) -> int:
    result: dict[str, Any] = {
        "schema_version": 2,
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
        if "cancelled" in out.reasons:
            rc = 130
    except (ValueError, OSError, sqlite3.Error) as exc:
        out.reasons[reason(exc)] += 1
        rc = EXIT_USAGE if isinstance(exc, ValueError) else EXIT_PARTIAL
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
        if "execution" in result:
            info = result["execution"]
            print(f"Provider {info['mode']}  {info.get('status', 'not started')}")
            if "destinations" in info:
                scope = info["destinations"]
                print(f"Upstream budget  {info['budget'] or 'all'} {info['unit']}")
                print(
                    f"Archive limit  {info['archive_limit']} per stage, including existing files"
                )
                print(
                    f"Local  {scope['local']}  Upload  {scope['upload']}  Pending  {scope['pending']}"
                )
                print(
                    f"Process  {info['process']}  Listing  {info['listing']}  Remaining  unknown"
                )
                print(
                    f"Reconciliation  {info['reconciliation']}  Delivery  {info['delivery']}"
                )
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
