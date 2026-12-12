"""Public `accounts-library` push sink (`AccountsLibrarySink`).

Reads a staged `manifest.json` v1, verifies every valid artifact's path containment and
SHA-256 digest, and pushes each verified file + facts-only provenance via multipart POST
to an `accounts-library` ingest endpoint (HTTPS or loopback only, redirects refused).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import mimetypes
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..api import SinkResult, iter_verified_manifest_artifacts

MIN_TOKEN_LEN = 32
MAX_UPLOAD_BYTES = 32 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP 3xx redirects so bearer credentials can never leak cross-origin."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Refused redirect to {newurl} on authenticated request",
            headers,
            fp,
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _require_https_or_loopback(url: str, *, label: str = "URL") -> str:
    cleaned = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError(f"Invalid {label}: {url!r}")
    if scheme == "https":
        return cleaned
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError(f"Refused insecure {label} {url!r}: https:// is required for non-loopback hosts.")


def _encode_multipart(
    file_path: Path,
    raw_bytes: bytes,
    *,
    fields: Mapping[str, str],
) -> tuple[bytes, str]:
    boundary = f"----StatementFetch{uuid.uuid4().hex}"
    ctype = (mimetypes.guess_type(file_path.name)[0] or "application/octet-stream").replace("\r", "").replace("\n", "")
    parts: list[bytes] = []
    for k, v in fields.items():
        safe_k = str(k).replace("\\", "_").replace('"', "_").replace("\r", "").replace("\n", "")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{safe_k}"\r\n\r\n{v}\r\n'.encode("utf-8")
        )
    safe_name = file_path.name.replace("\\", "_").replace('"', "_").replace("\r", "").replace("\n", "")
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode("utf-8")
        + raw_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class AccountsLibrarySink:
    """Push verified Manifest v1 artifacts to an `accounts-library` ingest endpoint."""

    id = "accounts-library"
    deliver_on_empty = True

    def _resolve_config(self, config: Mapping[str, str] | None) -> dict[str, Any]:
        cfg = config or {}
        endpoint = (
            str(cfg.get("endpoint") or cfg.get("url") or os.environ.get("STATEMENT_FETCH_AL_URL") or "")
            .strip()
        )
        token = str(cfg.get("token") or os.environ.get("STATEMENT_FETCH_AL_TOKEN") or "").strip()
        actor = str(cfg.get("actor") or cfg.get("person") or os.environ.get("STATEMENT_FETCH_PERSON") or "").strip().lower()
        account_id = str(cfg.get("account_id") or "").strip()
        ledger_id = str(cfg.get("ledger_id") or "").strip().lower()
        channel = str(cfg.get("channel") or "push").strip().lower() or "push"
        run_id = str(cfg.get("run_id") or "").strip()
        raw_timeout = str(cfg.get("timeout") or "60").strip()
        try:
            parsed_timeout = float(raw_timeout)
        except ValueError as exc:
            raise ValueError(f"Invalid accounts-library sink timeout: {raw_timeout!r}") from exc
        if not math.isfinite(parsed_timeout):
            raise ValueError(f"Invalid accounts-library sink timeout: {raw_timeout!r}")
        timeout_s = max(1.0, parsed_timeout)
        return {
            "endpoint": endpoint,
            "token": token,
            "actor": actor,
            "account_id": account_id,
            "ledger_id": ledger_id,
            "channel": channel,
            "run_id": run_id,
            "timeout_s": timeout_s,
        }

    def validate_config(self, config: Mapping[str, str] | None = None) -> None:
        resolved = self._resolve_config(config)
        if not resolved["endpoint"]:
            raise ValueError(
                "AccountsLibrarySink requires an endpoint via --sink-opt endpoint=... or STATEMENT_FETCH_AL_URL."
            )
        _require_https_or_loopback(resolved["endpoint"], label="accounts-library ingest endpoint")
        if len(resolved["token"]) < MIN_TOKEN_LEN:
            raise ValueError(
                f"AccountsLibrarySink requires a bearer token (>= {MIN_TOKEN_LEN} chars) via --sink-opt token=... or STATEMENT_FETCH_AL_TOKEN."
            )

    def deliver(
        self,
        manifest_path: Path,
        *,
        config: Mapping[str, str] | None = None,
        dry_run: bool = False,
    ) -> SinkResult:
        resolved = self._resolve_config(config)
        self.validate_config(config)
        _resolved_manifest, manifest, verified_items, verify_errors = iter_verified_manifest_artifacts(
            manifest_path,
            verify_sha256=True,
        )
        provider = str(manifest.get("provider") or "").strip().lower()
        artifacts = manifest.get("artifacts") or []

        delivered: list[str] = []
        skipped: list[str] = []
        failed: list[dict[str, str]] = []
        responses: list[dict[str, Any]] = []
        created_count = 0
        duplicate_count = 0
        ingested_docs: list[dict[str, Any]] = []

        for err in verify_errors:
            if err.get("code") == "invalid":
                skipped.append(err["name"])
            else:
                failed.append({"name": err["name"], "error": err["error"]})

        if failed:
            return SinkResult(
                sink_id=self.id,
                ok=False,
                status="verification_error",
                delivered=(),
                failed=tuple(failed),
                skipped=tuple(skipped),
                details={
                    "endpoint": resolved["endpoint"],
                    "responses": [],
                    "created_count": 0,
                    "duplicate_count": 0,
                },
            )

        for item in verified_items:
            name = item.name
            src = item.path
            expected_sha = item.sha256
            entry = item.entry
            file_size = src.stat().st_size
            if file_size > MAX_UPLOAD_BYTES:
                failed.append({
                    "name": name or src.name,
                    "error": f"file exceeds {MAX_UPLOAD_BYTES} byte upload limit ({file_size} bytes)",
                })
                continue
            if dry_run:
                delivered.append(name or src.name)
                continue

            raw_bytes = src.read_bytes()
            if len(raw_bytes) > MAX_UPLOAD_BYTES:
                failed.append({
                    "name": name or src.name,
                    "error": f"file exceeds {MAX_UPLOAD_BYTES} byte upload limit ({len(raw_bytes)} bytes)",
                })
                continue
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if not hmac.compare_digest(actual_sha, expected_sha):
                failed.append({"name": name or src.name, "error": "sha256 mismatch"})
                continue
            prov_payload = dict(entry)
            prov_payload.setdefault("tool", "statement-fetch")
            if provider and not prov_payload.get("provider"):
                prov_payload["provider"] = provider
            if resolved["run_id"]:
                prov_payload["run_id"] = resolved["run_id"]

            fields: dict[str, str] = {
                "provider": str(prov_payload.get("provider") or provider or "statement-fetch"),
                "channel": resolved["channel"],
                "provenance": json.dumps(prov_payload, ensure_ascii=False),
            }
            if resolved["run_id"]:
                fields["run_id"] = resolved["run_id"]
            period = str(entry.get("period") or "").strip()
            if period:
                fields["period"] = period
            if resolved["account_id"]:
                fields["account_id"] = resolved["account_id"]
            if resolved["ledger_id"]:
                fields["ledger_id"] = resolved["ledger_id"]

            body, content_type = _encode_multipart(src, raw_bytes, fields=fields)
            headers: dict[str, str] = {
                "Authorization": f"Bearer {resolved['token']}",
                "Content-Type": content_type,
                "Accept": "application/json",
            }
            if resolved["actor"]:
                headers["X-AL-Actor"] = resolved["actor"]

            req = urllib.request.Request(resolved["endpoint"], data=body, headers=headers, method="POST")
            try:
                with _NO_REDIRECT_OPENER.open(req, timeout=resolved["timeout_s"]) as resp:
                    http_status = int(resp.status)
                    resp_text = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                failed.append({
                    "name": name or src.name,
                    "error": f"HTTP {exc.code}: {exc.reason}" + (f" ({err_body})" if err_body else ""),
                })
                continue
            except Exception as exc:
                failed.append({"name": name or src.name, "error": str(exc) or exc.__class__.__name__})
                continue

            try:
                parsed = json.loads(resp_text) if resp_text.strip() else {}
            except ValueError:
                parsed = {"raw": resp_text[:300]}

            if 200 <= http_status < 300 and isinstance(parsed, dict) and parsed.get("status") in ("created", "duplicate", "ok"):
                resp_status = str(parsed.get("status") or "")
                delivered.append(name or src.name)
                if resp_status == "duplicate":
                    duplicate_count += 1
                else:
                    created_count += 1
                doc_obj = parsed.get("document")
                if isinstance(doc_obj, dict) and str(doc_obj.get("document_id") or "").strip():
                    ingested_docs.append({
                        "document_id": str(doc_obj.get("document_id") or ""),
                        "filename": str(doc_obj.get("filename") or name or src.name),
                        "account_id": str(doc_obj.get("account_id") or ""),
                        "owner_scope": str(doc_obj.get("owner_scope") or ""),
                        "artifact_family": str(doc_obj.get("artifact_family") or ""),
                        "created": resp_status != "duplicate",
                    })
                responses.append({"name": name or src.name, "http_status": http_status, "status": resp_status})
            else:
                failed.append({
                    "name": name or src.name,
                    "error": f"unexpected response HTTP {http_status}: {parsed}",
                })

        ok = not failed
        status = "dry_run" if (dry_run and ok) else ("uploaded" if ok else ("partial" if delivered else "failed"))

        complete_info: dict[str, Any] | None = None
        if not dry_run:
            manifest_errors = [str(e) for e in (manifest.get("errors") or [])]
            sink_errors = [f"{f.get('name', '')}: {f.get('error', '')}" for f in failed]
            all_errors = manifest_errors + sink_errors
            manifest_skipped = list(manifest.get("skipped") or [])
            raw_coverage = manifest.get("coverage")
            manifest_coverage: dict[str, Any] = raw_coverage if isinstance(raw_coverage, dict) else {}
            art_ids: list[str] = []
            for entry in artifacts:
                if isinstance(entry, dict):
                    aid = str(entry.get("artifact_id") or "").strip()
                    if aid and aid not in art_ids:
                        art_ids.append(aid)
            for s in manifest_skipped:
                if isinstance(s, dict):
                    aid = str(s.get("artifact") or "").strip()
                    if aid and aid not in art_ids:
                        art_ids.append(aid)
            for aid in manifest_coverage:
                aid_s = str(aid).strip()
                if aid_s and aid_s not in art_ids:
                    art_ids.append(aid_s)

            has_unexhausted = any(
                isinstance(v, dict) and (v.get("exhausted") is False or bool(v.get("truncated_reason")))
                for v in manifest_coverage.values()
            )
            if manifest.get("status"):
                manifest_status = str(manifest["status"])
                if all_errors and not delivered:
                    manifest_status = "error"
                elif manifest_status in ("ok", "empty") and all_errors:
                    manifest_status = "partial"
                elif manifest_status in ("ok", "empty") and has_unexhausted:
                    manifest_status = "partial"
            elif all_errors and delivered:
                manifest_status = "partial"
            elif all_errors:
                manifest_status = "error"
            elif has_unexhausted:
                manifest_status = "partial"
            elif not delivered:
                manifest_status = "empty"
            else:
                manifest_status = "ok"

            # Keep the original manifest intact for retry. Older collectors also
            # need a safe projection when a transfer failed before completion.
            failed_names = {failure["name"] for failure in failed}
            failed_ids = {
                str(item.entry.get("artifact_id") or "").strip()
                for item in verified_items if item.name in failed_names
            }
            if failed and (not failed_ids or "" in failed_ids):
                failed_ids = set(art_ids)
            if failed:
                manifest_coverage = {
                    key: value for key, value in manifest_coverage.items() if key not in failed_ids
                }
            complete_url = f"{resolved['endpoint'].rstrip('/')}/complete"
            complete_payload: dict[str, Any] = {
                "run_id": resolved["run_id"],
                "provider": provider,
                "channel": resolved["channel"],
                "requested_from": str(manifest.get("period_start") or ""),
                "requested_to": str(manifest.get("period_end") or ""),
                "artifacts": art_ids,
                "status": manifest_status,
                "ingested_count": created_count,
                "created_count": created_count,
                "duplicate_count": duplicate_count,
                "documents": ingested_docs,
                "coverage": manifest_coverage,
                "delivery_failed": bool(failed),
                "failed_artifacts": sorted(failed_ids),
                "errors": all_errors,
                "skipped": manifest_skipped,
            }
            if resolved["account_id"]:
                complete_payload["account_id"] = resolved["account_id"]
            if resolved["ledger_id"]:
                complete_payload["ledger_id"] = resolved["ledger_id"]
            manifest_timings = manifest.get("timings_s")
            if isinstance(manifest_timings, dict) and manifest_timings:
                complete_payload["timings_s"] = manifest_timings
            manifest_diagnostics = manifest.get("diagnostics")
            if isinstance(manifest_diagnostics, dict) and manifest_diagnostics:
                complete_payload["diagnostics"] = manifest_diagnostics
            manifest_observed = manifest.get("observed")
            if isinstance(manifest_observed, dict) and manifest_observed:
                complete_payload["observed"] = manifest_observed
            complete_headers: dict[str, str] = {
                "Authorization": f"Bearer {resolved['token']}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            if resolved["actor"]:
                complete_headers["X-AL-Actor"] = resolved["actor"]
            complete_req = urllib.request.Request(
                complete_url,
                data=json.dumps(complete_payload, ensure_ascii=False).encode("utf-8"),
                headers=complete_headers,
                method="POST",
            )
            try:
                with _NO_REDIRECT_OPENER.open(complete_req, timeout=resolved["timeout_s"]) as c_resp:
                    c_status = int(c_resp.status)
                    c_text = c_resp.read().decode("utf-8", errors="replace")
                try:
                    c_parsed = json.loads(c_text) if c_text.strip() else {}
                except ValueError:
                    c_parsed = {"raw": c_text[:300]}
                complete_info = {"ok": 200 <= c_status < 300, "http_status": c_status, "body": c_parsed}
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    complete_info = {"ok": True, "http_status": 404, "compat": "not_supported"}
                else:
                    err_body = ""
                    try:
                        err_body = exc.read().decode("utf-8", errors="replace")[:300]
                    except Exception:
                        pass
                    complete_info = {
                        "ok": False,
                        "http_status": int(exc.code),
                        "error": f"HTTP {exc.code}: {exc.reason}" + (f" ({err_body})" if err_body else ""),
                    }
            except Exception as exc:
                complete_info = {"ok": False, "error": str(exc) or exc.__class__.__name__}

            if complete_info and not complete_info.get("ok"):
                failed.append({
                    "name": "_complete",
                    "error": str(complete_info.get("error") or "complete failed"),
                })
                ok = False
                status = "partial" if delivered else "failed"

        details: dict[str, Any] = {
            "endpoint": resolved["endpoint"],
            "responses": responses,
            "created_count": created_count,
            "duplicate_count": duplicate_count,
        }
        if complete_info is not None:
            details["complete"] = complete_info

        return SinkResult(
            sink_id=self.id,
            ok=ok,
            status=status,
            delivered=tuple(delivered),
            failed=tuple(failed),
            skipped=tuple(skipped),
            details=details,
        )
