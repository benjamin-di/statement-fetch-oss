"""Read-only CSV index and waiting-sidecar parsing for PaperPull archives."""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

SchemaKind = Literal["document", "account_document", "receipt"]
ExpectedSchemaKind = Literal["document", "account", "receipt"]

MAX_INDEX_BYTES = 32 * 1024 * 1024
MAX_SIDECAR_BYTES = 16 * 1024 * 1024
MAX_INDEX_RECORDS = 100_000
MAX_INDEX_COLUMNS = 128
MAX_FIELD_CHARS = 65_536
MAX_WAITING_ROWS = 50_000

DOCUMENT_KEY_COLUMN = "Document Key"
WAITING_SUFFIX = " (rows waiting).json"

DOCUMENT_REQUIRED_COLUMNS: frozenset[str] = frozenset({
    "Document Date",
    "Category",
    "Document Summary",
    "Document Title",
    "PDF Filename",
    "PDF Full Path",
    "Processing Status",
    "Notes",
})

RECEIPT_REQUIRED_COLUMNS: frozenset[str] = frozenset({
    "Purchase Date",
    "Purchase Type",
    "Order or Receipt Number",
    "Purchase Summary",
    "PDF Filename",
    "PDF Full Path",
    "Document Type",
    "Receipt Status",
    "Receipt Count",
    "Processing Status",
    "Notes",
})

_FORMULA_LEAD_CHARS = frozenset(("=", "+", "-", "@", "\t", "\r", "\n"))
_FORMULA_SIGNS = frozenset(("=", "+", "-", "@"))
_PLAIN_NEGATIVE_RE = re.compile(
    r"-[$£€]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?",
    re.ASCII,
)
_SEGMENT_SPLIT_RE = re.compile(r"(;|\r\n|\r|\n)")
_LEADING_WS_QUOTES_RE = re.compile(r"[\s'\"]*")


