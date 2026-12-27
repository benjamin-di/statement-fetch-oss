"""Take a single bounded snapshot and validate exactly the bytes we will publish."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .._pdf import DEFAULT_MAX_PDF_BYTES, read_pdf_text, validate_pdf_file
from .._staging import open_private_exclusive
from .files import read_file, resolve_file
from .models import ArchiveSource, DocumentCandidate

POLICY = "archive-pdf-v1"


def key(*values: str) -> str:
    """Domain-separated stable, opaque association keys, independent of machine paths."""
    return hashlib.sha256(
        json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


def source_key(source: ArchiveSource) -> str:
    # Pin the original opaque source ID in private config before renaming
    # the installation or its profile. Existing configured IDs remain valid.
    if source.persistent_id and not re.fullmatch("[a-f0-9]{64}", source.persistent_id):
        raise ValueError("invalid_persistent_id")
    return source.persistent_id or key(
        "paperpull-v1", source.id, source.provider, source.profile
    )


@dataclass(frozen=True)
class Snapshot:
    path: Path
    record_id: str
    component_id: str
    account_ref: str
    digest: str
    size: int
    restricted: bool
    cleanup: ExitStack = field(default_factory=ExitStack, repr=False, compare=False)

    legacy: str | None = None
    verified_account: bool = False

    @property
    def evidence(self) -> str:
        if self.verified_account:
            return "verified"
        return "label" if self.account_ref else "none"

    @property
    def version(self) -> str:
        return key("version", self.component_id, self.digest)


def _verified_ibkr(source: ArchiveSource, item: DocumentCandidate, path: Path) -> str:
    # This is an opaque selector, never authorization. The receiver checks
    # the submitted bytes and the current destination rule independently.
    claimed = item.reported_account_id
    if (
        source.provider != "ibkr"
        or not item.record
        or item.component != "primary"
        or not re.fullmatch(r"D?[UFI][0-9]{6,9}", claimed)
        or item.account != f"Account {claimed}"
    ):
        return ""
    pages = read_pdf_text(path)
    if not pages or len(pages[0]) >= 256 * 1024:
        return ""
    text = pages[0].replace("\r", "")
    if (
        not re.search(r"(?m)^[ \t]*Activity Statement[ \t]*$", text)
        or set(re.findall(r"\bD?[UFI][0-9]{6,9}\b", text)) != {claimed}
        or not re.search(
            r"(?m)^[ \t]*Account(?: ID)?[ \t]*:?[ \t]+" + claimed + r"[ \t]*$", text
        )
    ):
        return ""
    return key("ibkr-account-v1", source_key(source), claimed)


@contextmanager
def acquire(
    source: ArchiveSource, item: DocumentCandidate, directory: Path
) -> Iterator[Snapshot]:
    if item.disposition != "eligible":
        raise ValueError("not_eligible")
    original = resolve_file(source, item.raw_path)
    if original.suffix.casefold() != ".pdf":
        raise ValueError("unsupported_format")
    data = read_file(original, source.roots, DEFAULT_MAX_PDF_BYTES)
    size = len(data)
    if item.size is not None and item.size != size:
        raise ValueError("size_mismatch")
    digest = hashlib.sha256(data).hexdigest()
    sid = source_key(source)
    account = key("account", sid, item.account) if item.account else ""
    old_record = (
        key("record", sid, account, item.record)
        if item.record
        else key("weak", sid, account, digest)
    )
    legacy = json.dumps(
        dict(
            sid=sid,
            account_ref=account,
            record_id=old_record,
            component_id=key("component", old_record, item.component),
        ),
        separators=(",", ":"),
    )
    record = (
        key("record-v2", sid, item.record)
        if item.record
        else key("weak-v2", sid, digest)
    )
    component = key("component", record, item.component)
    path = directory / (".snapshot-" + secrets.token_hex(16) + ".pdf")
    with open_private_exclusive(path) as out:
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            path.unlink(missing_ok=True)
            raise
    del data
    with ExitStack() as cleanup:
        cleanup.callback(path.unlink, missing_ok=True)
        check = validate_pdf_file(path)
        if not check.valid:
            raise ValueError("invalid_pdf")
        if (
            item.pages is not None
            and not check.restricted
            and check.pages != item.pages
        ):
            raise ValueError("page_mismatch")
        verified = "" if check.restricted else _verified_ibkr(source, item, path)
        yield Snapshot(
            path,
            record,
            component,
            verified or account,
            digest,
            size,
            check.restricted,
            cleanup,
            legacy,
            bool(verified),
        )
