"""Single unified structural validator pipeline shared by `Stage`, `inspect`, and sinks."""
from __future__ import annotations

import csv
import hmac
import io
import json
import stat
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from ._contracts import ValidationResult
from ._pdf import validate_pdf_file
from ._staging import load_manifest, sha256_file


def validate_pdf(path: Path) -> ValidationResult:
    outcome = validate_pdf_file(path)
    if not outcome.valid:
        return ValidationResult(valid=False, kind="pdf", error=outcome.error)
    if outcome.restricted:
        return ValidationResult(valid=True, kind="pdf", restricted=True)
    return ValidationResult(valid=True, kind="pdf")


def validate_csv(path: Path) -> ValidationResult:
    raw = path.read_bytes()
    if not raw.strip():
        return ValidationResult(valid=False, kind="csv", error="empty CSV file")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ValidationResult(valid=False, kind="csv", error="CSV is not valid UTF-8")
    stripped = text.lstrip()
    if stripped.startswith(("<", "{", "[")):
        return ValidationResult(valid=False, kind="csv", error="file looks like HTML/XML or JSON, not CSV")
    first_line = next((ln for ln in stripped.splitlines() if ln.strip()), "")
    delim = max((",", ";", "\t"), key=lambda d: first_line.count(d))
    if first_line.count(delim) == 0:
        return ValidationResult(valid=False, kind="csv", error="CSV header missing delimiter")
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(cell.strip() for cell in r)]
    if not rows or len(rows[0]) < 2:
        return ValidationResult(valid=False, kind="csv", error="CSV header has fewer than 2 columns")
    return ValidationResult(valid=True, kind="csv", rows=max(0, len(rows) - 1))


