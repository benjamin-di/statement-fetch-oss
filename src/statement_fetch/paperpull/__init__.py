"""Static PaperPull provider catalog and read-only archive source discovery."""
from __future__ import annotations

from .catalog import (
    CATALOG,
    CATALOG_BY_FILENAME,
    UPSTREAM_VERSION,
    Maturity,
    Provider,
    SchemaKind,
    get_provider,
    slug_for_filename,
)

from .adapter import scan
from .discovery import discover, load_sources

__all__ = [
    "discover",
    "load_sources",
    "scan",
    "CATALOG",
    "CATALOG_BY_FILENAME",
    "Maturity",
    "Provider",
    "SchemaKind",
    "UPSTREAM_VERSION",
    "get_provider",
    "slug_for_filename",
]
