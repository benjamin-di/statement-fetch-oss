"""Atomic `0600` isolated staging, portable manifest I/O, and filename sanitization."""
from __future__ import annotations

import errno
import hashlib
import importlib.metadata
import json
import os
import re
import secrets
import tempfile
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal

from ._contracts import (
    API_VERSION,
    MANIFEST_SCHEMA_VERSION,
    Artifact,
    ProviderSpec,
    ValidationResult,
    ValidatorFn,
)

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}$")
_RESERVED_STAGE_NAMES = frozenset({"manifest.json"})
_EXHAUSTED_SKIP_EXACT = frozenset({"empty"})
_EXHAUSTED_SKIP_PREFIXES = (
    "already_held:",
    "empty:",
    "existing:",
    "filtered_out:",
)
_CANONICAL_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_CANONICAL_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_CANONICAL_QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$")


def _check_authoritative_period(period: str, val: ValidationResult) -> str:
    """Verify authoritative `statement_to`/`statement_from` against canonical `period` tags.

    Returns an empty string when matching or inapplicable, or a `period_mismatch:...` error string.
    Observed transaction dates (`date_from`/`date_to`) are intentionally never checked here.
    """
    if not val.valid:
        return ""
    auth_raw = (val.statement_to or val.statement_from or "").strip()
    if not auth_raw or not _CANONICAL_ISO_DATE_RE.fullmatch(auth_raw):
        return ""
    p = (period or "").strip()
    if _CANONICAL_MONTH_RE.fullmatch(p):
        if auth_raw[:7] != p:
            return f"period_mismatch:{p}:got_{auth_raw}"
        return ""
    m_q = _CANONICAL_QUARTER_RE.fullmatch(p)
    if m_q:
        expected_ym = f"{int(m_q.group(1)):04d}-{int(m_q.group(2)) * 3:02d}"
        if auth_raw[:7] != expected_ym:
            return f"period_mismatch:{p}:got_{auth_raw}"
        return ""
    if _CANONICAL_ISO_DATE_RE.fullmatch(p):
        if auth_raw != p:
            return f"period_mismatch:{p}:got_{auth_raw}"
        return ""
    return ""


