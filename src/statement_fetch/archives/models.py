"""Archive adapter boundary. Raw observations stay on the reader side."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class ArchiveSource:
    id: str
    provider: str
    profile: str
    index: Path
    roots: tuple[Path, ...]
    path_maps: tuple[tuple[str, Path], ...] = ()
    persistent_id: str = ""


@dataclass(frozen=True)
class DocumentCandidate:
    record: str  # raw scoped logical identifier, empty when ambiguous
    component: str  # stable component within record, e.g. primary
    raw_path: str
    account: str = ""  # only the explicit Account field
    size: int | None = None
    pages: int | None = None
    disposition: str = (
        "eligible"  # eligible, review, unsupported, unavailable, reference, pending
    )
    reason: str = ""
    reported_account_id: str = field(default="", repr=False)


@dataclass(frozen=True)
class Inventory:
    records: int
    candidates: tuple[DocumentCandidate, ...]
    warnings: tuple[
        str, ...
    ] = ()  # each warning blocks completeness, not unrelated imports