class IndexFormatError(ValueError):
    """Fail-closed index parsing error carrying only a stable lower_snake_case code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ParsedIndex:
    schema: SchemaKind
    headers: tuple[str, ...]
    has_document_key: bool
    rows: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class WaitingSidecar:
    rows: tuple[dict[str, str], ...]
    warning: str = ""


def waiting_sidecar_path(index_path: Path) -> Path:
    """Return the companion waiting-rows sidecar path beside an index CSV."""
    return index_path.with_name(index_path.stem + WAITING_SUFFIX)


def _norm_sign(char: str) -> str:
    if not char:
        return ""
    return unicodedata.normalize("NFKC", char)[:1]


def _looks_like_formula(text: str) -> bool:
    cleaned = text.replace("\x00", "") if "\x00" in text else text
    if not cleaned:
        return False
    stripped = cleaned.lstrip()
    if (
        _norm_sign(cleaned[0]) not in _FORMULA_LEAD_CHARS
        and _norm_sign(stripped[:1]) not in _FORMULA_SIGNS
    ):
        return False
    return _PLAIN_NEGATIVE_RE.fullmatch(stripped) is None


def _value_needs_quote(text: str) -> bool:
    cleaned = text.replace("\x00", "") if "\x00" in text else text
    if _looks_like_formula(cleaned.lstrip("'")):
        return True
    match = _LEADING_WS_QUOTES_RE.match(cleaned)
    rest = cleaned[match.end():] if match is not None else cleaned
    return _looks_like_formula(rest)


def _segment_needs_quote(segment: str) -> bool:
    if _value_needs_quote(segment):
        return True
    cleaned = segment.replace("\x00", "") if "\x00" in segment else segment
    match = _LEADING_WS_QUOTES_RE.match(cleaned)
    rest = cleaned[match.end():] if match is not None else cleaned
    return _norm_sign(rest[:1]) in _FORMULA_SIGNS


def unescape_csv_value(text: str) -> str:
    """Reverse spreadsheet formula-escaping applied to stored CSV cells."""
    if "'" not in text:
        return text
    segments = _SEGMENT_SPLIT_RE.split(text)
    for idx in range(2, len(segments), 2):
        seg = segments[idx]
        if seg.startswith("'") and _segment_needs_quote(seg):
            segments[idx] = seg[1:]
    rejoined = "".join(segments)
    if rejoined.startswith("'") and _value_needs_quote(rejoined):
        return rejoined[1:]
    return rejoined


def decode_index_bytes(data: bytes) -> str:
    """Decode CSV bytes line-by-line: UTF-8 BOM stripped, UTF-8 with CP1252 fallback."""
    if not data:
        return ""
    decoded_lines: list[str] = []
    for idx, raw_line in enumerate(data.splitlines(keepends=True)):
        if idx == 0:
            raw_line = raw_line.removeprefix(b"\xef\xbb\xbf")
        try:
            decoded_lines.append(raw_line.decode("utf-8"))
        except UnicodeDecodeError:
            decoded_lines.append(raw_line.decode("cp1252", errors="replace"))
    return "".join(decoded_lines)


def _recognize_schema(
    headers: list[str],
    *,
    max_columns: int,
    expected_schema: ExpectedSchemaKind | None = None,
) -> tuple[SchemaKind, tuple[str, ...]]:
    if not headers:
        raise IndexFormatError("empty_index")
    if len(headers) > max_columns:
        raise IndexFormatError("too_many_columns")
    cleaned: list[str] = []
    seen: set[str] = set()
    for col in headers:
        if len(col) > MAX_FIELD_CHARS:
            raise IndexFormatError("index_field_limit")
        name = col.strip()
        if not name:
            raise IndexFormatError("invalid_index_header")
        if name in seen:
            raise IndexFormatError("duplicate_index_header")
        seen.add(name)
        cleaned.append(name)

    is_document = DOCUMENT_REQUIRED_COLUMNS.issubset(seen)
    is_receipt = RECEIPT_REQUIRED_COLUMNS.issubset(seen)
    if is_document and is_receipt:
        raise IndexFormatError("ambiguous_index_header")
    if is_receipt:
        detected: SchemaKind = "receipt"
    elif is_document:
        detected = "account_document" if "Account" in seen else "document"
    else:
        raise IndexFormatError("invalid_index_header")

    if expected_schema == "account":
        if detected == "document":
            raise IndexFormatError("missing_account_header")
        if detected != "account_document":
            raise IndexFormatError("schema_mismatch")
    elif expected_schema == "receipt":
        if detected != "receipt":
            raise IndexFormatError("schema_mismatch")
    elif expected_schema == "document" and detected == "receipt":
        raise IndexFormatError("schema_mismatch")

    return detected, tuple(cleaned)


def parse_index_csv(
    data: bytes,
    *,
    expected_schema: ExpectedSchemaKind | None = None,
    max_records: int = MAX_INDEX_RECORDS,
    max_columns: int = MAX_INDEX_COLUMNS,
    max_field_chars: int = MAX_FIELD_CHARS,
) -> ParsedIndex:
    """Parse and validate a PaperPull CSV index with strict bounds and schema detection."""
    if not data:
        raise IndexFormatError("empty_index")
    text = decode_index_bytes(data)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header_row = next(reader, None)
    except csv.Error as exc:
        raise IndexFormatError("malformed_index_csv") from exc
    if header_row is None:
        raise IndexFormatError("empty_index")

    schema, headers = _recognize_schema(
        header_row,
        max_columns=max_columns,
        expected_schema=expected_schema,
    )
    expected_len = len(headers)
    rows: list[dict[str, str]] = []
    try:
        for raw_row in reader:
            if not raw_row:
                continue
            if len(raw_row) != expected_len:
                raise IndexFormatError("malformed_index_row")
            if len(rows) >= max_records:
                raise IndexFormatError("index_record_limit")
            row_dict: dict[str, str] = {}
            for col_name, cell in zip(headers, raw_row, strict=True):
                if len(cell) > max_field_chars:
                    raise IndexFormatError("index_field_limit")
                row_dict[col_name] = unescape_csv_value(cell)
            rows.append(row_dict)
    except csv.Error as exc:
        raise IndexFormatError("malformed_index_csv") from exc

    return ParsedIndex(
        schema=schema,
        headers=headers,
        has_document_key=DOCUMENT_KEY_COLUMN in headers,
        rows=tuple(rows),
    )


def parse_waiting_sidecar(
    data: bytes,
    *,
    max_rows: int = MAX_WAITING_ROWS,
    max_field_chars: int = MAX_FIELD_CHARS,
) -> WaitingSidecar:
    """Parse a read-only ' (rows waiting).json' sidecar without leaking raw errors."""
    try:
        text = data.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
        payload = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        return WaitingSidecar(rows=(), warning="waiting_sidecar_invalid")

    if not isinstance(payload, dict):
        return WaitingSidecar(rows=(), warning="waiting_sidecar_invalid")
    raw_entries = payload.get("rows")
    if not isinstance(raw_entries, list):
        return WaitingSidecar(rows=(), warning="waiting_sidecar_invalid")

    warning = ""
    if len(raw_entries) > max_rows:
        raw_entries = raw_entries[:max_rows]
        warning = "waiting_sidecar_limit"

    parsed_rows: list[dict[str, str]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            warning = warning or "waiting_sidecar_invalid"
            continue
        raw_row = entry.get("row")
        if not isinstance(raw_row, dict):
            warning = warning or "waiting_sidecar_invalid"
            continue
        row: dict[str, str] = {}
        for k, v in raw_row.items():
            if not isinstance(k, str):
                continue
            val = v if isinstance(v, str) else ""
            if len(val) > max_field_chars:
                val = val[:max_field_chars]
                warning = warning or "waiting_sidecar_field_limit"
            row[k.strip()] = unescape_csv_value(val)
        parsed_rows.append(row)

    return WaitingSidecar(rows=tuple(parsed_rows), warning=warning)
