"""Archive-only acceptance (v2 wire contract). Never negotiate down to v1 or collection ingestion."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..sinks.accounts_library import (
    MAX_UPLOAD_BYTES,
    MIN_TOKEN_LEN,
    _encode_multipart,
    _NO_REDIRECT_OPENER,
    _require_https_or_loopback,
)
from .acquisition import key

_V1_PATH = "/internal/ingest/archive/v1"
_V2_PATH = "/internal/ingest/archive/v2"
_ACCEPTED_PATHS = frozenset({"", "/internal/ingest", _V1_PATH, _V2_PATH})
_CORRELATE_KEYS = ("schema_version", "delivery_id", "actor", "ledger_id", "sha256")
_RECEIPT_DISPOSITIONS = frozenset({"already_accepted", "suppressed", "absent"})
_UPLOAD_DISPOSITIONS = frozenset(
    {"created", "linked", "already_accepted", "private_review", "suppressed"}
)
_EVIDENCE_VALUES = frozenset({"none", "label", "verified"})
_LEGACY_KEYS = frozenset({"sid", "record_id", "component_id", "account_ref"})
_HTTP_ERROR_MAP = {
    401: "unauthorized",
    403: "forbidden",
    404: "archive_endpoint_missing",
    409: "delivery_conflict",
    413: "upload_size_limit",
}


@dataclass(frozen=True)
class Destination:
    endpoint: str
    actor: str
    ledger: str
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        try:
            url = _require_https_or_loopback(self.endpoint, label="archive endpoint")
            path = urlsplit(url).path
        except ValueError:
            raise ValueError("invalid_archive_endpoint") from None
        if path not in _ACCEPTED_PATHS:
            raise ValueError("invalid_archive_endpoint")
        if not all(
            re.fullmatch("[a-z0-9][a-z0-9._:-]{0,127}", v)
            for v in (self.actor, self.ledger)
        ):
            raise ValueError("invalid_destination_scope")
        if (
            len(self.token) < MIN_TOKEN_LEN
            or not self.token.isascii()
            or not self.token.isprintable()
        ):
            raise ValueError("invalid_destination_token")
        object.__setattr__(self, "endpoint", url.removesuffix(path) + _V2_PATH)

    @classmethod
    def from_env(cls) -> Destination:
        return cls(
            os.getenv("STATEMENT_FETCH_AL_URL", ""),
            os.getenv("STATEMENT_FETCH_PERSON", ""),
            os.getenv("STATEMENT_FETCH_AL_LEDGER", "financial"),
            os.getenv("STATEMENT_FETCH_AL_TOKEN", ""),
        )

    @property
    def id(self) -> str:
        legacy = self.endpoint.removesuffix(_V2_PATH) + _V1_PATH
        return key("destination", legacy, self.actor, self.ledger)

    @property
    def receipt_endpoint(self) -> str:
        return self.endpoint + "/receipt"


def _field(
    row: sqlite3.Row | Mapping[str, Any], name: str, default: Any = None
) -> Any:
    if isinstance(row, sqlite3.Row):
        return row[name] if name in row.keys() else default
    return row.get(name, default)


def _v1_envelope(
    dest: Destination,
    provider: str,
    *,
    sid: str,
    record_id: str,
    component_id: str,
    account_ref: str,
    digest: str,
    size: int,
    restricted: bool,
) -> dict[str, Any]:
    delivery = key(
        "archive-v1",
        dest.actor,
        dest.ledger,
        provider,
        sid,
        record_id,
        component_id,
        account_ref,
        digest,
    )
    return dict(
        schema_version="archive-v1",
        delivery_id=delivery,
        actor=dest.actor,
        ledger_id=dest.ledger,
        sha256=digest,
        source_type="paperpull",
        provider_slug=provider,
        source_id=sid,
        record_id=record_id,
        component_id=component_id,
        account_ref=account_ref,
        bytes=size,
        restricted=restricted,
    )


def _parse_legacy(raw: Any) -> dict[str, str] | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValueError("invalid_legacy_envelope")
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("invalid_legacy_envelope") from None
    if (
        not isinstance(parsed, dict)
        or set(parsed) != _LEGACY_KEYS
        or not all(isinstance(parsed[k], str) for k in _LEGACY_KEYS)
        or not all(parsed[k] for k in ("sid", "record_id", "component_id"))
    ):
        raise ValueError("invalid_legacy_envelope")
    return parsed


def envelope(
    dest: Destination, provider: str, row: sqlite3.Row | Mapping[str, Any]
) -> dict[str, Any]:
    raw_version = _field(row, "wire_version")
    wire_version = 2 if raw_version is None else raw_version
    if isinstance(wire_version, bool) or wire_version not in (1, 2):
        raise ValueError("invalid_wire_version")
    size = int(row["size"])
    digest = row["digest"]
    restricted = bool(row["restricted"])
    raw_legacy = _field(row, "legacy")
    if wire_version == 1:
        if raw_legacy not in (None, ""):
            raise ValueError("invalid_legacy_envelope")
        return _v1_envelope(
            dest,
            provider,
            sid=row["sid"],
            record_id=row["record_id"],
            component_id=row["component_id"],
            account_ref=row["account_ref"],
            digest=digest,
            size=size,
            restricted=restricted,
        )
    raw_strong = _field(row, "strong")
    strong = 0 if raw_strong is None else raw_strong
    if strong not in (0, 1):
        raise ValueError("invalid_archive_envelope")
    raw_evidence = _field(row, "evidence")
    if raw_evidence in (None, ""):
        evidence = "label" if row["account_ref"] else "none"
    else:
        evidence = raw_evidence
    if not isinstance(evidence, str) or evidence not in _EVIDENCE_VALUES:
        raise ValueError("invalid_archive_envelope")
    legacy_ref = _parse_legacy(raw_legacy)
    legacy = (
        None
        if legacy_ref is None
        else _v1_envelope(
            dest,
            provider,
            sid=legacy_ref["sid"],
            record_id=legacy_ref["record_id"],
            component_id=legacy_ref["component_id"],
            account_ref=legacy_ref["account_ref"],
            digest=digest,
            size=size,
            restricted=restricted,
        )
    )
    delivery = key(
        "archive-v2",
        dest.actor,
        dest.ledger,
        provider,
        row["sid"],
        row["record_id"],
        row["component_id"],
        digest,
    )
    return dict(
        schema_version="archive-v2",
        delivery_id=delivery,
        actor=dest.actor,
        ledger_id=dest.ledger,
        sha256=digest,
        source_type="paperpull",
        provider_slug=provider,
        source_id=row["sid"],
        record_id=row["record_id"],
        component_id=row["component_id"],
        account_ref=row["account_ref"],
        bytes=size,
        restricted=restricted,
        identity_strength="strong" if strong else "weak",
        evidence=evidence,
        legacy=legacy,
    )


def _post_ack(
    url: str,
    *,
    body: bytes,
    content_type: str,
    token: str,
    correlate: dict[str, Any],
    dispositions: frozenset[str],
    require_200: bool = False,
) -> str:
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": content_type,
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
        },
    )
    try:
        with _NO_REDIRECT_OPENER.open(request, timeout=60) as response:
            if require_200 and getattr(response, "status", 200) != 200:
                raise ValueError("delivery_failed")
            raw = response.read(4097)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise ValueError(_HTTP_ERROR_MAP.get(exc.code, "delivery_failed")) from None
    except OSError:
        raise ValueError("destination_unavailable") from None
    try:
        ack = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("invalid_acknowledgement") from None
    if (
        len(raw) > 4096
        or not isinstance(ack, dict)
        or any(ack.get(k) != v for k, v in correlate.items())
        or not isinstance(ack.get("disposition"), str)
        or ack.get("disposition") not in dispositions
    ):
        raise ValueError("invalid_acknowledgement")
    return str(ack["disposition"])


def send(
    dest: Destination, provider: str, row: sqlite3.Row | Mapping[str, Any], data: bytes
) -> str:
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("upload_size_limit")
    if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["digest"]:
        raise ValueError("archive_integrity")
    env = envelope(dest, provider, row)
    correlate = {k: env[k] for k in _CORRELATE_KEYS}
    receipt = _post_ack(
        dest.receipt_endpoint,
        body=json.dumps(env).encode("utf-8"),
        content_type="application/json",
        token=dest.token,
        correlate=correlate,
        dispositions=_RECEIPT_DISPOSITIONS,
        require_200=True,
    )
    if receipt != "absent":
        return receipt
    if env["schema_version"] == "archive-v1":
        raise ValueError("legacy_delivery_unresolved")
    body, content_type = _encode_multipart(
        Path("document.pdf"), data, fields={"archive": json.dumps(env)}
    )
    return _post_ack(
        dest.endpoint,
        body=body,
        content_type=content_type,
        token=dest.token,
        correlate=correlate,
        dispositions=_UPLOAD_DISPOSITIONS,
    )
