"""Bounded immutable export batches for rebuilding local custody after journal loss."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .._pdf import DEFAULT_MAX_PDF_BYTES, validate_pdf_file
from .._staging import open_private_exclusive, publish_exclusive_file
from .acquisition import POLICY, key, source_key
from .files import fingerprint, read_file
from .journal import Journal, _sync_dir
from .models import ArchiveSource

_FORMAT_V1 = "archive-receipts-v1"
_FORMAT_V2 = "archive-receipts-v2"
_BATCH_LIMIT = 128
_MAX_BATCH_BYTES = 2 * 1024 * 1024
_HEX64_RE = re.compile(r"[a-f0-9]{64}")
_OPT_HEX64_RE = re.compile(r"(?:[a-f0-9]{64})?")
_PROVIDER_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_SAFE_REASON_RE = re.compile(r"[a-z][a-z_]{1,64}")
_EVIDENCE_VALUES = frozenset({"none", "label", "verified"})
_LEGACY_KEYS = frozenset({"sid", "record_id", "component_id", "account_ref"})
_V1_BATCH_KEYS = frozenset({"format", "source", "versions"})
_V2_BATCH_KEYS = frozenset({"format", "source", "provider", "versions"})
_V1_ROW_KEYS = frozenset(
    {
        "record_id",
        "component_id",
        "account_ref",
        "version",
        "digest",
        "size",
        "restricted",
        "policy",
        "strong",
        "display_name",
    }
)
_V2_ROW_KEYS = _V1_ROW_KEYS | frozenset({"wire_version", "evidence", "legacy"})
_NORMALIZED_ROW_KEYS = _V2_ROW_KEYS | frozenset({"sid", "provider"})


def _reason(exc: Exception) -> str:
    if isinstance(exc, FileNotFoundError):
        return "missing_file"
    if isinstance(exc, ValueError) and _SAFE_REASON_RE.fullmatch(str(exc)):
        return str(exc)
    return "operation_failed"


def _validate_legacy(raw: Any, sid: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > 1024:
        raise ValueError("receipt_integrity")
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError, OverflowError):
        raise ValueError("receipt_integrity") from None
    if (
        not isinstance(parsed, dict)
        or set(parsed) != _LEGACY_KEYS
        or not all(
            isinstance(parsed[k], str) and _HEX64_RE.fullmatch(parsed[k])
            for k in ("sid", "record_id", "component_id")
        )
        or not isinstance(parsed["account_ref"], str)
        or not _OPT_HEX64_RE.fullmatch(parsed["account_ref"])
    ):
        raise ValueError("receipt_integrity")
    if parsed["sid"] != sid:
        raise ValueError("receipt_source_mismatch")
    return parsed


def _legacy_equal(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return left is right
    if left == right:
        return True
    try:
        return json.loads(left) == json.loads(right)
    except (ValueError, RecursionError, OverflowError):
        return False


def _normalize_row(
    raw: Any, *, sid: str, provider: str, fmt: str
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("receipt_integrity")
    keys = set(raw)
    if fmt == _FORMAT_V1:
        if keys != _V1_ROW_KEYS:
            raise ValueError("receipt_integrity")
    elif fmt == _FORMAT_V2:
        if keys != _V2_ROW_KEYS:
            raise ValueError("receipt_integrity")
    else:
        if not _V2_ROW_KEYS.issubset(keys) or not keys.issubset(_NORMALIZED_ROW_KEYS):
            raise ValueError("receipt_integrity")
        if "sid" in raw:
            row_sid = raw["sid"]
            if not isinstance(row_sid, str) or not _HEX64_RE.fullmatch(row_sid):
                raise ValueError("receipt_integrity")
            if row_sid != sid:
                raise ValueError("receipt_source_mismatch")
        if "provider" in raw and raw["provider"] != "":
            row_provider = raw["provider"]
            if not isinstance(row_provider, str) or not _PROVIDER_RE.fullmatch(
                row_provider
            ):
                raise ValueError("receipt_integrity")
            if provider and row_provider != provider:
                raise ValueError("receipt_provider_mismatch")

    record_id = raw["record_id"]
    component_id = raw["component_id"]
    account_ref = raw["account_ref"]
    version = raw["version"]
    digest = raw["digest"]
    size = raw["size"]
    restricted = raw["restricted"]
    policy = raw["policy"]
    strong = raw["strong"]
    display_name = raw["display_name"]

    if (
        not all(
            isinstance(v, str) and _HEX64_RE.fullmatch(v)
            for v in (record_id, component_id, digest)
        )
        or not isinstance(account_ref, str)
        or not _OPT_HEX64_RE.fullmatch(account_ref)
        or not isinstance(version, str)
        or version != key("version", component_id, digest)
        or type(size) is not int
        or not (0 < size <= DEFAULT_MAX_PDF_BYTES)
        or type(restricted) is not int
        or restricted not in (0, 1)
        or not isinstance(policy, str)
        or policy != POLICY
        or type(strong) is not int
        or strong not in (0, 1)
        or not isinstance(display_name, str)
        or len(display_name) > 1024
    ):
        raise ValueError("receipt_integrity")

    if fmt == _FORMAT_V1:
        wire_version = 1
        evidence = "label" if account_ref else "none"
        legacy: str | None = None
    else:
        wire_version = raw["wire_version"]
        evidence = raw["evidence"]
        legacy = raw["legacy"]
        if type(wire_version) is not int or wire_version not in (1, 2):
            raise ValueError("receipt_integrity")
        if not isinstance(evidence, str) or evidence not in _EVIDENCE_VALUES:
            raise ValueError("receipt_integrity")
        if (evidence == "none" and account_ref) or (
            evidence != "none" and not account_ref
        ):
            raise ValueError("receipt_integrity")
        if wire_version == 1:
            if evidence == "verified" or legacy is not None:
                raise ValueError("receipt_integrity")
        else:
            _validate_legacy(legacy, sid)

    return {
        "sid": sid,
        "provider": provider,
        "record_id": record_id,
        "component_id": component_id,
        "account_ref": account_ref,
        "version": version,
        "digest": digest,
        "size": size,
        "restricted": restricted,
        "policy": policy,
        "strong": strong,
        "display_name": display_name,
        "wire_version": wire_version,
        "evidence": evidence,
        "legacy": legacy,
    }


def export(j: Journal, sid: str) -> None:
    if not isinstance(sid, str) or not _HEX64_RE.fullmatch(sid):
        raise ValueError("invalid_archive_key")
    folder = j.root / sid
    provider: str | None = None
    while rows := j.db.execute(
        """SELECT v.record_id, v.component_id, v.account_ref, v.version, v.digest,
                  v.size, v.restricted, v.policy, m.strong, m.display_name,
                  i.wire_version, i.evidence, i.legacy
           FROM metadata m
           JOIN versions v USING(version)
           JOIN identities i USING(version)
           WHERE v.sid=? AND m.exported=0 AND v.local AND v.staged=''
           ORDER BY v.version LIMIT 128""",
        (sid,),
    ).fetchall():
        if provider is None:
            src = j.db.execute(
                "SELECT provider FROM archive_sources WHERE sid=?", (sid,)
            ).fetchone()
            if (
                src is None
                or not isinstance(src["provider"], str)
                or not _PROVIDER_RE.fullmatch(src["provider"])
            ):
                raise ValueError("receipt_integrity")
            provider = src["provider"]
        raw = json.dumps(
            {
                "format": _FORMAT_V2,
                "source": sid,
                "provider": provider,
                "versions": [dict(row) for row in rows],
            },
            separators=(",", ":"),
        ).encode("utf-8")
        final = folder / ("receipts-" + hashlib.sha256(raw).hexdigest() + ".json")
        tmp = folder / (".receipt-" + secrets.token_hex(16))
        try:
            with open_private_exclusive(tmp) as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            try:
                publish_exclusive_file(tmp, final)
            except FileExistsError:
                if read_file(final, (folder,), len(raw)) != raw:
                    raise ValueError("receipt_integrity") from None
            _sync_dir(folder)
        finally:
            tmp.unlink(missing_ok=True)
        with j.db:
            j.db.executemany(
                "UPDATE metadata SET exported=1 WHERE version=?",
                [(r["version"],) for r in rows],
            )


def read_batch(path: Path, sid: str, provider: str = "") -> list[dict[str, Any]]:
    """Validate receipt batch structure and content digest without touching PDFs."""
    if not isinstance(sid, str) or not _HEX64_RE.fullmatch(sid):
        raise ValueError("invalid_archive_key")
    if provider and (
        not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider)
    ):
        raise ValueError("receipt_integrity")
    target = path.absolute()
    data = read_file(target, (target.parent,), _MAX_BATCH_BYTES)
    if target.name != "receipts-" + hashlib.sha256(data).hexdigest() + ".json":
        raise ValueError("receipt_integrity")
    try:
        batch = json.loads(data)
    except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
        raise ValueError("receipt_integrity") from None
    if not isinstance(batch, dict):
        raise ValueError("receipt_integrity")
    fmt = batch.get("format")
    if fmt == _FORMAT_V1:
        if set(batch) != _V1_BATCH_KEYS:
            raise ValueError("receipt_integrity")
        batch_provider = provider
    elif fmt == _FORMAT_V2:
        if set(batch) != _V2_BATCH_KEYS:
            raise ValueError("receipt_integrity")
        batch_provider = batch["provider"]
        if not isinstance(batch_provider, str) or not _PROVIDER_RE.fullmatch(
            batch_provider
        ):
            raise ValueError("receipt_integrity")
        if provider and batch_provider != provider:
            raise ValueError("receipt_provider_mismatch")
    else:
        raise ValueError("receipt_integrity")

    batch_source = batch["source"]
    if not isinstance(batch_source, str) or not _HEX64_RE.fullmatch(batch_source):
        raise ValueError("receipt_integrity")
    if batch_source != sid:
        raise ValueError("receipt_source_mismatch")

    versions = batch["versions"]
    if not isinstance(versions, list) or not 1 <= len(versions) <= _BATCH_LIMIT:
        raise ValueError("receipt_integrity")

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in versions:
        row = _normalize_row(entry, sid=sid, provider=batch_provider, fmt=fmt)
        if row["version"] in seen:
            raise ValueError("receipt_integrity")
        seen.add(row["version"])
        normalized.append(row)
    return normalized


def _ensure_source(j: Journal, sid: str, provider: str) -> None:
    saved = j.db.execute(
        "SELECT provider FROM archive_sources WHERE sid=?", (sid,)
    ).fetchone()
    if saved is not None:
        if saved["provider"] != provider:
            raise ValueError("source_provider_changed")
        j.db.execute(
            "UPDATE archive_sources SET local=1 WHERE sid=? AND local=0", (sid,)
        )
    else:
        j.db.execute(
            "INSERT INTO archive_sources VALUES(?,?,'',1)", (sid, provider)
        )


def restore(j: Journal, source: ArchiveSource, row: dict[str, Any]) -> int:
    """Restore one normalized local receipt row in its own transaction.

    Verifies the local PDF and journal constraints without overwriting conflicts
    or inferring remote acceptance or grants.
    """
    sid = source_key(source)
    if not isinstance(source.provider, str) or not _PROVIDER_RE.fullmatch(
        source.provider
    ):
        raise ValueError("receipt_integrity")
    norm = _normalize_row(row, sid=sid, provider=source.provider, fmt="normalized")

    folder = j.root / sid
    original = folder / (norm["version"] + ".pdf")
    before_fp = fingerprint(original)
    pdf = read_file(original, (folder,), DEFAULT_MAX_PDF_BYTES)
    if (
        len(pdf) != norm["size"]
        or hashlib.sha256(pdf).hexdigest() != norm["digest"]
    ):
        raise ValueError("archive_integrity")
    check = validate_pdf_file(original)
    if fingerprint(original) != before_fp:
        raise ValueError("source_changed")
    if not check.valid or norm["restricted"] != int(check.restricted):
        raise ValueError("archive_integrity")

    version = norm["version"]
    with j.db:
        _ensure_source(j, sid, source.provider)
        existing_v = j.db.execute(
            """SELECT sid, record_id, component_id, account_ref, digest, size,
                      restricted, policy, local, staged
               FROM versions WHERE version=?""",
            (version,),
        ).fetchone()
        existing_m = j.db.execute(
            "SELECT display_name, strong, exported FROM metadata WHERE version=?",
            (version,),
        ).fetchone()
        existing_i = j.db.execute(
            "SELECT wire_version, evidence, legacy FROM identities WHERE version=?",
            (version,),
        ).fetchone()
        if existing_v is not None:
            if (
                existing_v["sid"] != sid
                or existing_v["record_id"] != norm["record_id"]
                or existing_v["component_id"] != norm["component_id"]
                or existing_v["account_ref"] != norm["account_ref"]
                or existing_v["digest"] != norm["digest"]
                or existing_v["size"] != norm["size"]
                or existing_v["restricted"] != norm["restricted"]
                or existing_v["policy"] != norm["policy"]
            ):
                raise ValueError("receipt_conflict")
            if existing_m is not None and (
                existing_m["display_name"] != norm["display_name"]
                or existing_m["strong"] != norm["strong"]
            ):
                raise ValueError("receipt_conflict")
            if existing_i is not None and (
                existing_i["wire_version"] != norm["wire_version"]
                or existing_i["evidence"] != norm["evidence"]
                or not _legacy_equal(existing_i["legacy"], norm["legacy"])
            ):
                raise ValueError("receipt_conflict")
            if existing_m is None:
                j.db.execute(
                    "INSERT INTO metadata VALUES(?,?,?,1)",
                    (version, norm["display_name"], norm["strong"]),
                )
            if existing_i is None:
                j.db.execute(
                    "INSERT INTO identities VALUES(?,?,?,?)",
                    (
                        version,
                        norm["wire_version"],
                        norm["evidence"],
                        norm["legacy"],
                    ),
                )
            if existing_v["local"] == 0 and existing_v["staged"] == "":
                j.db.execute(
                    "UPDATE versions SET local=1 WHERE version=?", (version,)
                )
                return 1
            return 0

        j.db.execute(
            "INSERT INTO versions VALUES(?,?,?,?,?,?,?,?,?,1,0,'')",
            (
                version,
                sid,
                norm["record_id"],
                norm["component_id"],
                norm["account_ref"],
                norm["digest"],
                len(pdf),
                int(check.restricted),
                POLICY,
            ),
        )
        j.db.execute(
            "INSERT INTO metadata VALUES(?,?,?,1)",
            (version, norm["display_name"], norm["strong"]),
        )
        j.db.execute(
            "INSERT INTO identities VALUES(?,?,?,?)",
            (version, norm["wire_version"], norm["evidence"], norm["legacy"]),
        )
        return 1


def rebuild(
    j: Journal,
    source: ArchiveSource,
    *,
    reasons: Counter[str] | None = None,
) -> int:
    """Receipts restore local evidence only. Never infer or enqueue remote acceptance."""
    sid = source_key(source)
    if not isinstance(source.provider, str) or not _PROVIDER_RE.fullmatch(
        source.provider
    ):
        raise ValueError("receipt_integrity")
    with j.db:
        _ensure_source(j, sid, source.provider)
    folder = j.root / sid
    count = 0
    for path in sorted(folder.glob("receipts-*.json")):
        if reasons is None:
            rows = read_batch(path, sid, source.provider)
            for row in rows:
                count += restore(j, source, row)
        else:
            try:
                rows = read_batch(path, sid, source.provider)
            except (OSError, ValueError) as exc:
                reasons[_reason(exc)] += 1
                continue
            for row in rows:
                try:
                    count += restore(j, source, row)
                except (OSError, ValueError) as exc:
                    reasons[_reason(exc)] += 1
    return count