def validate_json(path: Path) -> ValidationResult:
    try:
        json.loads(path.read_text(encoding="utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return ValidationResult(valid=False, kind="json", error=f"invalid JSON: {exc}")
    return ValidationResult(valid=True, kind="json")


def _is_unsafe_zip_member(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    if name.startswith(("/", "\\")):
        return True
    p_posix = PurePosixPath(name)
    if p_posix.is_absolute() or ".." in p_posix.parts:
        return True
    p_win = PureWindowsPath(name)
    if p_win.is_absolute() or bool(p_win.drive) or ".." in p_win.parts:
        return True
    return False


def validate_zip(
    path: Path,
    *,
    max_entries: int = 200,
    max_uncompressed_bytes: int = 64 * 1024 * 1024,
) -> ValidationResult:
    """Validate a ZIP archive with bounded entry count, total uncompressed size, and traversal checks."""
    if not zipfile.is_zipfile(path):
        return ValidationResult(valid=False, kind="zip", error="invalid ZIP archive")
    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            if not infos:
                return ValidationResult(valid=False, kind="zip", error="empty ZIP archive")
            if len(infos) > max_entries:
                return ValidationResult(
                    valid=False,
                    kind="zip",
                    error=f"ZIP entry count {len(infos)} exceeds limit {max_entries}",
                )
            total_uncompressed = 0
            for info in infos:
                if _is_unsafe_zip_member(info.filename):
                    return ValidationResult(
                        valid=False,
                        kind="zip",
                        error=f"unsafe ZIP member path: {info.filename!r}",
                    )
                if stat.S_ISLNK(info.external_attr >> 16):
                    return ValidationResult(
                        valid=False,
                        kind="zip",
                        error=f"ZIP symlink member not allowed: {info.filename!r}",
                    )
                if info.file_size < 0 or info.compress_size < 0:
                    return ValidationResult(valid=False, kind="zip", error="negative ZIP member size")
                total_uncompressed += info.file_size
                if total_uncompressed > max_uncompressed_bytes:
                    return ValidationResult(
                        valid=False,
                        kind="zip",
                        error=f"ZIP uncompressed size {total_uncompressed} exceeds limit {max_uncompressed_bytes}",
                    )
    except (zipfile.BadZipFile, OSError) as exc:
        return ValidationResult(valid=False, kind="zip", error=f"corrupt ZIP archive: {exc}")
    return ValidationResult(valid=True, kind="zip", rows=len(infos))


@dataclass(frozen=True)
class Inspection:
    """Internal structural inspection summary used by `statement-fetch inspect`."""

    kind: str
    valid: bool
    summary: str
    error: str = ""
    rows: int = 0
    restricted: bool = False


def inspect_generic_file(path: Path) -> Inspection:
    """Inspect a local file using the exact same structural validators as `Stage`."""
    suffix = path.suffix.lower()
    size_kb = path.stat().st_size / 1024
    if suffix == ".csv":
        res = validate_csv(path)
        if not res.valid:
            return Inspection("csv", False, f"[CSV] {path.name}: INVALID ({res.error})", error=res.error)
        return Inspection("csv", True, f"[CSV] {path.name} ({res.rows} rows, {size_kb:.1f} KB)", rows=res.rows)
    if suffix == ".pdf":
        res = validate_pdf(path)
        if not res.valid:
            return Inspection("pdf", False, f"[PDF] {path.name}: INVALID ({res.error})", error=res.error)
        limit = ", encrypted, validation restricted" if res.restricted else ""
        return Inspection("pdf", True, f"[PDF] {path.name} ({size_kb:.1f} KB{limit})", restricted=res.restricted)
    if suffix == ".json":
        res = validate_json(path)
        if not res.valid:
            return Inspection("json", False, f"[JSON] {path.name}: INVALID ({res.error})", error=res.error)
        return Inspection("json", True, f"[JSON] {path.name} ({size_kb:.1f} KB)")
    if suffix == ".xlsx":
        raw = path.read_bytes()
        if not raw.startswith(b"PK\x03\x04"):
            return Inspection("xlsx", False, f"[XLSX] {path.name}: INVALID missing OOXML PK header", error="invalid XLSX header")
        return Inspection("xlsx", True, f"[XLSX] {path.name} ({size_kb:.1f} KB)")
    if suffix == ".zip":
        res = validate_zip(path)
        if not res.valid:
            return Inspection("zip", False, f"[ZIP] {path.name}: INVALID ({res.error})", error=res.error)
        return Inspection("zip", True, f"[ZIP] {path.name} ({res.rows} entries, {size_kb:.1f} KB)", rows=res.rows)
    if suffix == ".xml":
        try:
            ET.fromstring(path.read_bytes())
        except ET.ParseError:
            return Inspection("xml", False, f"[XML] {path.name}: INVALID XML payload", error="invalid XML")
        return Inspection("xml", True, f"[XML] {path.name} ({size_kb:.1f} KB)")
    if suffix in (".png", ".jpg", ".jpeg", ".webp", ".heic"):
        return Inspection("image", True, f"[Image] {path.name} ({size_kb:.1f} KB)")
    return Inspection("other", True, f"[File] {path.name} ({size_kb:.1f} KB)")


@dataclass(frozen=True)
class ManifestArtifact:
    """Verified manifest artifact entry resolved safely inside its staging directory."""

    name: str
    path: Path
    sha256: str
    entry: dict[str, Any]


def iter_verified_manifest_artifacts(
    manifest_path: Path,
    *,
    verify_sha256: bool = True,
) -> tuple[Path, dict[str, Any], list[ManifestArtifact], list[dict[str, str]]]:
    """Load `manifest.json` and validate all entries (relative non-symlink containment, `valid=True`, optional SHA-256).

    Returns `(resolved_manifest_path, manifest_payload, verified_items, errors)`.
    """
    resolved_mp, mdata = load_manifest(manifest_path)
    stage_root = resolved_mp.parent.resolve()
    artifacts = mdata.get("artifacts") or []
    verified: list[ManifestArtifact] = []
    errors: list[dict[str, str]] = []
    for idx, entry in enumerate(artifacts):
        if not isinstance(entry, dict):
            errors.append({"name": f"artifacts[{idx}]", "error": "malformed manifest artifact entry"})
            continue
        name = str(entry.get("name") or "")
        raw_rel = str(entry.get("path") or name)
        label = name or raw_rel or f"artifacts[{idx}]"
        if entry.get("valid") is not True:
            errors.append({"name": label, "code": "invalid", "error": str(entry.get("error") or "artifact marked invalid")})
            continue
        expected_sha = str(entry.get("sha256") or "").strip().lower()
        if not expected_sha:
            errors.append({"name": label, "error": "manifest missing sha256"})
            continue
        if not raw_rel or "\x00" in raw_rel:
            errors.append({"name": label, "error": "invalid artifact path"})
            continue
        rel_path = Path(raw_rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            errors.append({"name": label, "error": "artifact path outside manifest directory (must be relative)"})
            continue
        raw_src = stage_root / rel_path
        if raw_src.is_symlink():
            errors.append({"name": label, "error": "artifact symlink not allowed"})
            continue
        src = raw_src.resolve()
        if not src.is_file() or not src.is_relative_to(stage_root):
            errors.append({"name": label, "error": "artifact missing or outside manifest directory"})
            continue
        if verify_sha256:
            actual_sha = sha256_file(src)
            if not hmac.compare_digest(actual_sha, expected_sha):
                errors.append({"name": label, "error": "sha256 mismatch"})
                continue
        verified.append(ManifestArtifact(name=name or src.name, path=src, sha256=expected_sha, entry=dict(entry)))
    return resolved_mp, mdata, verified, errors


def verify_manifest_artifacts(manifest_path: Path) -> dict[str, Any]:
    """Verify a manifest's schema, artifact file presence, stage containment, and SHA-256 digests."""
    resolved_mp, mdata, verified, errors = iter_verified_manifest_artifacts(manifest_path, verify_sha256=True)
    artifacts = mdata.get("artifacts") or []
    return {
        "manifest": str(resolved_mp),
        "ok": not errors,
        "artifacts": len(artifacts),
        "verified": len(verified),
        "errors": errors,
    }
