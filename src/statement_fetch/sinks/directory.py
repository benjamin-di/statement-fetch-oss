"""Public filesystem (`dir`) sink: atomic `0o600` SHA-256 verified export with immutable per-run manifests."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..api import (
    ManifestArtifact,
    SinkResult,
    iter_verified_manifest_artifacts,
    open_private_exclusive,
    publish_exclusive_file,
    sanitize_filename,
    sha256_file,
)


def _slug_provider(raw: object) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", str(raw or "").strip().lower()).strip("-")
    return slug[:64] or "run"


class DirectorySink:
    """Verify staged manifest artifacts, publish atomically at `0o600`, and record an immutable per-run manifest."""

    id = "dir"

    def __init__(self, dest_dir: Path | None = None) -> None:
        self._raw_dest_dir = Path(dest_dir).expanduser() if dest_dir is not None else None
        self.dest_dir = self._raw_dest_dir.resolve() if self._raw_dest_dir is not None else None

    def _resolve_dest(self, config: Mapping[str, str] | None) -> Path:
        raw = str((config or {}).get("dir") or "").strip()
        if raw:
            raw_path = Path(raw).expanduser()
            if raw_path.is_symlink():
                raise ValueError(f"DirectorySink destination symlink not allowed: {raw_path}")
            return raw_path.resolve()
        if self._raw_dest_dir is not None:
            if self._raw_dest_dir.is_symlink():
                raise ValueError(f"DirectorySink destination symlink not allowed: {self._raw_dest_dir}")
            return self._raw_dest_dir.resolve()
        if self.dest_dir is not None:
            if self.dest_dir.is_symlink():
                raise ValueError(f"DirectorySink destination symlink not allowed: {self.dest_dir}")
            return self.dest_dir
        raise ValueError("DirectorySink ('dir') requires --sink-dir or config['dir'].")

    def validate_config(self, config: Mapping[str, str] | None = None) -> None:
        dest = self._resolve_dest(config)
        if dest.is_symlink():
            raise ValueError(f"DirectorySink destination symlink not allowed: {dest}")
        if dest.exists() and not dest.is_dir():
            raise ValueError(f"DirectorySink destination is not a directory: {dest}")

    def deliver(
        self,
        manifest_path: Path,
        *,
        config: Mapping[str, str] | None = None,
        dry_run: bool = False,
    ) -> SinkResult:
        dest_dir = self._resolve_dest(config)
        if dest_dir.is_symlink():
            raise ValueError(f"DirectorySink destination symlink not allowed: {dest_dir}")
        if dest_dir.exists() and not dest_dir.is_dir():
            raise ValueError(f"DirectorySink destination is not a directory: {dest_dir}")

        # Phase 1: pre-validate ALL manifest entries before publishing any file (all-or-nothing integrity).
        _resolved_manifest, manifest, verified_items, errors = iter_verified_manifest_artifacts(
            manifest_path,
            verify_sha256=dry_run,
        )
        failed: list[dict[str, str]] = list(errors)
        planned: list[tuple[ManifestArtifact, str, Path]] = []
        seen_names: set[str] = set()

        for item in verified_items:
            try:
                safe_name = sanitize_filename(item.name)
            except ValueError as exc:
                failed.append({"name": item.name, "error": str(exc)})
                continue
            if safe_name in seen_names:
                failed.append({"name": safe_name, "error": "duplicate destination filename in manifest"})
                continue
            seen_names.add(safe_name)

            raw_target = dest_dir / safe_name
            if raw_target.is_symlink():
                failed.append({"name": safe_name, "error": "destination symlink not allowed"})
                continue
            target = raw_target.resolve()
            if target.parent != dest_dir:
                failed.append({"name": safe_name, "error": "unsafe destination filename"})
                continue
            if target.exists() and not target.is_file():
                failed.append({"name": safe_name, "error": "destination path exists and is not a regular file"})
                continue
            planned.append((item, safe_name, target))

        if failed:
            return SinkResult(
                sink_id=self.id,
                ok=False,
                status="failed",
                delivered=(),
                failed=tuple(failed),
                skipped=(),
                details={"dest_dir": str(dest_dir)},
            )

        delivered: list[str] = []
        skipped: list[str] = []
        exported_artifacts: list[dict[str, Any]] = []

        if dry_run:
            for item, safe_name, target in planned:
                if target.exists():
                    existing_sha = sha256_file(target)
                    if hmac.compare_digest(existing_sha, item.sha256):
                        skipped.append(safe_name)
                        continue
                    failed.append({"name": safe_name, "error": "destination file exists with different bytes"})
                    continue
                delivered.append(safe_name)
            ok = not failed
            return SinkResult(
                sink_id=self.id,
                ok=ok,
                status="dry_run" if ok else "failed",
                delivered=tuple(delivered),
                failed=tuple(failed),
                skipped=tuple(skipped),
                details={"dest_dir": str(dest_dir)},
            )

        if not planned:
            return SinkResult(
                sink_id=self.id,
                ok=True,
                status="empty",
                delivered=(),
                failed=(),
                skipped=(),
                details={"dest_dir": str(dest_dir)},
            )

        dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        # Phase 2a: stream + SHA-256-verify ALL planned items into exclusive 0o600 temp files and check
        # destination collisions before publishing any file (all-or-nothing integrity).
        staged_temps: list[tuple[ManifestArtifact, str, Path, Path, str]] = []
        try:
            for item, safe_name, target in planned:
                tmp = dest_dir / f".part-{os.getpid()}-{secrets.token_hex(6)}-{safe_name}"
                h = hashlib.sha256()
                try:
                    with item.path.open("rb") as rf, open_private_exclusive(tmp) as wf:
                        while True:
                            chunk = rf.read(65536)
                            if not chunk:
                                break
                            h.update(chunk)
                            wf.write(chunk)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
                actual_sha = h.hexdigest()
                if not hmac.compare_digest(actual_sha, item.sha256):
                    tmp.unlink(missing_ok=True)
                    failed.append({"name": safe_name, "error": "sha256 mismatch"})
                    continue
                if target.is_symlink() or target.exists():
                    if target.is_symlink() or not target.is_file():
                        tmp.unlink(missing_ok=True)
                        failed.append({"name": safe_name, "error": "destination path exists and is not a regular file"})
                        continue
                    existing_sha = sha256_file(target)
                    if not hmac.compare_digest(existing_sha, actual_sha):
                        tmp.unlink(missing_ok=True)
                        failed.append({"name": safe_name, "error": "destination file exists with different bytes"})
                        continue
                staged_temps.append((item, safe_name, target, tmp, actual_sha))

            if failed:
                for _item, _name, _target, tmp, _sha in staged_temps:
                    tmp.unlink(missing_ok=True)
                return SinkResult(
                    sink_id=self.id,
                    ok=False,
                    status="failed",
                    delivered=(),
                    failed=tuple(failed),
                    skipped=(),
                    details={"dest_dir": str(dest_dir)},
                )

            # Phase 2b: publish all verified temp files atomically.
            for item, safe_name, target, tmp, actual_sha in staged_temps:
                try:
                    publish_exclusive_file(tmp, target)
                except FileExistsError:
                    tmp.unlink(missing_ok=True)
                    if target.is_symlink() or not target.is_file():
                        failed.append({"name": safe_name, "error": "destination path exists and is not a regular file"})
                        continue
                    existing_sha = sha256_file(target)
                    if hmac.compare_digest(existing_sha, actual_sha):
                        skipped.append(safe_name)
                        exported_artifacts.append({**item.entry, "name": safe_name, "path": safe_name})
                        continue
                    failed.append({"name": safe_name, "error": "destination file exists with different bytes"})
                    continue
                delivered.append(safe_name)
                exported_artifacts.append({**item.entry, "name": safe_name, "path": safe_name})
        except BaseException:
            for _item, _name, _target, tmp, _sha in staged_temps:
                tmp.unlink(missing_ok=True)
            raise

        written_manifest: Path | None = None
        if not failed and exported_artifacts:
            provider_slug = _slug_provider(manifest.get("provider"))
            run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            for _attempt in range(16):
                run_id = f"{run_stamp}-{secrets.token_hex(4)}"
                candidate = dest_dir / f"manifest-{run_id}--{provider_slug}.json"
                out_payload = {
                    **manifest,
                    "run_id": run_id,
                    "delivered_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "artifacts": exported_artifacts,
                }
                out_payload.pop("stage_dir", None)
                encoded = (json.dumps(out_payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
                tmp_manifest = dest_dir / f".part-{os.getpid()}-{secrets.token_hex(6)}-{candidate.name}"
                try:
                    with open_private_exclusive(tmp_manifest) as wf:
                        wf.write(encoded)
                    publish_exclusive_file(tmp_manifest, candidate)
                    written_manifest = candidate
                    break
                except FileExistsError:
                    tmp_manifest.unlink(missing_ok=True)
                    continue
                except BaseException:
                    tmp_manifest.unlink(missing_ok=True)
                    raise
            else:
                raise RuntimeError("Unable to allocate unique manifest filename in destination directory.")

        ok = not failed
        status = "delivered" if ok else "failed"
        details: dict[str, Any] = {"dest_dir": str(dest_dir)}
        if written_manifest is not None:
            details["manifest_path"] = str(written_manifest)
        return SinkResult(
            sink_id=self.id,
            ok=ok,
            status=status,
            delivered=tuple(delivered),
            failed=tuple(failed),
            skipped=tuple(skipped),
            details=details,
        )
