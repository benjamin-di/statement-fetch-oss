"""Archive-only acceptance. Never negotiate down to collection ingestion."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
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
        if path not in {"", "/internal/ingest", "/internal/ingest/archive/v1"}:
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
        object.__setattr__(
            self, "endpoint", url.removesuffix(path) + "/internal/ingest/archive/v1"
        )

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
        return key("destination", self.endpoint, self.actor, self.ledger)


def send(
    dest: Destination, provider: str, row: sqlite3.Row | dict[str, Any], data: bytes
) -> str:
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("upload_size_limit")
    if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["digest"]:
        raise ValueError("archive_integrity")
    delivery = key(
        "archive-v1",
        dest.actor,
        dest.ledger,
        provider,
        row["sid"],
        row["record_id"],
        row["component_id"],
        row["account_ref"],
        row["digest"],
    )
    correlate = dict(
        schema_version="archive-v1",
        delivery_id=delivery,
        actor=dest.actor,
        ledger_id=dest.ledger,
        sha256=row["digest"],
    )
    envelope = dict(
        **correlate,
        source_type="paperpull",
        provider_slug=provider,
        source_id=row["sid"],
        record_id=row["record_id"],
        component_id=row["component_id"],
        account_ref=row["account_ref"],
        bytes=len(data),
        restricted=bool(row["restricted"]),
    )
    body, content_type = _encode_multipart(
        Path("document.pdf"), data, fields={"archive": json.dumps(envelope)}
    )
    request = urllib.request.Request(
        dest.endpoint,
        data=body,
        headers={
            "Content-Type": content_type,
            "Authorization": "Bearer " + dest.token,
            "Accept": "application/json",
        },
    )
    try:
        with _NO_REDIRECT_OPENER.open(request, timeout=60) as response:
            raw = response.read(4097)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise ValueError(
            {
                401: "unauthorized",
                403: "forbidden",
                404: "archive_endpoint_missing",
                409: "delivery_conflict",
                413: "upload_size_limit",
            }.get(exc.code, "delivery_failed")
        ) from None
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
        or ack.get("disposition")
        not in ("created", "linked", "already_accepted", "private_review", "suppressed")
    ):
        raise ValueError("invalid_acknowledgement")
    return str(ack["disposition"])
