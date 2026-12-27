"""Pure public CLI entrypoint and subcommand dispatcher for `statement-fetch`."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import __version__, api
from ._archive import verify_archive
from ._batches import select_window
from ._diagnostics import configure_logging
from ._summary import collection_summary, support_report
from ._playwright import check_playwright_available
from ._validators import inspect_generic_file
from .providers.example_bank import ExampleBankProvider
from .sinks.directory import DirectorySink

_CLI_SCHEMA_VERSION = 1
_PLUGIN_REGISTRY: api.PluginRegistry | None = None


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, default=str, indent=2, ensure_ascii=False), flush=True)


def _emit_error(
    command: str,
    message: str,
    *,
    json_output: bool,
    exit_code: int = api.EXIT_ERROR,
    status: str = "error",
    extra: dict[str, Any] | None = None,
) -> int:
    if json_output:
        payload: dict[str, Any] = {
            "schema_version": _CLI_SCHEMA_VERSION,
            "version": __version__,
            "command": command,
            "ok": False,
            "status": status,
            "exit_code": exit_code,
            "error": message,
        }
        if extra:
            payload.update(extra)
        _emit_json(payload)
    else:
        print(f"ERROR: {message}", file=sys.stderr)
    return exit_code


def get_plugin_registry() -> api.PluginRegistry:
    """Return the shared lazy plugin registry (built-ins + installed entry points)."""
    global _PLUGIN_REGISTRY
    if _PLUGIN_REGISTRY is None:
        reg = api.PluginRegistry()
        reg.register_provider(ExampleBankProvider())
        reg.register_sink(DirectorySink())
        reg.register_host(api.PlaywrightHostPlugin())
        reg.register_host(api.ChromeHostPlugin())
        reg.register_host(api.CdpChromeHostPlugin())
        reg.discover_entry_points()
        _PLUGIN_REGISTRY = reg
    return _PLUGIN_REGISTRY


def _parse_opt_pairs(pairs: list[str], spec: api.ProviderSpec) -> dict[str, Any]:
    return api.parse_provider_options(pairs, spec)


def _parse_host_opts(args: argparse.Namespace) -> dict[str, str]:
    cfg: dict[str, str] = {}
    for raw in getattr(args, "host_opt", ()) or ():
        if "=" not in raw:
            raise ValueError(f"Invalid --host-opt {raw!r}; expected KEY=VALUE.")
        k, v = raw.split("=", 1)
        cfg[k.strip()] = v
    return cfg


def _parse_existing_keys(raw_arg: str, keys_file: Path | None) -> tuple[str, ...]:
    items: list[str] = []
    if keys_file is not None:
        if not keys_file.is_file():
            raise ValueError(f"--existing-keys-file not found: {keys_file}")
        try:
            loaded = json.loads(keys_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Invalid JSON in --existing-keys-file {keys_file}: {exc}") from exc
        if not isinstance(loaded, list) or not all(isinstance(k, str) for k in loaded):
            raise ValueError(f"--existing-keys-file {keys_file} must contain a JSON list of strings.")
        items.extend(k.strip() for k in loaded if k.strip())
    raw = (raw_arg or "").strip()
    if raw:
        if raw.startswith("@"):
            p = Path(raw[1:])
            if not p.is_file():
                raise ValueError(f"--existing-keys file not found: {p}")
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"Invalid JSON in --existing-keys file {p}: {exc}") from exc
            if not isinstance(loaded, list) or not all(isinstance(k, str) for k in loaded):
                raise ValueError(f"--existing-keys file {p} must contain a JSON list of strings.")
            items.extend(k.strip() for k in loaded if k.strip())
        else:
            items.extend(part.strip() for part in raw.split(",") if part.strip())
    seen: set[str] = set()
    out: list[str] = []
    for k in items:
        low = k.lower()
        if low not in seen:
            seen.add(low)
            out.append(k)
    return tuple(out)


def _parse_sink_opts(args: argparse.Namespace) -> dict[str, str]:
    cfg: dict[str, str] = {}
    for raw in getattr(args, "sink_opt", ()) or ():
        if "=" not in raw:
            raise ValueError(f"Invalid --sink-opt {raw!r}; expected KEY=VALUE.")
        k, v = raw.split("=", 1)
        cfg[k.strip()] = v
    sink_dir = getattr(args, "sink_dir", None)
    if sink_dir is not None and "dir" not in cfg:
        cfg["dir"] = str(sink_dir)
    return cfg


def run_doctor(
    *,
    host_id: str = "playwright",
    host_opts: dict[str, str] | None = None,
    json_output: bool = False,
    registry: api.PluginRegistry | None = None,
) -> int:
    checks: dict[str, dict[str, Any]] = {}
    ok = True
    reg: api.PluginRegistry | None = None
    try:
        reg = registry if registry is not None else get_plugin_registry()
        checks["plugins"] = {
            "ok": True,
            "providers": reg.list_provider_ids(),
            "sinks": reg.list_sink_ids(),
            "hosts": reg.list_host_ids(),
        }
    except Exception as exc:
        checks["plugins"] = {"ok": False, "error": str(exc)}
        ok = False

    resolved_host = (host_id or "playwright").strip().lower()
    if reg is not None:
        try:
            host_plugin = reg.get_host(resolved_host)
            if host_plugin.id == "playwright" and not (host_opts or {}):
                host_check = check_playwright_available()
            else:
                host_check = host_plugin.check_health(host_opts or {})
            checks[host_plugin.id] = host_check
            if not host_check.get("ok"):
                ok = False
        except ValueError as exc:
            return _emit_error(
                "doctor",
                str(exc),
                json_output=json_output,
                exit_code=api.EXIT_USAGE,
                status="usage_error",
            )
        except Exception as exc:
            checks[resolved_host] = {"ok": False, "error": str(exc)}
            ok = False

    rc = api.EXIT_OK if ok else api.EXIT_ERROR
    if json_output:
        _emit_json({
            "schema_version": _CLI_SCHEMA_VERSION,
            "version": __version__,
            "command": "doctor",
            "host": resolved_host,
            "ok": ok,
            "status": "ok" if ok else "failed",
            "exit_code": rc,
            "checks": checks,
        })
    else:
        for name, info in checks.items():
            mark = "OK" if info.get("ok") else "FAIL"
            if not info.get("ok"):
                detail = info.get("error") or info.get("cdp_url") or info.get("executable") or "failed"
            else:
                detail = (
                    info.get("cdp_url")
                    or info.get("executable")
                    or info.get("package")
                    or (f"serial={info['serial']} awake={info.get('awake')}" if info.get("serial") else "")
                    or "ok"
                )
            print(f"[{mark}] {name}: {detail}")
    return rc


def run_inspect(paths: list[Path], *, json_output: bool = False) -> int:
    ok = True
    results: list[dict[str, Any]] = []
    for path in paths:
        if not path.is_file():
            ok = False
            results.append({"path": str(path), "name": path.name, "valid": False, "error": "file not found"})
            if not json_output:
                print(f"ERROR: file not found: {path}", file=sys.stderr)
            continue
        res = inspect_generic_file(path)
        if not res.valid:
            ok = False
        results.append({
            "path": str(path),
            "name": path.name,
            "kind": res.kind,
            "valid": res.valid,
            "restricted": res.restricted,
            "rows": res.rows,
            "error": res.error,
            "bytes": path.stat().st_size,
            "sha256_12": api.sha256_file(path)[:12],
        })
        if not json_output:
            print(res.summary)
    rc = api.EXIT_OK if ok else api.EXIT_ERROR
    if json_output:
        _emit_json({
            "schema_version": _CLI_SCHEMA_VERSION,
            "command": "inspect",
            "ok": ok,
            "status": "ok" if ok else "invalid",
            "exit_code": rc,
            "files": results,
        })
    return rc


def _capabilities(spec: api.ProviderSpec) -> dict[str, Any]:
    limitations = ["A pilot limits the requested month and artifact type. Portals can return multiple files."]
    if not spec.supports_accounts:
        limitations.append("No account filter is available.")
    if any(a.gate for a in spec.artifacts):
        limitations.append("Some history requires explicit opt-in.")
    if spec.id == "example-bank":
        limitations.append("Demo data only.")
    elif spec.id == "ibkr":
        limitations.append("Monthly activity reports require completed months.")
    elif spec.id == "paypal":
        limitations.append("Report periods depend on the reporting time zone.")
    elif spec.id == "deutsche-bank":
        limitations.append("Undated postbox rows can leave a listing incomplete.")
    return {
        "formats": sorted({a.format for a in spec.artifacts if a.format}),
        "account_filter": spec.supports_accounts,
        "verification": "synthetic" if spec.id == "example-bank" else "live_unverified",
        "limitations": limitations,
    }


def _offline(args: argparse.Namespace) -> int:
    try:
        if args.command == "support":
            if args.path.is_symlink():
                raise ValueError
            path = args.path / "manifest.json" if args.path.is_dir() else args.path
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError
            payload = json.loads(path.read_bytes())
            if not isinstance(payload, dict):
                raise ValueError
            fetch_error = payload.get("command") == "fetch" and isinstance(payload.get("error"), str)
            if not fetch_error and not isinstance(payload.get("artifacts", payload.get("files")), list):
                raise ValueError
            _emit_json(support_report(payload))
            return api.EXIT_OK
        report = verify_archive(args.path)
    except (OSError, ValueError, RecursionError):
        return _emit_error(
            args.command, "Cannot read a compatible local report or archive.",
            json_output=args.json_output, exit_code=api.EXIT_ERROR,
        )
    rc = api.EXIT_OK if report["ok"] else api.EXIT_PARTIAL
    if args.json_output:
        _emit_json({"command": "verify", "schema_version": _CLI_SCHEMA_VERSION, "exit_code": rc, **report})
    else:
        print(f"Checked {len(report['files'])} files using {report['source']}")
        for row in report["files"]:
            print(f"  {row['status']:<12} {row['name']}")
        if not report["ok"]:
            print("Preserve the originals and retry affected periods in a fresh output directory.")
    return rc


def run_providers(*, json_output: bool = False, registry: api.PluginRegistry | None = None) -> int:
    try:
        reg = registry if registry is not None else get_plugin_registry()
        capabilities: dict[str, dict[str, Any]] = {}
        all_ids = reg.list_provider_ids()
    except Exception as exc:
        return _emit_error("providers", str(exc), json_output=json_output, exit_code=api.EXIT_ERROR)

    entries: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for pid in all_ids:
        try:
            prov = reg.get_provider(pid)
            capabilities[pid] = _capabilities(prov.spec)
            entries.append(prov.spec.to_dict())
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            errors.append({"id": pid, "error": err_msg})
            entries.append({
                "id": pid,
                "display_name": pid,
                "target_kind": "",
                "runner": "",
                "target": {},
                "login_url": "",
                "allowed_hosts": [],
                "artifacts": [],
                "options": [],
                "supports_accounts": False,
                "error": err_msg,
            })
    ok = not errors
    rc = api.EXIT_OK if ok else api.EXIT_ERROR
    if json_output:
        payload: dict[str, Any] = {
            "schema_version": _CLI_SCHEMA_VERSION,
            "command": "providers",
            "ok": ok,
            "status": "ok" if ok else "error",
            "exit_code": rc,
            "providers": entries,
            "capabilities": capabilities,
        }
        if errors:
            payload["errors"] = errors
        _emit_json(payload)
    else:
        for e in entries:
            if e.get("error"):
                print(f"{e['id']:<14} ERROR: {e['error']}", file=sys.stderr)
            else:
                arts = ",".join(a["id"] for a in e.get("artifacts", [])) or "-"
                target_label = e.get("display_label") or e.get("login_url") or ""
                print(f"{e['id']:<14} artifacts={arts:<15} {target_label}")
                caps = capabilities[e["id"]]
                print(f"  {caps['verification']}  {' '.join(caps['limitations'])}")
    return rc


def _run_fetch(args: argparse.Namespace, *, registry: api.PluginRegistry | None = None) -> int:
    try:
        reg = registry if registry is not None else get_plugin_registry()
        provider = reg.get_provider(args.provider)
    except ValueError as exc:
        return _emit_error(
            "fetch", str(exc), json_output=args.json_output, exit_code=api.EXIT_USAGE, status="usage_error", extra={"provider": args.provider}
        )
    except Exception as exc:
        return _emit_error("fetch", str(exc), json_output=args.json_output, exit_code=api.EXIT_ERROR, extra={"provider": args.provider})

    spec = provider.spec
    want_upload = bool(args.upload or args.dry_run_upload)

    try:
        if args.skip_existing and args.output_dir is None:
            raise ValueError("--skip-existing requires --output-dir.")
        if not want_upload and (args.sink_dir is not None or args.sink_opt):
            raise ValueError("--sink-dir / --sink-opt require --upload or --dry-run-upload.")
        start_d, end_d, explicit = api.resolve_date_range(
            month_str=args.month,
            date_from_str=args.date_from,
            date_to_str=args.date_to,
        )
        opts = _parse_opt_pairs(args.opt, spec)
        raw_arts_list = [a.strip() for a in (args.artifacts or "").split(",") if a.strip()]
        raw_arts = tuple(raw_arts_list) or spec.default_artifact_ids()
        resolved_arts = spec.resolve_artifacts(raw_arts)
        raw_accts = tuple(a.strip() for a in (args.accounts or "").split(",") if a.strip() and a.strip().lower() != "all")
        existing_keys = _parse_existing_keys(
            getattr(args, "existing_keys", "") or "",
            getattr(args, "existing_keys_file", None),
        )
        selection = None
        if args.pilot or args.batch_months is not None:
            requested_arts = resolved_arts
            if args.pilot:
                if (raw_arts_list and len(resolved_arts) > 1) or args.include_gated_history:
                    raise ValueError("--pilot accepts one artifact and excludes gated history.")
                resolved_arts = resolved_arts[:1]
            original = start_d, end_d
            start_d, end_d = select_window(
                *original, pilot=args.pilot, batch_months=args.batch_months, root=args.output_dir,
                provider=spec.id, artifacts=resolved_arts, accounts=raw_accts, advance=False,
            )
            selection = {
                "mode": "pilot" if args.pilot else "batch",
                "requested_from": original[0].isoformat(), "requested_to": original[1].isoformat(),
                "limited": original != (start_d, end_d) or requested_arts != resolved_arts,
            }
            explicit = True
        req = api.FetchRequest(
            period_start=start_d,
            period_end=end_d,
            explicit_range=explicit,
            artifacts=resolved_arts,
            accounts=raw_accts,
            options=opts,
            login_timeout_s=float(args.login_timeout),
            confirmation_handback=bool(getattr(args, "confirmation_handback", False)),
            confirmation_timeout_s=float(getattr(args, "confirmation_timeout", 600.0)),
            include_gated_history=bool(getattr(args, "include_gated_history", False)),
            skip_existing=bool(args.skip_existing),
            existing_keys=existing_keys,
        )
        resolved_arts = api.validate_fetch_request(provider, req)
        target = api.resolve_provider_target(provider, req)

        raw_host = (getattr(args, "host", "auto") or "auto").strip().lower()
        host_id = reg.default_host_for(target.kind) if raw_host == "auto" else raw_host
        host_plugin = reg.get_host(host_id)
        if (host_plugin.target_kind or "").strip().lower() != target.kind:
            raise ValueError(
                f"Host {host_plugin.id!r} (target_kind={host_plugin.target_kind!r}) cannot open "
                f"{target.kind!r} target for provider {spec.id!r}."
            )
        host_cfg = _parse_host_opts(args)
        host_plugin.validate_config(host_cfg)

        resolved_sink_obj: api.Sink | None = None
        sink_cfg: dict[str, str] = {}
        if want_upload:
            raw_sink = (args.sink or "auto").strip().lower()
            sink_id = "dir" if raw_sink == "auto" else raw_sink
            resolved_sink_obj = reg.get_sink(sink_id)
            sink_cfg = _parse_sink_opts(args)
            resolved_sink_obj.validate_config(sink_cfg)
        if args.batch_months is not None and not args.dry_run:
            select_window(
                *original, expected=(start_d, end_d), pilot=False, batch_months=args.batch_months, root=args.output_dir,
                provider=spec.id, artifacts=resolved_arts, accounts=raw_accts, advance=True,
            )
    except ValueError as exc:
        return _emit_error(
            "fetch", str(exc), json_output=args.json_output, exit_code=api.EXIT_USAGE, status="usage_error", extra={"provider": spec.id}
        )
    except Exception as exc:
        return _emit_error("fetch", str(exc), json_output=args.json_output, exit_code=api.EXIT_ERROR, extra={"provider": spec.id})

    if args.dry_run:
        plan: dict[str, Any] = {
            "schema_version": _CLI_SCHEMA_VERSION,
            "version": __version__,
            "command": "fetch",
            "provider": spec.id,
            "host": host_plugin.id,
            "ok": True,
            "status": "dry_run",
            "exit_code": api.EXIT_OK,
            "target_kind": target.kind,
            "target": target.to_dict(),
            "period_start": start_d.isoformat(),
            "period_end": end_d.isoformat(),
            "artifacts": list(resolved_arts),
            "accounts": list(raw_accts),
            "options": opts,
        }
        if selection:
            plan["selection"] = selection
        if isinstance(target, api.WebTarget):
            plan["login_url"] = target.login_url
            plan["allowed_hosts"] = list(target.allowed_hosts)
        if resolved_sink_obj is not None:
            plan["sink"] = resolved_sink_obj.id
        if args.json_output:
            _emit_json(plan)
        else:
            print(f"[dry-run] {spec.id} ({spec.display_name}) via --host {host_plugin.id} -> {target.display_label}")
            print(f"  period={start_d.isoformat()}..{end_d.isoformat()} artifacts={','.join(resolved_arts)}")
        return api.EXIT_OK

    host: api.Host[Any, Any] = host_plugin.create(host_cfg)
    auto_stage = args.output_dir is None
    effective_stage_dir: Path
    if args.output_dir is not None:
        effective_stage_dir = args.output_dir
    else:
        raw_stage = Path(tempfile.mkdtemp(prefix=f"sf-{spec.id}-"))
        os.chmod(raw_stage, 0o700)
        effective_stage_dir = raw_stage.resolve()

    def _on_stage(name: str) -> None:
        if not args.quiet:
            print(f"[{spec.id}] stage={name}", file=sys.stderr, flush=True)

    try:
        result = asyncio.run(
            api.run_async_fetch(
                provider,
                host,
                req,
                stage_dir=effective_stage_dir,
                persist_receipts=not auto_stage,
                on_stage=_on_stage,
                debug_dir=getattr(args, "debug_dir", None),
                no_logoff=bool(getattr(args, "no_logoff", False)),
                fail_if_logged_out=bool(getattr(args, "fail_if_logged_out", False)),
            )
        )
    except ValueError as exc:
        if auto_stage:
            shutil.rmtree(effective_stage_dir, ignore_errors=True)
        return _emit_error(
            "fetch", str(exc), json_output=args.json_output, exit_code=api.EXIT_USAGE, status="usage_error", extra={"provider": spec.id}
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        kept_stage: str | None = str(effective_stage_dir)
        if auto_stage and not any(effective_stage_dir.iterdir()):
            shutil.rmtree(effective_stage_dir, ignore_errors=True)
            kept_stage = None
        return _emit_error(
            "fetch",
            "Interrupted by user.",
            json_output=args.json_output,
            exit_code=130,
            status="cancelled",
            extra={
                "provider": spec.id,
                "stage_dir": kept_stage,
            },
        )

    # Clean up empty auto-allocated stage dirs when nothing was staged and no manifest was kept.
    stage_cleaned = False
    if (
        auto_stage
        and result.status in ("login_timeout", "login_required", "window_closed", "host_busy", "error")
        and not result.artifacts
    ):
        shutil.rmtree(effective_stage_dir, ignore_errors=True)
        stage_cleaned = not effective_stage_dir.exists()

    sink_payload: dict[str, Any] | None = None
    sink_rc = api.EXIT_OK
    is_dry_run_upload = bool(args.dry_run_upload)
    has_valid_artifacts = any(a.valid for a in result.artifacts)
    deliver_on_empty = bool(getattr(resolved_sink_obj, "deliver_on_empty", False))
    should_deliver = (
        resolved_sink_obj is not None
        and result.manifest_path is not None
        and (
            (deliver_on_empty and result.status in ("ok", "partial", "empty"))
            or (result.status in ("ok", "partial") and has_valid_artifacts)
        )
    )
    if should_deliver:
        assert resolved_sink_obj is not None and result.manifest_path is not None
        _on_stage("uploading")
        try:
            sres = resolved_sink_obj.deliver(
                result.manifest_path,
                config=sink_cfg,
                dry_run=is_dry_run_upload,
            )
            sink_payload = sres.to_dict()
            if not sres.ok:
                sink_rc = api.EXIT_ERROR
            elif (
                auto_stage and not is_dry_run_upload
                and not sres.details.get("retain_stage")
                and result.status in ("ok", "empty")
                and result.stage_dir and result.stage_dir.exists()
            ):
                shutil.rmtree(result.stage_dir, ignore_errors=True)
                stage_cleaned = not result.stage_dir.exists()
        except Exception as exc:
            sink_rc = api.EXIT_ERROR
            sink_payload = {
                "sink": resolved_sink_obj.id,
                "ok": False,
                "status": "error",
                "error": str(exc),
            }
    elif resolved_sink_obj is not None and auto_stage and not is_dry_run_upload and result.status == "empty" and result.stage_dir and result.stage_dir.exists():
        shutil.rmtree(result.stage_dir, ignore_errors=True)
        stage_cleaned = not result.stage_dir.exists()

    rc_map = {
        "ok": api.EXIT_OK,
        "empty": api.EXIT_OK,
        "partial": api.EXIT_PARTIAL,
        "login_timeout": api.EXIT_LOGIN_TIMEOUT,
        "login_required": api.EXIT_LOGIN_TIMEOUT,
        "window_closed": api.EXIT_ERROR,
        "host_busy": api.EXIT_ERROR,
        "error": api.EXIT_ERROR,
    }
    rc = sink_rc if sink_rc != api.EXIT_OK else rc_map.get(result.status, api.EXIT_ERROR)
    reported_stage = None if stage_cleaned else (str(result.stage_dir) if result.stage_dir else None)
    payload: dict[str, Any] = {
        "schema_version": _CLI_SCHEMA_VERSION,
        "version": __version__,
        "command": "fetch",
        "provider": spec.id,
        "host": host.name,
        "ok": rc == api.EXIT_OK,
        "status": result.status,
        "exit_code": rc,
        "period_start": start_d.isoformat(),
        "period_end": end_d.isoformat(),
        "stage_dir": reported_stage,
        "stage_dir_cleaned": stage_cleaned,
        "manifest": None if stage_cleaned else (str(result.manifest_path) if result.manifest_path else None),
        "files": [a.to_manifest_dict() for a in result.artifacts],
        "skipped": list(result.skipped),
        "errors": list(result.errors),
        "coverage": result.coverage,
        "timings_s": result.timings_s,
        "diagnostics": result.diagnostics,
    }
    if sink_payload is not None:
        payload["sink"] = sink_payload
    if selection:
        payload["selection"] = selection
    summary = collection_summary(payload)
    payload["summary"] = summary

    if args.json_output:
        _emit_json(payload)
    elif not args.quiet:
        print(f"[{spec.id}] status={result.status} files={len(result.artifacts)} stage={reported_stage}")
        if selection:
            print(f"  {selection['mode']} {start_d} to {end_d}  {','.join(resolved_arts)}")
        print(f"  already held={summary['already_held']} incomplete={summary['incomplete_coverage']} "
              f"restricted PDFs={summary['restricted_pdfs']}")
        for step in summary["next_steps"]:
            print(f"  {step}")
        for err in result.errors:
            print(f"  ERROR: {err}", file=sys.stderr)
        if sink_payload is not None:
            sink_id_lbl = sink_payload.get("sink", "sink")
            if "error" in sink_payload:
                print(f"[{sink_id_lbl}] ok=False error={sink_payload['error']}", file=sys.stderr)
            else:
                dest_detail = (sink_payload.get("details") or {}).get("dest_dir")
                dest_suffix = f" dest={dest_detail}" if dest_detail else ""
                print(
                    f"[{sink_id_lbl}] ok={sink_payload['ok']} delivered={len(sink_payload.get('delivered', ()))} "
                    f"skipped={len(sink_payload.get('skipped', ()))} failed={len(sink_payload.get('failed', ()))}"
                    f"{dest_suffix}"
                )
                for fail in sink_payload.get("failed") or ():
                    fname = fail.get("name", "?")
                    ferr = fail.get("error", "failed")
                    print(f"  SINK ERROR ({fname}): {ferr}", file=sys.stderr)
    return rc


def _run_accounts(args: argparse.Namespace, *, registry: api.PluginRegistry | None = None) -> int:
    try:
        reg = registry if registry is not None else get_plugin_registry()
        provider = reg.get_provider(args.provider)
        if not provider.spec.supports_accounts or not isinstance(provider, api.AccountsProvider):
            raise ValueError(f"Provider {provider.spec.id!r} does not support `accounts` discovery.")
        opts = _parse_opt_pairs(args.opt, provider.spec)
        req = api.AccountsRequest(
            login_timeout_s=float(args.login_timeout),
            options=opts,
        )
        target = api.resolve_provider_target(provider, req)
        raw_host = (getattr(args, "host", "auto") or "auto").strip().lower()
        host_id = reg.default_host_for(target.kind) if raw_host == "auto" else raw_host
        host_plugin = reg.get_host(host_id)
        if (host_plugin.target_kind or "").strip().lower() != target.kind:
            raise ValueError(
                f"Host {host_plugin.id!r} (target_kind={host_plugin.target_kind!r}) cannot open "
                f"{target.kind!r} target for provider {provider.spec.id!r}."
            )
        host_cfg = _parse_host_opts(args)
        host_plugin.validate_config(host_cfg)
        host: api.Host[Any, Any] = host_plugin.create(host_cfg)
    except ValueError as exc:
        return _emit_error(
            "accounts", str(exc), json_output=args.json_output, exit_code=api.EXIT_USAGE, status="usage_error", extra={"provider": args.provider}
        )
    except Exception as exc:
        return _emit_error("accounts", str(exc), json_output=args.json_output, exit_code=api.EXIT_ERROR, extra={"provider": args.provider})

    def _on_stage(name: str) -> None:
        if not args.quiet:
            print(f"[{provider.spec.id}] stage={name}", file=sys.stderr, flush=True)

    try:
        accounts = asyncio.run(
            api.run_async_accounts(
                provider,
                host,
                req,
                on_stage=_on_stage,
            )
        )
    except ValueError as exc:
        return _emit_error(
            "accounts",
            str(exc),
            json_output=args.json_output,
            exit_code=api.EXIT_USAGE,
            status="usage_error",
            extra={"provider": provider.spec.id},
        )
    except api.LoginTimeoutError as exc:
        return _emit_error(
            "accounts",
            str(exc),
            json_output=args.json_output,
            exit_code=api.EXIT_LOGIN_TIMEOUT,
            status="login_timeout",
            extra={"provider": provider.spec.id},
        )
    except api.SessionClosedError as exc:
        return _emit_error(
            "accounts",
            str(exc),
            json_output=args.json_output,
            exit_code=api.EXIT_ERROR,
            status="window_closed",
            extra={"provider": provider.spec.id},
        )
    except api.HostBusyError as exc:
        return _emit_error(
            "accounts",
            str(exc),
            json_output=args.json_output,
            exit_code=api.EXIT_ERROR,
            status="host_busy",
            extra={"provider": provider.spec.id},
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        return _emit_error(
            "accounts",
            "Interrupted by user.",
            json_output=args.json_output,
            exit_code=130,
            status="cancelled",
            extra={"provider": provider.spec.id},
        )
    except Exception as exc:
        return _emit_error(
            "accounts", str(exc), json_output=args.json_output, exit_code=api.EXIT_ERROR, extra={"provider": provider.spec.id}
        )

    rows = [
        {"id": a.id, "label": a.label, "owner": a.owner, "kind": a.kind, "currency": a.currency, **a.extra}
        for a in accounts
    ]
    if args.json_output:
        _emit_json({
            "schema_version": _CLI_SCHEMA_VERSION,
            "command": "accounts",
            "provider": provider.spec.id,
            "ok": True,
            "status": "ok",
            "exit_code": api.EXIT_OK,
            "accounts": rows,
        })
    else:
        for r in rows:
            print(f"{r['id']:<16} {r['owner'] or '-':<10} {r['kind'] or '-':<12} {r['currency'] or '-':<5} {r['label']}")
    return api.EXIT_OK


def _run_upload(args: argparse.Namespace, *, registry: api.PluginRegistry | None = None) -> int:
    manifest_paths: list[Path] = []
    invalid_paths: list[str] = []
    for p in args.paths:
        if p.is_dir() and (p / "manifest.json").is_file():
            manifest_paths.append(p / "manifest.json")
        elif p.is_file() and p.suffix.lower() == ".json":
            manifest_paths.append(p)
        else:
            invalid_paths.append(str(p))

    if invalid_paths:
        return _emit_error(
            "upload",
            f"Not a staging directory or manifest.json: {', '.join(invalid_paths)}",
            json_output=args.json_output,
            exit_code=api.EXIT_USAGE,
            status="usage_error",
        )

    if args.local_only:
        validated: list[dict[str, Any]] = []
        ok_local = True
        for mp in manifest_paths:
            try:
                res = api.verify_manifest_artifacts(mp)
                if not res["ok"]:
                    ok_local = False
                validated.append(res)
            except Exception as exc:
                ok_local = False
                validated.append({"manifest": str(mp), "ok": False, "error": str(exc)})
        rc = api.EXIT_OK if ok_local else api.EXIT_ERROR
        if args.json_output:
            _emit_json({
                "schema_version": _CLI_SCHEMA_VERSION,
                "command": "upload",
                "sink": "local-only",
                "ok": ok_local,
                "status": "local_only" if ok_local else "error",
                "exit_code": rc,
                "manifests": validated,
            })
        else:
            for item in validated:
                print(f"[local-only] {item['manifest']} ok={item['ok']}")
        return rc

    try:
        reg = registry if registry is not None else get_plugin_registry()
        raw_sink = (args.sink or "auto").strip().lower()
        sink_id = "dir" if raw_sink == "auto" else raw_sink
        sink_obj = reg.get_sink(sink_id)
        cfg = _parse_sink_opts(args)
        sink_obj.validate_config(cfg)
    except ValueError as exc:
        return _emit_error("upload", str(exc), json_output=args.json_output, exit_code=api.EXIT_USAGE, status="usage_error")
    except Exception as exc:
        return _emit_error("upload", str(exc), json_output=args.json_output, exit_code=api.EXIT_ERROR)

    results: list[dict[str, Any]] = []
    ok_all = True
    for mp in manifest_paths:
        try:
            sres = sink_obj.deliver(mp, config=cfg, dry_run=args.dry_run)
            if not sres.ok:
                ok_all = False
            results.append(sres.to_dict())
        except Exception as exc:
            ok_all = False
            results.append({
                "sink": sink_obj.id,
                "ok": False,
                "status": "error",
                "manifest": str(mp),
                "error": str(exc),
            })

    rc = api.EXIT_OK if ok_all else api.EXIT_ERROR
    if args.json_output:
        _emit_json({
            "schema_version": _CLI_SCHEMA_VERSION,
            "command": "upload",
            "sink": sink_obj.id,
            "ok": ok_all,
            "status": "ok" if ok_all else "error",
            "exit_code": rc,
            "results": results,
        })
    else:
        for r in results:
            if "error" in r:
                print(f"[{sink_obj.id}] ok=False error={r['error']}", file=sys.stderr)
            else:
                print(
                    f"[{sink_obj.id}] ok={r['ok']} delivered={len(r.get('delivered', ()))} "
                    f"skipped={len(r.get('skipped', ()))} failed={len(r.get('failed', ()))}"
                )
    return rc


def build_subcommand_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="statement-fetch",
        description="Zero-LLM async fetcher, structural validator, and pluggable sink runner for statements, invoices, and documents from authenticated portals and apps.",
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"statement-fetch {__version__}",
    )
    sub = p.add_subparsers(dest="command", required=True)

    from .paperpull.cli import configure
    configure(sub.add_parser("paperpull", help="Inspect or reconcile archives, or run a qualified external PaperPull app."))

    ft = sub.add_parser("fetch", help="Fetch statements from an automated provider (e.g. example-bank).")
    ft.add_argument("provider", help="Provider id (see `statement-fetch providers`).")
    ft.add_argument("--pilot", action="store_true", help="Try one artifact type in the last requested month.")
    ft.add_argument("--batch-months", type=int, help="Rotate through N-month windows on repeated runs with --output-dir.")
    ft.add_argument("--month", default="", help="Target close month YYYY-MM (default: previous calendar month).")
    ft.add_argument("--from", dest="date_from", default="", help="Filter start date (YYYY-MM-DD or DD/MM/YYYY).")
    ft.add_argument("--to", dest="date_to", default="", help="Filter end date (YYYY-MM-DD or DD/MM/YYYY; default: today).")
    ft.add_argument("--artifacts", default="", help="Comma-separated artifacts (default: provider defaults).")
    ft.add_argument("--accounts", default="all", help="Comma-separated account filters, or 'all'.")
    ft.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Staging directory for verified files (existing files are never overwritten; pass --skip-existing to reuse valid existing files).",
    )
    ft.add_argument("--skip-existing", action="store_true", help="Reuse valid matching files already in --output-dir.")
    ft.add_argument(
        "--existing-keys",
        default="",
        help="Comma-separated existing basenames or @FILE JSON list to skip at fetch time.",
    )
    ft.add_argument(
        "--existing-keys-file",
        type=Path,
        default=None,
        help="JSON file containing a list of existing basenames to skip at fetch time.",
    )
    ft.add_argument("--dry-run", action="store_true", help="Validate options and print execution plan without launching a session host.")
    ft.add_argument("--login-timeout", type=float, default=600.0, help="Seconds to wait for login (default: 600).")
    ft.add_argument(
        "--confirmation-handback",
        action="store_true",
        help=(
            "Hand mid-run confirmations (for example a payment PIN) back to the person at the device "
            "and wait for them to clear, instead of failing at once. Use only for attended runs."
        ),
    )
    ft.add_argument(
        "--confirmation-timeout",
        type=float,
        default=600.0,
        help="Total seconds to wait across mid-run confirmations (default: 600).",
    )
    ft.add_argument(
        "--include-gated-history",
        action="store_true",
        help="Opt in to fetching gated historical archive items when supported by the provider.",
    )
    ft.add_argument("--upload", action="store_true", help="Deliver staged files to the target sink after fetching.")
    ft.add_argument("--dry-run-upload", action="store_true", help="Run sink dry-run after fetching (retains staged files).")
    ft.add_argument("--sink", default="auto", help="Upload sink: auto (dir), dir, or any installed sink id.")
    ft.add_argument("--sink-dir", type=Path, default=None, help="Output directory for --sink dir.")
    ft.add_argument("--sink-opt", action="append", default=[], metavar="KEY=VALUE", help="Sink-specific option (repeatable).")
    ft.add_argument("--host", default="auto", help="Session host: auto (default), playwright, chrome, chrome-attach, or installed host plugin id.")
    ft.add_argument("--host-opt", action="append", default=[], metavar="KEY=VALUE", help="Host-specific option (repeatable).")
    ft.add_argument("--opt", action="append", default=[], metavar="KEY=VALUE", help="Provider-specific option (repeatable).")
    ft.add_argument("--json", dest="json_output", action="store_true", help="Emit machine-readable JSON to stdout.")
    ft.add_argument("--quiet", action="store_true", help="Suppress human progress messages.")
    ft.add_argument("-v", "--verbose", action="store_true", help="Enable DEBUG logging to stderr.")
    ft.add_argument(
        "--debug-dir",
        type=Path,
        default=None,
        help="Optional local directory to write redacted diagnostics and structural DOM/UI snapshot on non-ok fetch.",
    )
    ft.add_argument(
        "--no-logoff",
        action="store_true",
        help="Skip provider logoff on teardown (dev/debug only).",
    )
    ft.add_argument(
        "--fail-if-logged-out",
        action="store_true",
        help="Fail fast without waiting for login when the session is not already signed in (dev/debug only).",
    )

    ac = sub.add_parser("accounts", help="Discover and list accounts for an automated provider.")
    ac.add_argument("provider", help="Provider id (see `statement-fetch providers`).")
    ac.add_argument("--host", default="auto", help="Session host: auto (default), playwright, chrome, chrome-attach, or installed host plugin id.")
    ac.add_argument("--host-opt", action="append", default=[], metavar="KEY=VALUE", help="Host-specific option (repeatable).")
    ac.add_argument("--opt", action="append", default=[], metavar="KEY=VALUE", help="Provider-specific option (repeatable).")
    ac.add_argument("--login-timeout", type=float, default=600.0, help="Seconds to wait for login (default: 600).")
    ac.add_argument("--json", dest="json_output", action="store_true", help="Emit machine-readable JSON to stdout.")
    ac.add_argument("--quiet", action="store_true", help="Suppress human progress messages.")
    ac.add_argument("-v", "--verbose", action="store_true", help="Enable DEBUG logging to stderr.")

    pr = sub.add_parser("providers", help="List installed providers, targets, and supported artifacts.")
    pr.add_argument("--json", dest="json_output", action="store_true")

    up = sub.add_parser("upload", help="Verify staged manifest(s) and deliver artifacts to a configured sink.")
    up.add_argument("paths", nargs="+", type=Path, metavar="MANIFEST_OR_DIR", help="Staging directory or manifest.json path.")
    up.add_argument("--sink", default="auto", help="Upload sink id (default: auto -> dir).")
    up.add_argument("--sink-dir", type=Path, default=None, help="Output directory when delivering to --sink dir.")
    up.add_argument("--sink-opt", action="append", default=[], metavar="KEY=VALUE", help="Sink-specific option (repeatable).")
    up.add_argument("--local-only", action="store_true", help="Verify manifest schema, files, and SHA-256 locally without delivering.")
    up.add_argument("--dry-run", action="store_true", help="Run sink dry-run without mutating destination state.")
    up.add_argument("--json", dest="json_output", action="store_true")

    doc = sub.add_parser("doctor", help="Preflight check for plugins and session host availability.")
    doc.add_argument("--host", default="playwright", help="Session host to check: playwright (default), chrome, chrome-attach, or installed host plugin id.")
    doc.add_argument("--host-opt", action="append", default=[], metavar="KEY=VALUE", help="Host-specific option (repeatable).")
    doc.add_argument("--json", dest="json_output", action="store_true")

    hs = sub.add_parser("host-setup", help="Run one-time interactive setup for a session host plugin (e.g. chrome extensions).")
    hs.add_argument("host", nargs="?", default="chrome", help="Host plugin id to configure (default: chrome).")
    hs.add_argument("--host-opt", action="append", default=[], metavar="KEY=VALUE", help="Host-specific option (e.g. profile=/path, channel=msedge).")
    hs.add_argument("--url", default="chrome://extensions/", help="Initial URL to open when supported by the host (default: chrome://extensions/).")
    hs.add_argument("--json", dest="json_output", action="store_true")

    for command, help_text in (
        ("verify", "Check a local output directory against its receipts without signing in."),
        ("support", "Print shareable counts and reason codes from a manifest or saved fetch JSON."),
    ):
        offline = sub.add_parser(command, help=help_text)
        offline.add_argument("path", type=Path)
        offline.add_argument("--json", dest="json_output", action="store_true")
    insp = sub.add_parser("inspect", help="Validate and preview local statement files.")
    insp.add_argument("files", nargs="+", type=Path, metavar="FILE")
    insp.add_argument("--json", dest="json_output", action="store_true")

    return p


def run_host_setup(
    *,
    host_id: str = "chrome",
    host_opts: dict[str, str] | None = None,
    url: str = "chrome://extensions/",
    json_output: bool = False,
) -> int:
    try:
        reg = get_plugin_registry()
        plugin = reg.get_host(host_id)
        cfg = dict(host_opts or {})
        plugin.validate_config(cfg)
        host = plugin.create(cfg)
        launch_fn = getattr(host, "launch_setup", None)
        if not callable(launch_fn):
            raise ValueError(f"Host {host_id!r} does not support interactive profile setup.")
    except ValueError as exc:
        return _emit_error("host-setup", str(exc), json_output=json_output, exit_code=api.EXIT_USAGE, status="usage_error")
    except Exception as exc:
        return _emit_error("host-setup", str(exc), json_output=json_output, exit_code=api.EXIT_ERROR)

    if not json_output:
        print(
            "[host-setup] Opening dedicated Chrome profile unconfined — install browser extensions "
            "and close the browser window when finished.",
            file=sys.stderr,
            flush=True,
        )
    try:
        profile_path = asyncio.run(launch_fn(url=url))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return _emit_error("host-setup", "Interrupted by user.", json_output=json_output, exit_code=130, status="cancelled")
    except Exception as exc:
        return _emit_error("host-setup", str(exc), json_output=json_output, exit_code=api.EXIT_ERROR)

    if json_output:
        _emit_json({
            "schema_version": _CLI_SCHEMA_VERSION,
            "command": "host-setup",
            "host": host_id,
            "ok": True,
            "status": "ok",
            "exit_code": api.EXIT_OK,
            "profile": str(profile_path),
        })
    else:
        print(f"[host-setup] Saved profile at {profile_path}")
    return api.EXIT_OK


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_subcommand_parser().parse_args(raw_argv)
    configure_logging(
        level_name="DEBUG" if getattr(args, "verbose", False) else None,
        default_level="WARNING",
    )
    if args.command == "paperpull":
        from .paperpull.cli import run
        return run(args)
    if args.command == "doctor":
        try:
            host_cfg = _parse_host_opts(args)
        except ValueError as exc:
            return _emit_error("doctor", str(exc), json_output=args.json_output, exit_code=api.EXIT_USAGE, status="usage_error")
        return run_doctor(host_id=args.host, host_opts=host_cfg, json_output=args.json_output)
    if args.command == "host-setup":
        try:
            host_cfg = _parse_host_opts(args)
        except ValueError as exc:
            return _emit_error("host-setup", str(exc), json_output=args.json_output, exit_code=api.EXIT_USAGE, status="usage_error")
        return run_host_setup(host_id=args.host, host_opts=host_cfg, url=args.url, json_output=args.json_output)
    if args.command in {"verify", "support"}:
        return _offline(args)
    if args.command == "inspect":
        return run_inspect(args.files, json_output=args.json_output)
    if args.command == "providers":
        return run_providers(json_output=args.json_output)
    if args.command == "upload":
        return _run_upload(args)
    if args.command == "fetch":
        return _run_fetch(args)
    if args.command == "accounts":
        return _run_accounts(args)
    return api.EXIT_USAGE