def _normalize_existing_key(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    return Path(raw).name.lower()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def open_private_exclusive(path: Path) -> BinaryIO:
    """Create and open a new file atomically with `0o600` permissions from birth (no umask exposure window)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def write_private_text_atomic(dest: Path, text: str) -> None:
    """Atomically write UTF-8 text to `dest` via an exclusive `0o600` temp file."""
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.part"
    try:
        with open_private_exclusive(tmp) as wf:
            wf.write(text.encode("utf-8"))
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def publish_exclusive_file(tmp: Path, dest: Path) -> None:
    """Publish `tmp` to `dest` without overwriting an existing `dest`.

    Uses `os.link(tmp, dest)` + unlink on POSIX filesystems that support hardlinks,
    falling back to `O_CREAT|O_EXCL` copy (at `0o600`) on filesystems without hardlink
    support (e.g. exFAT, SMB, FUSE). Raises `FileExistsError` if `dest` already exists.
    """
    try:
        os.link(tmp, dest)
        tmp.unlink(missing_ok=True)
        return
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTSUP, errno.EACCES):
            raise
    # Fallback for filesystems without hardlink support: exclusive create + stream copy.
    try:
        with tmp.open("rb") as rf, open_private_exclusive(dest) as wf:
            while True:
                chunk = rf.read(65536)
                if not chunk:
                    break
                wf.write(chunk)
    except FileExistsError:
        raise
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    tmp.unlink(missing_ok=True)


def sanitize_filename(name: str) -> str:
    """Normalize a filename into a portable ASCII basename while preserving its extension."""
    base = Path(name).name
    if not base or base in (".", ".."):
        raise ValueError(f"Unsafe staged filename: {name!r}")
    p = Path(base)
    raw_stem = p.stem if p.suffix else base
    raw_ext = p.suffix.lower() if p.suffix else ""
    clean_ext = re.sub(r"[^a-z0-9]", "", raw_ext.lstrip("."))
    ext = f".{clean_ext[:16]}" if clean_ext else ""
    clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_stem).strip("._-")
    if not clean_stem:
        digest = hashlib.sha256(base.encode("utf-8", errors="replace")).hexdigest()[:10]
        clean_stem = f"artifact-{digest}"
    max_stem = 180 - len(ext)
    candidate = f"{clean_stem[:max_stem]}{ext}"
    if candidate.lower() in _RESERVED_STAGE_NAMES or candidate.startswith(".manifest"):
        raise ValueError(f"Reserved staged filename: {name!r}")
    if not _SAFE_FILENAME_RE.fullmatch(candidate):
        raise ValueError(f"Unsafe staged filename: {name!r}")
    return candidate


class Stage:
    """Isolated per-run staging directory producing a portable, atomic `manifest.json`."""

    def __init__(
        self,
        provider_id: str,
        stage_dir: Path | None = None,
        *,
        spec: ProviderSpec | None = None,
        skip_existing: bool = False,
        existing_keys: Iterable[str] = (),
    ) -> None:
        self.provider_id = provider_id
        self.spec = spec
        self._skip_existing = bool(skip_existing)
        self._existing_keys: set[str] = set()
        self.add_existing_keys(existing_keys)
        self.owns_dir = stage_dir is None
        if stage_dir is None:
            raw = Path(tempfile.mkdtemp(prefix=f"sf-{provider_id}-"))
            os.chmod(raw, 0o700)
            self.root = raw.resolve()
        else:
            if stage_dir.is_symlink():
                raise ValueError(f"Refusing to use symlink stage directory: {stage_dir}")
            stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(stage_dir, 0o700)
            self.root = stage_dir.resolve()
        self._artifacts: list[Artifact] = []
        self._skipped: list[dict[str, str]] = []
        self._errors: list[str] = []
        self._errored_artifacts: set[str] = set()
        self._has_global_error: bool = False
        self._coverage: dict[str, dict[str, Any]] = {}
        self._unexhausted_skips: dict[str, str] = {}
        self._status: Literal["ok", "empty", "partial", "error"] | None = None
        self._diagnostics: Any = None

    def attach_diagnostics(self, recorder: Any) -> None:
        """Attach an optional `DiagnosticRecorder` to capture provider `stage.note(...)` milestones."""
        self._diagnostics = recorder

    def note(self, step: str, detail: str = "") -> None:
        """Record an optional redacted diagnostic milestone when a recorder is attached."""
        rec = self._diagnostics
        if rec is not None and hasattr(rec, "record"):
            rec.record(step, detail=detail)

    def add_existing_keys(self, keys: Iterable[str]) -> None:
        """Register known-existing artifact basenames for fetch-time skipping."""
        for key in keys:
            norm = _normalize_existing_key(key)
            if norm:
                self._existing_keys.add(norm)

    def is_known_existing(self, filename: str) -> bool:
        """Return True when `filename`'s basename matches a known-existing key (case-insensitive)."""
        if not self._existing_keys:
            return False
        norm = _normalize_existing_key(filename)
        if not norm:
            return False
        if norm in self._existing_keys:
            return True
        try:
            safe = sanitize_filename(filename).lower()
        except ValueError:
            return False
        return safe in self._existing_keys

    def skip_known_existing(self, artifact_id: str, filename: str) -> bool:
        """Record an exhausted `already_held:<basename>` skip and return True if `filename` is known existing."""
        if not self.is_known_existing(filename):
            return False
        self.skip(artifact_id, f"already_held:{Path(filename).name}", exhausted=True)
        return True

    @property
    def artifacts(self) -> tuple[Artifact, ...]:
        return tuple(self._artifacts)

    @property
    def skipped(self) -> tuple[dict[str, str], ...]:
        return tuple(self._skipped)

    @property
    def errors(self) -> tuple[str, ...]:
        return tuple(self._errors)

    @property
    def coverage(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._coverage.items()}

    def add(
        self,
        src: Path,
        *,
        artifact_id: str,
        kind: str,
        period: str,
        filename: str | None = None,
        currency: str = "",
        meta: Mapping[str, str] | None = None,
        validator: ValidatorFn | None = None,
        move: bool = True,
        content_addressed: bool | None = None,
    ) -> Artifact:
        raw_src = Path(src)
        if raw_src.is_symlink():
            raise ValueError(f"Refusing to stage symlink source: {src}")
        src_path = raw_src.resolve()
        if not src_path.is_file():
            raise FileNotFoundError(f"Source artifact not found: {src}")
        safe_name = sanitize_filename(filename or src_path.name)
        raw_dest = self.root / safe_name
        if raw_dest.is_symlink():
            raise ValueError(f"Refusing to stage over symlink destination: {safe_name!r}")
        dest = raw_dest.resolve()
        if dest.parent != self.root:
            raise ValueError(f"Staged path escapes stage root: {safe_name!r}")
        if dest.exists():
            if self._skip_existing and not any(a.name == safe_name for a in self._artifacts):
                reused = self.reuse_existing(
                    safe_name,
                    artifact_id=artifact_id,
                    kind=kind,
                    period=period,
                    currency=currency,
                    meta=meta,
                    validator=validator,
                    content_addressed=content_addressed,
                )
                if reused is not None:
                    if move and src_path != dest:
                        src_path.unlink(missing_ok=True)
                    return reused
            else:
                raise FileExistsError(f"Staged artifact already exists (refusing overwrite): {safe_name!r}")

        eff_validator = validator
        eff_content_addressed: bool | None = content_addressed
        if self.spec is not None:
            amap = self.spec.artifact_map()
            if artifact_id not in amap:
                raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
            if eff_content_addressed is None:
                eff_content_addressed = amap[artifact_id].content_addressed
            if eff_validator is None:
                eff_validator = amap[artifact_id].validator

        # Single-pass atomic copy + SHA-256 into an exclusive 0o600 temp file preserving extension before validation.
        tmp = self.root / f".part-{os.getpid()}-{secrets.token_hex(6)}-{safe_name}"
        h = hashlib.sha256()
        size_bytes = 0
        try:
            with src_path.open("rb") as rf, open_private_exclusive(tmp) as wf:
                while True:
                    chunk = rf.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
                    wf.write(chunk)
                    size_bytes += len(chunk)
            val = eff_validator(tmp) if eff_validator is not None else ValidationResult(valid=size_bytes > 0)
            period_err = _check_authoritative_period(period, val)
            if period_err:
                val = ValidationResult(
                    valid=False,
                    kind=val.kind,
                    rows=val.rows,
                    date_from=val.date_from,
                    date_to=val.date_to,
                    statement_from=val.statement_from,
                    statement_to=val.statement_to,
                    currency=val.currency,
                    error=period_err,
                )
            publish_exclusive_file(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

        if move and src_path != dest:
            src_path.unlink(missing_ok=True)

        art = Artifact(
            artifact_id=artifact_id,
            path=dest,
            name=safe_name,
            sha256=h.hexdigest(),
            bytes=size_bytes,
            provider=self.provider_id,
            kind=kind,
            period=period,
            currency=currency or val.currency,
            valid=val.valid,
            error=val.error,
            observed_start=val.date_from,
            observed_end=val.date_to,
            meta={str(k): str(v) for k, v in (meta or {}).items() if str(v)},
            content_addressed=eff_content_addressed,
            rows=val.rows if val.rows is not None else None,
        )
        self._artifacts.append(art)
        if not val.valid:
            self._errored_artifacts.add(artifact_id)
            self._errors.append(f"{safe_name}: {val.error or 'validation failed'}")
        return art

    def reuse_existing(
        self,
        filename: str,
        *,
        artifact_id: str,
        kind: str,
        period: str,
        currency: str = "",
        meta: Mapping[str, str] | None = None,
        validator: ValidatorFn | None = None,
        content_addressed: bool | None = None,
    ) -> Artifact | None:
        """Validate and register an already-staged file in `stage.root` (for `--skip-existing` reruns)."""
        safe_name = sanitize_filename(filename)
        if self.spec is not None and artifact_id not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        for existing in self._artifacts:
            if existing.name == safe_name:
                if existing.artifact_id != artifact_id:
                    raise FileExistsError(
                        f"Staged artifact {safe_name!r} already registered for artifact_id {existing.artifact_id!r}, "
                        f"cannot reuse for {artifact_id!r}"
                    )
                return existing
        raw_dest = self.root / safe_name
        if raw_dest.is_symlink():
            return None
        dest = raw_dest.resolve()
        if dest.parent != self.root or not dest.is_file():
            return None
        eff_validator = validator
        eff_content_addressed: bool | None = content_addressed
        if self.spec is not None:
            amap = self.spec.artifact_map()
            if artifact_id not in amap:
                raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
            if eff_content_addressed is None:
                eff_content_addressed = amap[artifact_id].content_addressed
            if eff_validator is None:
                eff_validator = amap[artifact_id].validator
        size_bytes = dest.stat().st_size
        val = eff_validator(dest) if eff_validator is not None else ValidationResult(valid=size_bytes > 0)
        period_err = _check_authoritative_period(period, val)
        if not val.valid or period_err:
            # Remove the invalid prior staged file so the provider can re-download and re-stage cleanly.
            dest.unlink(missing_ok=True)
            return None
        art = Artifact(
            artifact_id=artifact_id,
            path=dest,
            name=safe_name,
            sha256=sha256_file(dest),
            bytes=size_bytes,
            provider=self.provider_id,
            kind=kind,
            period=period,
            currency=currency or val.currency,
            valid=True,
            observed_start=val.date_from,
            observed_end=val.date_to,
            meta={str(k): str(v) for k, v in (meta or {}).items() if str(v)},
            content_addressed=eff_content_addressed,
            rows=val.rows if val.rows is not None else None,
        )
        self._artifacts.append(art)
        return art

    def add_bytes(
        self,
        data: bytes,
        *,
        artifact_id: str,
        kind: str,
        period: str,
        filename: str,
        currency: str = "",
        meta: Mapping[str, str] | None = None,
        validator: ValidatorFn | None = None,
    ) -> Artifact:
        """Stage in-memory bytes atomically with `0o600` permissions, SHA-256 hashing, and validation."""
        safe_name = sanitize_filename(filename)
        tmp = self.root / f".{safe_name}.{os.getpid()}.{secrets.token_hex(6)}.src"
        try:
            with open_private_exclusive(tmp) as wf:
                wf.write(data)
            return self.add(
                tmp,
                artifact_id=artifact_id,
                kind=kind,
                period=period,
                filename=safe_name,
                currency=currency,
                meta=meta,
                validator=validator,
                move=True,
            )
        finally:
            tmp.unlink(missing_ok=True)

    def rename_artifact(
        self,
        old_name: str,
        new_filename: str,
        *,
        meta_updates: Mapping[str, str] | None = None,
    ) -> Artifact | None:
        """Atomically rename an already-staged artifact and optionally update its `meta`."""
        safe_new = sanitize_filename(new_filename)
        for idx, art in enumerate(self._artifacts):
            if art.name != old_name:
                continue
            raw_new = self.root / safe_new
            if raw_new.is_symlink():
                raise ValueError(f"Refusing to rename over symlink destination: {safe_new!r}")
            new_path = raw_new.resolve()
            if new_path.parent != self.root:
                raise ValueError(f"Renamed path escapes stage root: {safe_new!r}")
            if new_path != art.path:
                if new_path.exists():
                    raise FileExistsError(f"Cannot rename onto existing artifact: {safe_new!r}")
                publish_exclusive_file(art.path, new_path)
            merged_meta = dict(art.meta)
            if meta_updates:
                for k, v in meta_updates.items():
                    if str(v):
                        merged_meta[str(k)] = str(v)
                    else:
                        merged_meta.pop(str(k), None)
            updated = Artifact(
                artifact_id=art.artifact_id,
                path=new_path,
                name=safe_new,
                sha256=art.sha256,
                bytes=art.bytes,
                provider=art.provider,
                kind=art.kind,
                period=art.period,
                currency=art.currency,
                valid=art.valid,
                error=art.error,
                observed_start=art.observed_start,
                observed_end=art.observed_end,
                meta=merged_meta,
                content_addressed=art.content_addressed,
                rows=art.rows,
            )
            self._artifacts[idx] = updated
            return updated
        return None

    def skip(self, artifact_id: str, reason: str, *, exhausted: bool | None = None) -> None:
        if self.spec is not None and artifact_id not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        self._skipped.append({"artifact": artifact_id, "reason": reason})
        if exhausted is None:
            norm = str(reason or "").strip()
            is_exhausted = norm in _EXHAUSTED_SKIP_EXACT or norm.startswith(_EXHAUSTED_SKIP_PREFIXES)
        else:
            is_exhausted = bool(exhausted)
        if not is_exhausted:
            self._unexhausted_skips.setdefault(artifact_id, reason)

    def error(self, message: str, *, artifact_id: str | None = None) -> None:
        aid = str(artifact_id).strip() if artifact_id is not None else ""
        if aid:
            if self.spec is not None and aid not in self.spec.artifact_map():
                raise ValueError(f"Undeclared artifact_id {aid!r} for provider {self.spec.id!r}")
            self._errored_artifacts.add(aid)
        else:
            self._has_global_error = True
        self._errors.append(message)

    def _apply_coverage_poisoning(self) -> None:
        """Monotonically clamp errored and unexhausted-skip coverage entries to exhausted=False."""
        for aid, entry in self._coverage.items():
            if not isinstance(entry, dict):
                continue
            if self._has_global_error or aid in self._errored_artifacts:
                entry["exhausted"] = False
                if not entry.get("truncated_reason"):
                    entry["truncated_reason"] = "provider_error"
            if aid in self._unexhausted_skips:
                entry["exhausted"] = False
                if not entry.get("truncated_reason"):
                    entry["truncated_reason"] = self._unexhausted_skips[aid]

    def _compute_status(self) -> Literal["ok", "empty", "partial", "error"]:
        has_valid = any(a.valid for a in self._artifacts)
        has_unexhausted = any(
            isinstance(c, dict) and (c.get("exhausted") is False or bool(c.get("truncated_reason")))
            for c in self._coverage.values()
        )
        if self._errors and has_valid:
            return "partial"
        if self._errors:
            return "error"
        if has_unexhausted:
            return "partial"
        if not self._artifacts:
            return "empty"
        return "ok"

    def finalize(
        self,
        requested_artifacts: tuple[str, ...] | list[str],
        period_start: date | None,
        period_end: date | None,
    ) -> Literal["ok", "empty", "partial", "error"]:
        """Finalize requested-artifact accounting, monotonic error poisoning, and run outcome status."""
        accounted = (
            {a.artifact_id for a in self._artifacts}
            | {s.get("artifact", "") for s in self._skipped}
            | set(self._coverage.keys())
            | self._errored_artifacts
        )
        for req_art in requested_artifacts:
            if req_art not in accounted:
                self.error(
                    f"Requested artifact {req_art!r} was neither staged nor skipped by provider.",
                    artifact_id=req_art,
                )
        self.ensure_default_coverage(
            requested_artifacts,
            period_start,
            period_end,
            has_errors=bool(self._errors),
        )
        self._apply_coverage_poisoning()
        status = self._compute_status()
        self._status = status
        return status

    def record_coverage(
        self,
        artifact_id: str,
        *,
        covered_from: str = "",
        covered_to: str = "",
        exhausted: bool = True,
        truncated_reason: str = "",
    ) -> None:
        if self.spec is not None and str(artifact_id) not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        entry: dict[str, Any] = {
            "covered_from": str(covered_from or ""),
            "covered_to": str(covered_to or ""),
            "exhausted": bool(exhausted),
        }
        if truncated_reason:
            entry["truncated_reason"] = str(truncated_reason)
        self._coverage[str(artifact_id)] = entry

    def ensure_default_coverage(
        self,
        requested_artifacts: tuple[str, ...] | list[str],
        period_start: date | None,
        period_end: date | None,
        *,
        has_errors: bool = False,
    ) -> None:
        """Synthesize default coverage entries for any requested artifact not already recorded."""
        if period_start is None or period_end is None:
            return
        cov_from = period_start.isoformat()
        cov_to = period_end.isoformat()
        for art_id in requested_artifacts:
            key = str(art_id).strip()
            if not key or key in self._coverage:
                continue
            key_errored = (
                self._has_global_error
                or key in self._errored_artifacts
                or (has_errors and not self._errored_artifacts)
            )
            if not key_errored and key in self._unexhausted_skips:
                staged_for_key = any(a.artifact_id == key and a.valid for a in self._artifacts)
                self.record_coverage(
                    key,
                    covered_from=(cov_from if staged_for_key else ""),
                    covered_to=(cov_to if staged_for_key else ""),
                    exhausted=False,
                    truncated_reason=self._unexhausted_skips[key],
                )
                continue
            self.record_coverage(
                key,
                covered_from=cov_from,
                covered_to=cov_to,
                exhausted=(not key_errored),
                truncated_reason=("provider_error" if key_errored else ""),
            )

    def to_manifest_payload(
        self,
        *,
        timings_s: dict[str, float] | None = None,
        period_start: date | None = None,
        period_end: date | None = None,
        requested_artifacts: tuple[str, ...] | list[str] | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Finalize coverage/status and build the canonical Manifest v1 payload dict."""
        if period_start is not None and period_end is not None:
            default_arts: list[str] = []
            if requested_artifacts is not None:
                default_arts.extend(str(a) for a in requested_artifacts if str(a).strip())
            else:
                for art in self._artifacts:
                    if art.artifact_id and art.artifact_id not in default_arts:
                        default_arts.append(art.artifact_id)
                for sk in self._skipped:
                    aid = str(sk.get("artifact") or "").strip()
                    if aid and aid not in default_arts:
                        default_arts.append(aid)
            if default_arts:
                self.ensure_default_coverage(
                    default_arts,
                    period_start,
                    period_end,
                    has_errors=bool(self._errors),
                )
        self._apply_coverage_poisoning()
        status = self._compute_status()
        self._status = status
        try:
            tool_version = importlib.metadata.version("statement-fetch")
        except importlib.metadata.PackageNotFoundError:
            tool_version = "0.0.0-dev"
        payload: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "api_version": API_VERSION,
            "tool_version": tool_version,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "provider": self.provider_id,
            "status": status,
            "artifacts": [a.to_manifest_dict() for a in self._artifacts],
            "skipped": list(self._skipped),
            "errors": list(self._errors),
            "coverage": dict(self.coverage),
            "timings_s": dict(timings_s or {}),
        }
        if diagnostics:
            payload["diagnostics"] = dict(diagnostics)
        if period_start is not None:
            payload["period_start"] = period_start.isoformat()
        if period_end is not None:
            payload["period_end"] = period_end.isoformat()
        return payload

    def write_manifest(
        self,
        *,
        timings_s: dict[str, float] | None = None,
        period_start: date | None = None,
        period_end: date | None = None,
        requested_artifacts: tuple[str, ...] | list[str] | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> Path:
        manifest_path = self.root / "manifest.json"
        payload = self.to_manifest_payload(
            timings_s=timings_s,
            period_start=period_start,
            period_end=period_end,
            requested_artifacts=requested_artifacts,
            diagnostics=diagnostics,
        )
        write_private_text_atomic(manifest_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return manifest_path


def load_manifest(path: Path) -> tuple[Path, dict[str, Any]]:
    """Load and validate a `manifest.json`, returning `(manifest_path, payload)`."""
    target = (path / "manifest.json" if path.is_dir() else path).resolve()
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(f"Unsupported or invalid manifest: {target}")
    if not isinstance(raw.get("artifacts"), list):
        raise ValueError(f"Manifest missing artifacts list: {target}")
    return target, raw
