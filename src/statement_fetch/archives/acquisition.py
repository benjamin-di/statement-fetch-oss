"""Take a single bounded snapshot and validate exactly the bytes we will publish."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .._pdf import DEFAULT_MAX_PDF_BYTES, validate_pdf_file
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
    return key("paperpull-v1", source.id, source.provider, source.profile)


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

    @property
    def version(self) -> str:
        return key("version", self.component_id, self.digest)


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
    record = (
        key("record", sid, account, item.record)
        if item.record
        else key("weak", sid, account, digest)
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
        yield Snapshot(
            path, record, component, account, digest, size, check.restricted, cleanup
        )
