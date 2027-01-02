"""Revolut Personal Android app deterministic Zero-LLM async provider (`com.revolut.revolut`).

Implements the `Provider[AndroidDevice]` contract importing exclusively from `statement_fetch.api`.

Supported hubs under `Profile -> Documents & statements`:
  - Personal: `current-csv`, `current-pdf`, `statement-of-fees`
  - Savings: `savings-csv`, `savings-pdf`
  - Crypto: `crypto-csv`, `crypto-pdf`
  - General Investment: `invest-csv`, `invest-pdf`
  - Commodities: `commodities-csv`, `commodities-pdf`
"""
from __future__ import annotations

import asyncio
import calendar
import contextlib
import inspect
import re
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

from ..api import (
    read_pdf_text,
    AndroidDevice,
    AndroidTarget,
    ArtifactSpec,
    DownloadRefusedError,
    DownloadTimeoutError,
    FetchRequest,
    OptionSpec,
    ProviderSpec,
    Stage,
    sanitize_filename,
    text_states_empty,
    validate_csv,
    validate_pdf,
)

REVOLUT_PACKAGE = "com.revolut.revolut"
INTENT_RESOLVER_PACKAGE = "com.android.intentresolver"
STATEMENT_SINK_PACKAGE = "io.github.statementfetch.sink"

REVOLUT_DEFAULT_ARTIFACTS: tuple[str, ...] = (
    "current-csv",
    "current-pdf",
    "savings-csv",
    "savings-pdf",
)

REVOLUT_ALL_ARTIFACTS: tuple[str, ...] = (
    "current-csv",
    "current-pdf",
    "savings-csv",
    "savings-pdf",
    "crypto-csv",
    "crypto-pdf",
    "invest-csv",
    "invest-pdf",
    "commodities-csv",
    "commodities-pdf",
    "statement-of-fees",
)

_LOGIN_BLOCKERS = (
    "Passcode",
    "Forgot your passcode?",
    "Enter your passcode",
    "Log in",
)

_EMPTY_HUB_MARKERS = (
    "no statements",
    "no transactions",
    "no documents",
    "no results found",
    "no relevant transactions",
    "nothing to export",
    "no activity",
    "you don't have any transactions",
    "you don't have any statements",
    "you don't have any documents",
    "you don't have any activity",
    "you don't have any accounts",
    "no accounts available",
)

_FOREIGN_DELIVERY_PACKAGES = frozenset({INTENT_RESOLVER_PACKAGE, "android", STATEMENT_SINK_PACKAGE})
_MAX_FOREIGN_DISMISS_BACKS = 3
_DEFAULT_SESSION_BUDGET_S = 1080.0
_WAVE_MONTHS = 6
_PICKER_BURST_MAX = 10
_PICKER_BURST_INTERVAL_MS = 100
# The hub opened but the statement entry was not on screen: renamed or not rendered, not empty.
_ITEM_MISSING = "item-missing"
# "Generate" was disabled on a screen that was still loading or showed an error.
_GENERATE_NOT_READY = "generate-not-ready"
_STRUCTURAL_EMPTY_REASONS = frozenset({"empty:hub-not-active", "empty:no-activity"})
_CURRENCIES_RE = re.compile(r"^[A-Za-z]{3}$")
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_MONTH_ABBRS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_FULL = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_MONTH_NAME_TO_NUM: dict[str, int] = {
    **{m.lower(): idx + 1 for idx, m in enumerate(_MONTH_ABBRS)},
    **{m.lower(): idx + 1 for idx, m in enumerate(_MONTH_FULL)},
    "sept": 9,
}
# Invest / Crypto / Commodities: "Period 04 Oct 2026 - 31 Oct 2026"
_STATEMENT_PERIOD_RE = re.compile(
    r"\bPeriod\s+(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\s*[-–—]\s*(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\b",
    re.IGNORECASE,
)
_PDF_PERIOD_PATTERNS: tuple[re.Pattern[str], ...] = (
    _STATEMENT_PERIOD_RE,
    # Personal multi-currency: "from December 1, 2024 to December 31, 2024"
    re.compile(
        r"\bfrom\s+([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})\s+to\s+([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})\b",
        re.IGNORECASE,
    ),
    # Personal UK DMY: "from 1 December 2024 to 31 December 2024"
    re.compile(
        r"\bfrom\s+(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\s+to\s+(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\b",
        re.IGNORECASE,
    ),
    # Savings: "1 Dec 2024 – 1 Jan 2025"
    re.compile(
        r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\s*[–—-]\s*(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\b",
        re.IGNORECASE,
    ),
)
_CSV_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_CSV_DMY_DATE_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\b")


def _try_make_date(year_s: str, month_token: str, day_s: str) -> date | None:
    mo = _MONTH_NAME_TO_NUM.get(month_token.strip().lower().rstrip("."))
    if mo is None:
        return None
    try:
        return date(int(year_s), mo, int(day_s))
    except ValueError:
        return None


def _investment_period_error(path: Path, start: date, end: date) -> str | None:
    """A monthly investment statement must explicitly cover the entire requested slice."""
    periods = set()
    for page in read_pdf_text(path, max_pages=3):
        for match in _STATEMENT_PERIOD_RE.finditer(page):
            first = _try_make_date(match[3], match[2], match[1])
            last = _try_make_date(match[6], match[5], match[4])
            if first is None or last is None or first > last:
                return "invalid statement period"
            periods.add((first, last))
    if not periods:
        return "missing statement period"
    if len(periods) != 1:
        return "conflicting statement periods"
    first, last = periods.pop()
    month_end = end.replace(day=calendar.monthrange(end.year, end.month)[1])
    if not (start.replace(day=1) <= first <= start <= end <= last <= month_end):
        return f"statement covers {first}..{last}"
    return None


def _extract_revolut_pdf_period(path: Path) -> tuple[date, date] | None:
    """Extract the explicit `(start, end)` statement period from a Revolut PDF, if present."""
    for txt in read_pdf_text(path, max_pages=3):
        if not txt:
            continue
        for idx, pat in enumerate(_PDF_PERIOD_PATTERNS):
            m = pat.search(txt)
            if not m:
                continue
            if idx == 1:
                # Month D, YYYY to Month D, YYYY
                sd = _try_make_date(m.group(3), m.group(1), m.group(2))
                ed = _try_make_date(m.group(6), m.group(4), m.group(5))
            else:
                # D Month YYYY to/- D Month YYYY
                sd = _try_make_date(m.group(3), m.group(2), m.group(1))
                ed = _try_make_date(m.group(6), m.group(5), m.group(4))
            if sd is not None and ed is not None and sd <= ed:
                return sd, ed
    return None


def _check_revolut_file_period(
    path: Path,
    *,
    fmt: str,
    expected_start: date,
    expected_end: date,
) -> str | None:
    """Return a mismatch description if `path` explicitly covers a different month than requested."""
    if fmt == "pdf":
        found = _extract_revolut_pdf_period(path)
        if found is None:
            return None
        pdf_start, pdf_end = found
        if (pdf_start.year, pdf_start.month) != (expected_start.year, expected_start.month):
            return f"{pdf_start.isoformat()}..{pdf_end.isoformat()}"
        return None
    if fmt == "csv":
        try:
            lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            return None
        if len(lines) <= 1:
            return None
        body = "\n".join(lines[1:])
        parsed_dates: list[date] = []
        for y_s, m_s, d_s in _CSV_ISO_DATE_RE.findall(body):
            try:
                parsed_dates.append(date(int(y_s), int(m_s), int(d_s)))
            except ValueError:
                continue
        if not parsed_dates:
            for d_s, m_tok, y_s in _CSV_DMY_DATE_RE.findall(body):
                dt = _try_make_date(y_s, m_tok, d_s)
                if dt is not None:
                    parsed_dates.append(dt)
        if not parsed_dates:
            return None
        if not any(
            (dt.year, dt.month) == (expected_start.year, expected_start.month)
            or (expected_start <= dt <= expected_end)
            for dt in parsed_dates
        ):
            return f"{min(parsed_dates).isoformat()}..{max(parsed_dates).isoformat()}"
    return None
_MONTH_FULL_TO_NUM = {name.lower(): idx + 1 for idx, name in enumerate(_MONTH_FULL)}
_MONTH_ABBR_TO_NUM = {
    **{name.lower(): idx + 1 for idx, name in enumerate(_MONTH_ABBRS)},
    "sept": 9,
}
_REF_LINE_RE = re.compile(r"^(@e\d+)\s+\[([^\]]+)\]\s*(?:\"([^\"]*)\")?(.*)$")
_FULL_MONTH_YEAR_RE = re.compile(r"\b([A-Za-z]+)\.?\s+(\d{4})\b")
_REFUSAL_EMAILED_RE = re.compile(r"(?i)\blink sent to\b|emailed you a link")
_REFUSAL_GEN_FAILED_RE = re.compile(r"(?i)couldn'?t generate your statement")
_REFUSAL_REASON_TEXT: dict[str, str] = {
    "emailed": "emailed the statement instead of delivering it",
    "generation_failed": "could not generate the statement",
    "ambiguous_delivery": "delivered multiple matching files to Statement Sink",
    "delivery_changed": "delivery changed during transfer",
}
# Cold/large statements trigger a transient "Link sent to ..." banner while
# Revolut generates the file in the background (~20 s) and caches it server-side.
# Re-tapping Generate on the same screen once ready delivers directly to the Sink.
_EMAILED_RETRY_DELAYS_S: tuple[float, ...] = (25.0, 30.0)


_PickerResult = Literal["ok", "floor", "ceiling", "failed"]
_PICKER_SEVERITY: dict[_PickerResult, int] = {
    "ok": 0,
    "floor": 1,
    "ceiling": 2,
    "failed": 3,
}


class _PeriodUnavailable(Exception):
    """Raised internally when the month picker cannot select the requested period."""

    def __init__(self, result: _PickerResult) -> None:
        self.result = result
        super().__init__(result)


def _revolut_delivery_refusal(snap: str) -> str | None:
    """Return a short refusal reason code if Revolut reports it will not deliver the file."""
    norm = (snap or "").replace("\u2019", "'")
    if _REFUSAL_EMAILED_RE.search(norm):
        return "emailed"
    if _REFUSAL_GEN_FAILED_RE.search(norm):
        return "generation_failed"
    return None


def _q(key: str, value: str) -> str:
    """Format an agent-device selector with double-quoted value (required for multi-word text/label)."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"'


def _parse_month_year(label: str) -> tuple[int, int] | None:
    m = _FULL_MONTH_YEAR_RE.search(label or "")
    if not m:
        return None
    mon_name = m.group(1).lower().rstrip(".")
    year = int(m.group(2))
    mon = _MONTH_FULL_TO_NUM.get(mon_name) or _MONTH_ABBR_TO_NUM.get(mon_name)
    if mon is None:
        return None
    return (year, mon)


def _snapshot_mentions_month(snap: str, dt: date) -> bool:
    target = (dt.year, dt.month)
    for m in _FULL_MONTH_YEAR_RE.finditer(snap or ""):
        mon_name = m.group(1).lower().rstrip(".")
        mon = _MONTH_FULL_TO_NUM.get(mon_name) or _MONTH_ABBR_TO_NUM.get(mon_name)
        if mon is not None and (int(m.group(2)), mon) == target:
            return True
    return False


def _parse_numberpickers(snap: str) -> list[dict[str, Any]]:
    """Extract ordered [numberpicker] widgets with their current (year, month) and button refs."""
    pickers: list[dict[str, Any]] = []
    current_picker: dict[str, Any] | None = None
    picker_indent: int = -1
    for raw_line in (snap or "").splitlines():
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        m = _REF_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        ref, role, label = m.group(1), m.group(2).lower(), m.group(3) or ""
        if role == "numberpicker":
            current_picker = {"ref": ref, "current": None, "buttons": []}
            picker_indent = indent
            pickers.append(current_picker)
            continue
        if current_picker is not None:
            if indent <= picker_indent:
                current_picker = None
                picker_indent = -1
                continue
            ym = _parse_month_year(label)
            if role == "text-field" and ym is not None:
                current_picker["current"] = ym
            elif role == "button" and ym is not None:
                current_picker["buttons"].append((ref, ym))
    return pickers


def _find_first_unchecked_savings_checkbox_ref(snap: str, *, include_closed: bool) -> str | None:
    """Return the @eN ref of the first unchecked non-closed savings checkbox in a snapshot."""
    last_group_line = ""
    for raw_line in (snap or "").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        m = _REF_LINE_RE.match(stripped)
        if not m:
            continue
        ref, role, label, rest = m.group(1), m.group(2).lower(), m.group(3) or "", m.group(4) or ""
        if role == "group":
            last_group_line = f"{label} {rest}".lower()
            continue
        if role == "checkbox":
            rest_low = rest.lower()
            if "[checked]" in rest_low and "[unchecked]" not in rest_low:
                continue
            if "[unchecked]" not in rest_low and "checked=false" not in rest_low:
                continue
            if not include_closed and ("closed" in last_group_line or "closed" in label.lower()):
                continue
            return ref
    return None


@dataclass(frozen=True)
class _RevolutArtifactMeta:
    artifact_id: str
    hub: str
    item_label: str
    kind: str
    fmt: Literal["csv", "pdf"]
    generator: Literal["personal", "savings", "shared", "fees"]


_ARTIFACT_TABLE: dict[str, _RevolutArtifactMeta] = {
    "current-csv": _RevolutArtifactMeta("current-csv", "Personal", "Account statement", "current", "csv", "personal"),
    "current-pdf": _RevolutArtifactMeta("current-pdf", "Personal", "Account statement", "current-statement", "pdf", "personal"),
    "savings-csv": _RevolutArtifactMeta("savings-csv", "Savings", "Savings statements", "savings", "csv", "savings"),
    "savings-pdf": _RevolutArtifactMeta("savings-pdf", "Savings", "Savings statements", "savings-statement", "pdf", "savings"),
    "crypto-csv": _RevolutArtifactMeta("crypto-csv", "Crypto", "Account statement", "crypto-statement", "csv", "shared"),
    "crypto-pdf": _RevolutArtifactMeta("crypto-pdf", "Crypto", "Account statement", "crypto-statement", "pdf", "shared"),
    "invest-csv": _RevolutArtifactMeta("invest-csv", "General Investment", "Account statement", "invest-statement", "csv", "shared"),
    "invest-pdf": _RevolutArtifactMeta("invest-pdf", "General Investment", "Account statement", "invest-statement", "pdf", "shared"),
    "commodities-csv": _RevolutArtifactMeta("commodities-csv", "Commodities", "Account statement", "commodities-statement", "csv", "shared"),
    "commodities-pdf": _RevolutArtifactMeta("commodities-pdf", "Commodities", "Account statement", "commodities-statement", "pdf", "shared"),
    "statement-of-fees": _RevolutArtifactMeta("statement-of-fees", "Personal", "Statement of fees", "statement-of-fees", "pdf", "fees"),
}


def _slug(raw: str, *, fallback: str = "all") -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return cleaned or fallback


def format_revolut_filename(
    *,
    rel: str,
    kind: str,
    period: str,
    ext: str,
) -> str:
    """Format canonical Revolut provenance filename using only `sanitize_filename`."""
    rel_clean = _slug(rel, fallback="all")
    kind_clean = _slug(kind, fallback="statement")
    ext_clean = ext.strip().lower().lstrip(".")
    if ext_clean not in ("csv", "pdf"):
        raise ValueError(f"Unsupported Revolut artifact extension: {ext!r}")
    return sanitize_filename(f"revolut--personal--rel-{rel_clean}--{kind_clean}_{period}.{ext_clean}")


def _parse_currencies_opt(raw: str) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        token = part.strip().upper()
        if not token:
            continue
        if token == "ALL":
            return ()
        if not _CURRENCIES_RE.fullmatch(token):
            raise ValueError(f"Invalid currency code in currencies option: {part!r}")
        if token not in seen:
            seen.add(token)
            out.append(token)
    return tuple(out)


def _format_period_tag(start: date, end: date, *, annual: bool = False) -> str:
    if annual:
        return f"{end.year:04d}"
    if (
        start.year == end.year
        and start.month == end.month
        and start.day == 1
        and end.day == calendar.monthrange(end.year, end.month)[1]
    ):
        return f"{start.year:04d}-{start.month:02d}"
    return f"{start.isoformat()}_to_{end.isoformat()}"


def _iter_month_chunks_desc(start: date, end: date) -> list[tuple[date, date]]:
    """Split `[start, end]` into clamped calendar-month chunks ordered newest-first."""
    if end < start:
        return [(start, start)]
    chunks: list[tuple[date, date]] = []
    y, m = end.year, end.month
    while (y, m) >= (start.year, start.month):
        ms = date(y, m, 1)
        me = date(y, m, calendar.monthrange(y, m)[1])
        chunks.append((max(start, ms), min(end, me)))
        if m == 1:
            y, m = y - 1, 12
        else:
            m -= 1
    return chunks


def _has_generator_controls(snap: str) -> bool:
    s = snap or ""
    if "CSV" in s and "PDF" in s:
        return True
    if "numberpicker" in s.lower():
        return True
    if "Format" in s and ("Period" in s or "Currencies" in s):
        return True
    return "Custom" in s and "Account statement" in s


def _has_period_controls(snap: str) -> bool:
    s = snap or ""
    return bool(_parse_numberpickers(s)) or ("From" in s and "To" in s)


def _is_expected_generator_screen(snap: str, generator: str) -> bool:
    s = snap or ""
    if generator == "personal":
        return ("Format" in s or "Period" in s or "Currencies" in s) and "Statement of fees" not in s
    if generator in ("savings", "shared"):
        return "CSV" in s and "PDF" in s and "Select accounts" not in s
    if generator == "fees":
        return "Statement of fees" in s
    return False


def _month_label(dt: date) -> str:
    return f"{_MONTH_ABBRS[dt.month - 1]} {dt.year}"


def _find_empty_marker(snap: str) -> str | None:
    # Snapshot lines look like `@e48 [text] "There are no transactions"`; only the shown text counts.
    shown = "\n".join(
        "\n".join(re.findall(r'"([^"]*)"', line)) or re.sub(r"^\s*(?:-\s*)?(?:@\w+\s*)?(?:\[[^\]]*\]\s*)*", "", line)
        for line in (snap or "").splitlines() if line.strip()
    )
    for marker in _EMPTY_HUB_MARKERS:
        if text_states_empty(shown, rf"\b{re.escape(marker)}\b"):
            return marker
    return None


def _snapshot_has_empty_marker(snap: str) -> bool:
    return _find_empty_marker(snap) is not None


def _is_generate_disabled(snap: str) -> bool:
    for line in (snap or "").splitlines():
        if (
            "com.revolut.revolut:id/goToButton" in line
            or "com.revolut.revolut:id/largeActionButton" in line
            or '"Generate"' in line
        ) and "[disabled]" in line.lower():
            return True
    return False


def _is_loading(snap: str) -> bool:
    low = (snap or "").lower()
    return "loading" in low or "progressbar" in low or "try again" in low


def _snapshot_contains_any(snap: str, needles: tuple[str, ...]) -> bool:
    return any(n in snap for n in needles)


_PROFILE_MENU_MARKERS: tuple[str, ...] = ("Security", "Log out", "Your plan", "Notifications", "Appearance")
_DOCUMENTS_HUB_MARKERS: tuple[str, ...] = ("Savings", "Crypto", "Commodities", "General Investment")
_AUTHENTICATED_SURFACE_MARKERS: tuple[str, ...] = tuple(
    dict.fromkeys((
        "More account actions",
        "Documents & statements",
        *_PROFILE_MENU_MARKERS,
        *(m.item_label for m in _ARTIFACT_TABLE.values()),
        "Account confirmation",
    ))
)


def _is_documents_hub(snap: str) -> bool:
    """Return True only when inside `Documents & statements`, not on the outer Profile menu."""
    if "Documents & statements" not in snap:
        return False
    if _snapshot_contains_any(snap, _PROFILE_MENU_MARKERS):
        return False
    if _snapshot_contains_any(snap, _DOCUMENTS_HUB_MARKERS):
        return True
    return "Personal" in snap and "General" in snap


def _extract_non_closed_checkbox_selectors(snap: str, *, include_closed: bool) -> list[str]:
    """Parse accessibility snapshot lines for selectable savings account checkboxes."""
    selectors: list[str] = []
    for raw_line in (snap or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if "checkbox" not in low and "checked=false" not in low and "checkable=true" not in low:
            continue
        if not include_closed and "closed" in low:
            continue
        if "checked=true" in low:
            continue
        m_id = re.search(r"id=([^\s,\]]+)", line)
        if m_id:
            selectors.append(f"id={m_id.group(1)}")
            continue
        m_text = re.search(r'"([^"]+)"', line)
        if m_text and m_text.group(1).strip():
            selectors.append(f"text={m_text.group(1).strip()}")
    return selectors


class RevolutProvider:
    """Deterministic Zero-LLM Android provider for Revolut Personal (`com.revolut.revolut`)."""

    def __init__(self) -> None:
        self.spec = ProviderSpec(
            id="revolut",
            display_name="Revolut Personal (Android)",
            target=AndroidTarget(
                package=REVOLUT_PACKAGE,
                expected_packages=(
                    REVOLUT_PACKAGE,
                    INTENT_RESOLVER_PACKAGE,
                    "android",
                    STATEMENT_SINK_PACKAGE,
                ),
            ),
            session_type=AndroidDevice,
            artifacts=(
                ArtifactSpec(
                    id="current-csv",
                    default=True,
                    description="Personal account statement CSV",
                    validator=validate_csv,
                    aliases=("csv", "personal-csv"),
                    period_mode="range",
                    cadence="monthly",
                    category="data_export",
                    format="csv",
                    content_addressed=False,
                ),
                ArtifactSpec(
                    id="current-pdf",
                    default=True,
                    description="Personal account statement PDF",
                    validator=validate_pdf,
                    aliases=("pdf", "personal-pdf"),
                    period_mode="range",
                    cadence="monthly",
                    category="statement",
                    format="pdf",
                    content_addressed=True,
                ),
                ArtifactSpec(
                    id="savings-csv",
                    default=True,
                    description="Savings statements CSV",
                    validator=validate_csv,
                    period_mode="range",
                    cadence="monthly",
                    category="data_export",
                    format="csv",
                    content_addressed=False,
                ),
                ArtifactSpec(
                    id="savings-pdf",
                    default=True,
                    description="Savings statements PDF",
                    validator=validate_pdf,
                    period_mode="range",
                    cadence="monthly",
                    category="statement",
                    format="pdf",
                    content_addressed=True,
                ),
                ArtifactSpec(
                    id="crypto-csv",
                    default=False,
                    description="Crypto account statement CSV",
                    validator=validate_csv,
                    period_mode="range",
                    cadence="monthly",
                    category="data_export",
                    format="csv",
                    content_addressed=False,
                    archive=True,
                ),
                ArtifactSpec(
                    id="crypto-pdf",
                    default=False,
                    description="Crypto account statement PDF",
                    validator=validate_pdf,
                    period_mode="range",
                    cadence="monthly",
                    category="statement",
                    format="pdf",
                    content_addressed=True,
                    archive=True,
                ),
                ArtifactSpec(
                    id="invest-csv",
                    default=False,
                    description="General Investment account statement CSV",
                    validator=validate_csv,
                    period_mode="range",
                    cadence="monthly",
                    category="data_export",
                    format="csv",
                    content_addressed=False,
                    archive=True,
                ),
                ArtifactSpec(
                    id="invest-pdf",
                    default=False,
                    description="General Investment account statement PDF",
                    validator=validate_pdf,
                    period_mode="range",
                    cadence="monthly",
                    category="statement",
                    format="pdf",
                    content_addressed=True,
                    archive=True,
                ),
                ArtifactSpec(
                    id="commodities-csv",
                    default=False,
                    description="Commodities account statement CSV",
                    validator=validate_csv,
                    period_mode="range",
                    cadence="monthly",
                    category="data_export",
                    format="csv",
                    content_addressed=False,
                ),
                ArtifactSpec(
                    id="commodities-pdf",
                    default=False,
                    description="Commodities account statement PDF",
                    validator=validate_pdf,
                    period_mode="range",
                    cadence="monthly",
                    category="statement",
                    format="pdf",
                    content_addressed=True,
                ),
                ArtifactSpec(
                    id="statement-of-fees",
                    default=False,
                    description="Annual Statement of Fees PDF",
                    validator=validate_pdf,
                    aliases=("fees",),
                    period_mode="range",
                    cadence="annual",
                    category="statement",
                    format="pdf",
                    content_addressed=True,
                    archive=True,
                ),
            ),
            options=(
                OptionSpec(
                    name="currencies",
                    type="str",
                    default="",
                    help="Comma-separated ISO-4217 currency codes for Personal statements (default: all)",
                ),
                OptionSpec(
                    name="include_closed",
                    type="bool",
                    default=False,
                    help="Include closed accounts when exporting Savings statements",
                ),
                OptionSpec(
                    name="session_budget_s",
                    type="int",
                    default=0,
                    help="Optional cooperative session time budget in seconds for multi-month waves (0 = provider default 1080s)",
                ),
            ),
            supports_accounts=False,
        )

    async def is_logged_in(self, session: AndroidDevice) -> bool:
        pkg = await session.current_package()
        if pkg != REVOLUT_PACKAGE:
            return False
        snap = await session.snapshot()
        if _snapshot_contains_any(snap, _LOGIN_BLOCKERS):
            return False
        if _snapshot_contains_any(snap, _AUTHENTICATED_SURFACE_MARKERS):
            return True
        return "Home" in snap and "Invest" in snap

    async def _ensure_documents_hub(self, session: AndroidDevice) -> str:
        """Navigate to `Profile -> Documents & statements` from Home or an inner screen."""
        reopens = 0
        for _ in range(8):
            pkg = await session.current_package()
            if pkg != REVOLUT_PACKAGE:
                if reopens >= 2:
                    break
                reopens += 1
                await session.reopen_app()
                await session.sleep(0.8)
                continue
            snap = await session.snapshot()
            if _snapshot_contains_any(snap, _LOGIN_BLOCKERS):
                return snap
            if _is_documents_hub(snap):
                return snap
            if "Documents & statements" in snap:
                await session.tap(_q("text", "Documents & statements"))
                await session.sleep(0.5)
                continue
            if _snapshot_contains_any(snap, _PROFILE_MENU_MARKERS):
                await session.scroll("down", amount=1)
                await session.sleep(0.4)
                continue
            if "More account actions" in snap or ("Home" in snap and "Invest" in snap):
                await self._tap_first_present(
                    session,
                    snap,
                    (_q("label", "Profile"), _q("text", "Profile"), _q("id", "com.revolut.revolut:id/avatar")),
                )
                await session.sleep(0.5)
                continue
            await session.back()
            await session.sleep(0.4)
        snap = await session.snapshot()
        if "Documents & statements" in snap and not _is_documents_hub(snap):
            await session.tap(_q("text", "Documents & statements"))
            await session.sleep(0.5)
            snap = await session.snapshot()
        return snap

    async def _tap_first_present(
        self,
        session: AndroidDevice,
        snap: str,
        selectors: tuple[str, ...],
        *,
        timeout_ms: int = 10_000,
    ) -> str:
        for sel in selectors:
            needle = sel.split("=", 1)[1].strip('"') if "=" in sel else sel
            if needle in snap:
                await session.tap(sel, timeout_ms=timeout_ms)
                return sel
        await session.tap(selectors[0], timeout_ms=timeout_ms)
        return selectors[0]

    async def _assert_session_unlocked(self, session: AndroidDevice) -> str:
        """Fail closed if Revolut left foreground or re-locked onto the passcode screen."""
        pkg = await session.current_package()
        if pkg != REVOLUT_PACKAGE:
            raise RuntimeError(f"Revolut left foreground during fetch (package={pkg!r})")
        snap = await session.snapshot()
        if _snapshot_contains_any(snap, _LOGIN_BLOCKERS):
            raise RuntimeError("Revolut session re-locked during fetch (passcode screen detected)")
        return snap

    async def _generate_stays_disabled(self, session: AndroidDevice) -> bool:
        """True when "Generate" is still disabled on a second look at a screen that finished loading.

        Revolut shows an inactive product this way, with its CSV and PDF tabs and nothing to generate.
        """
        await session.sleep(1.5)
        snap = await session.snapshot()
        return _is_generate_disabled(snap) and not _is_loading(snap)

    async def _open_hub_item(
        self,
        session: AndroidDevice,
        hub: str,
        item_label: str,
        *,
        stage: Stage | None = None,
    ) -> str | None:
        """Navigate from Documents & statements hub to `<hub> -> <item_label>`.

        Returns `None` when opened successfully, a canonical `empty:*` skip reason, or `item-missing`.
        Raises `RuntimeError` if Revolut re-locked or could not reach the Documents hub.
        """
        snap = await self._ensure_documents_hub(session)
        if _snapshot_contains_any(snap, _LOGIN_BLOCKERS):
            raise RuntimeError("Revolut session re-locked while opening Documents & statements hub")
        if not _is_documents_hub(snap):
            raise RuntimeError(f"Could not reach Revolut Documents & statements hub before opening {hub!r}")
        found_hub = hub in snap
        if not found_hub:
            for _ in range(3):
                await session.scroll("down", amount=1)
                await session.sleep(0.3)
                snap = await session.snapshot()
                if hub in snap:
                    found_hub = True
                    break
        if not found_hub:
            if stage is not None:
                stage.note("revolut.open_hub", f"hub={hub} status=hub_missing")
            return "empty:hub-not-active"

        await session.tap(_q("text", hub))
        await session.sleep(0.5)
        snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None and not _has_generator_controls(snap):
            if stage is not None:
                stage.note("revolut.open_hub", f"hub={hub} status=empty_marker marker={marker!r}")
            await session.back()
            await session.sleep(0.3)
            return "empty:no-activity"

        if item_label not in snap:
            for _ in range(2):
                await session.scroll("down", amount=1)
                await session.sleep(0.3)
                snap = await session.snapshot()
                if item_label in snap:
                    break
        if item_label not in snap:
            if stage is not None:
                stage.note("revolut.open_hub", f"hub={hub} item={item_label} status=item_missing")
            await session.back()
            await session.sleep(0.3)
            return _ITEM_MISSING

        await session.tap(_q("text", item_label))
        await session.sleep(0.5)
        snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None and (
            not _has_generator_controls(snap)
            or (not _has_period_controls(snap) and "Select accounts" not in snap)
        ):
            if stage is not None:
                stage.note("revolut.open_hub", f"hub={hub} item={item_label} status=empty_marker marker={marker!r}")
            await session.back()
            await session.sleep(0.3)
            return "empty:no-activity"
        if stage is not None:
            stage.note("revolut.open_hub", f"hub={hub} item={item_label} status=opened")
        return None

    @staticmethod
    async def _tap_repeat(
        session: AndroidDevice,
        selector: str,
        *,
        count: int,
        interval_ms: int,
    ) -> None:
        if count <= 1:
            await session.tap(selector)
            return
        try:
            param_names = set(inspect.signature(session.tap).parameters)
        except (TypeError, ValueError):
            param_names = set()
        if "count" in param_names:
            if "interval_ms" in param_names:
                await session.tap(selector, count=count, interval_ms=interval_ms)
            else:
                await session.tap(selector, count=count)
            return
        for _ in range(count):
            await session.tap(selector)

    async def _step_numberpicker_to(
        self,
        session: AndroidDevice,
        picker_index: int,
        target: tuple[int, int],
        *,
        max_steps: int = 36,
        stage: Stage | None = None,
    ) -> _PickerResult:
        initial: tuple[int, int] | None = None
        last_cur: tuple[int, int] | None = None
        prev_cur: tuple[int, int] | None = None
        steps = 0
        bursts = 0
        stalled = 0
        for _ in range(max_steps + 1):
            snap = await session.snapshot()
            pickers = _parse_numberpickers(snap)
            if picker_index >= len(pickers):
                if stage is not None:
                    stage.note("revolut.picker", f"idx={picker_index} target={target} status=missing")
                return "failed"
            picker = pickers[picker_index]
            cur = picker.get("current")
            if initial is None:
                initial = cur
            last_cur = cur
            if cur is None:
                return "failed"
            if cur == target:
                if stage is not None and steps > 0:
                    stage.note(
                        "revolut.picker",
                        f"idx={picker_index} {initial}->{target} steps={steps} bursts={bursts} status=ok",
                    )
                return "ok"
            buttons: list[tuple[str, tuple[int, int]]] = picker.get("buttons") or []
            if target < cur:
                cands = [b for b in buttons if b[1] < cur]
                cands.sort(key=lambda b: b[1], reverse=True)
            else:
                cands = [b for b in buttons if b[1] > cur]
                cands.sort(key=lambda b: b[1])
            if not cands:
                if stage is not None:
                    stage.note("revolut.picker", f"idx={picker_index} {initial}->{target} cur={cur} status=no_button")
                if not buttons:
                    # No neighbouring month parsed at all: the picker could not be read, which proves nothing
                    # about the account's history. Only a readable picker without an earlier option is a floor.
                    return "failed"
                return "floor" if target < cur else "ceiling"
            remaining = max_steps - steps
            if remaining <= 0:
                break
            delta = abs((target[0] - cur[0]) * 12 + (target[1] - cur[1]))
            if prev_cur is not None and cur == prev_cur:
                stalled += 1
                if stalled > 1:
                    if stage is not None:
                        stage.note(
                            "revolut.picker",
                            f"idx={picker_index} {initial}->{target} cur={cur} steps={steps} status=stalled",
                        )
                    return "failed"
                burst = 1
            else:
                stalled = 0
                burst = min(max(1, delta), _PICKER_BURST_MAX, remaining)
            prev_cur = cur
            await self._tap_repeat(
                session,
                cands[0][0],
                count=burst,
                interval_ms=_PICKER_BURST_INTERVAL_MS,
            )
            steps += burst
            bursts += 1
            await session.sleep(0.25 if burst > 1 else 0.2)
        if stage is not None:
            stage.note("revolut.picker", f"idx={picker_index} {initial}->{target} cur={last_cur} steps={steps} status=max_steps")
        return "failed"

    async def _select_month_range(
        self,
        session: AndroidDevice,
        start: date,
        end: date,
        *,
        use_apply: bool,
        stage: Stage | None = None,
    ) -> _PickerResult:
        snap = await session.snapshot()
        pickers = _parse_numberpickers(snap)
        result: _PickerResult = "ok"
        if pickers:
            result = await self._step_numberpicker_to(session, 0, (start.year, start.month), stage=stage)
            if result == "ok" and len(pickers) >= 2:
                r1 = await self._step_numberpicker_to(session, 1, (end.year, end.month), stage=stage)
                if _PICKER_SEVERITY[r1] > _PICKER_SEVERITY[result]:
                    result = r1
        else:
            start_label = _month_label(start)
            end_label = _month_label(end)
            if start_label in snap:
                await session.tap(_q("text", start_label))
                await session.sleep(0.2)
            if end_label in snap:
                await session.tap(_q("text", end_label))
                await session.sleep(0.2)

        if use_apply and result == "ok":
            snap = await session.snapshot()
            if "Apply" in snap:
                await session.tap(_q("text", "Apply"))
                await session.sleep(0.3)

        if not pickers:
            fresh = await session.snapshot()
            result = (
                "ok"
                if (_snapshot_mentions_month(fresh, start) and _snapshot_mentions_month(fresh, end))
                else "failed"
            )

        return result

    async def _configure_personal_currencies(
        self,
        session: AndroidDevice,
        currencies: tuple[str, ...],
    ) -> None:
        if not currencies:
            return
        snap = await session.snapshot()
        if "Currencies" not in snap:
            return
        ccy_ref = None
        in_ccy_group = False
        for raw_line in snap.splitlines():
            m = _REF_LINE_RE.match(raw_line.strip())
            if not m:
                continue
            ref, role, label = m.group(1), m.group(2).lower(), m.group(3) or ""
            if role == "group" and label.startswith("Currencies"):
                in_ccy_group = True
                continue
            if in_ccy_group and role == "button":
                ccy_ref = ref
                break
        await session.tap(ccy_ref or _q("text", "Currencies"))
        await session.sleep(0.4)
        snap = await session.snapshot()
        if "Reset" in snap:
            await session.tap(_q("text", "Reset"))
            await session.sleep(0.25)
        for ccy in currencies:
            await session.tap(_q("text", ccy))
            await session.sleep(0.2)
        snap = await session.snapshot()
        if "com.revolut.revolut:id/picker_button" in snap:
            await session.tap(_q("id", "com.revolut.revolut:id/picker_button"))
            await session.sleep(0.3)
        elif "Select" in snap:
            await session.tap(_q("text", "Select"))
            await session.sleep(0.3)

    async def _handle_sharesheet_if_present(
        self,
        session: AndroidDevice,
        *,
        max_polls: int = 180,
        stage: Stage | None = None,
    ) -> None:
        """Watch for Android ShareSheet (`com.android.intentresolver`) or ResolverActivity (`android`) and tap Statement Sink."""
        selected_sink = False
        for poll_idx in range(max_polls):
            pkg = await session.current_package()
            if pkg == STATEMENT_SINK_PACKAGE:
                if stage is not None:
                    stage.note("revolut.sharesheet", f"pkg={pkg} status=direct_sink polls={poll_idx + 1}")
                return
            if pkg == "android":
                # The system resolver may still show a different viewer after tapping the row.
                # Only the exact title confirms the current selection. Never change defaults.
                snap = await session.snapshot()
                if '"Open with Statement Sink"' in snap and '[button] "Just once"' in snap:
                    if stage is not None:
                        stage.note("revolut.sharesheet", f"pkg={pkg} status=confirmed_sink polls={poll_idx + 1}")
                    await session.tap(_q("text", "Just once"))
                    return
                if not selected_sink and '"Statement Sink"' in snap:
                    await session.tap(_q("text", "Statement Sink"))
                    selected_sink = True
            elif pkg == INTENT_RESOLVER_PACKAGE:
                snap = await session.snapshot()
                if '"Statement Sink"' in snap or "Statement Sink" in snap.splitlines():
                    if stage is not None:
                        stage.note("revolut.sharesheet", f"pkg={pkg} tap='Statement Sink' polls={poll_idx + 1}")
                    await session.tap(_q("text", "Statement Sink"))
                    return
            await session.sleep(0.3)
        if stage is not None:
            stage.note("revolut.sharesheet", f"status=not_seen polls={max_polls}")

    async def _pull_with_sharesheet(
        self,
        session: AndroidDevice,
        generate_selector: str,
        *,
        suffix: str,
        stage: Stage | None = None,
        deadline: float | None = None,
        emailed_retry_delays: tuple[float, ...] = _EMAILED_RETRY_DELAYS_S,
    ) -> Path:
        async def _pull_once() -> Path:
            watcher: asyncio.Task[None] | None = None

            async def _trigger() -> None:
                nonlocal watcher
                await session.tap(generate_selector)
                watcher = asyncio.create_task(self._handle_sharesheet_if_present(session, stage=stage))
                # Let immediate ShareSheets dispatch before pull_download's first check.
                await asyncio.sleep(0)

            try:
                return await session.pull_download(
                    _trigger,
                    suffixes=(suffix,),
                    timeout_s=60.0,
                    cleanup=False,
                    refusal_check=_revolut_delivery_refusal,
                )
            finally:
                if watcher is not None:
                    if not watcher.done():
                        watcher.cancel()
                    try:
                        await watcher
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        if stage is not None:
                            stage.note("revolut.sharesheet", f"status=error exc={exc.__class__.__name__}")

        max_retries = len(emailed_retry_delays)
        for attempt in range(max_retries + 1):
            try:
                pulled = await _pull_once()
            except DownloadRefusedError as exc:
                if exc.reason != "emailed" or attempt >= max_retries:
                    raise
                delay_s = emailed_retry_delays[attempt]
                if deadline is not None and time.monotonic() + delay_s >= deadline:
                    if stage is not None:
                        stage.note(
                            "revolut.delivery",
                            f"status=emailed_retry_skipped reason=budget wait_s={delay_s:.0f}",
                        )
                    raise
                if stage is not None:
                    stage.note(
                        "revolut.delivery",
                        f"status=emailed_retry attempt={attempt + 1} max_attempts={max_retries} wait_s={delay_s:.0f}",
                    )
                await session.sleep(delay_s)
                await self._assert_session_unlocked(session)
                continue
            if attempt > 0 and stage is not None:
                stage.note("revolut.delivery", f"status=emailed_recovered attempt={attempt}")
            return pulled
        raise AssertionError("unreachable")

    async def _export_personal(
        self,
        session: AndroidDevice,
        chunk_start: date,
        chunk_end: date,
        meta: _RevolutArtifactMeta,
        currencies: tuple[str, ...],
        *,
        stage: Stage | None = None,
        deadline: float | None = None,
    ) -> tuple[Path | None, str]:
        snap = await session.snapshot()
        if "Custom" in snap and "Format" not in snap:
            await session.tap(_q("text", "Custom"))
            await session.sleep(0.5)
            snap = await session.snapshot()

        period_ref = None
        for raw_line in snap.splitlines():
            m = _REF_LINE_RE.match(raw_line.strip())
            if not m:
                continue
            ref, role, label = m.group(1), m.group(2).lower(), m.group(3) or ""
            if role == "text-field" and _parse_month_year(label) is not None:
                period_ref = ref
                break
        if period_ref:
            await session.tap(period_ref)
            await session.sleep(0.4)
            sel_result = await self._select_month_range(session, chunk_start, chunk_end, use_apply=True, stage=stage)
        elif "Period" in snap:
            await session.tap(_q("text", "Period"))
            await session.sleep(0.3)
            sel_result = await self._select_month_range(session, chunk_start, chunk_end, use_apply=True, stage=stage)
        else:
            sel_result = "failed"
        if sel_result != "ok":
            raise _PeriodUnavailable(sel_result)

        fmt_label = "CSV" if meta.fmt == "csv" else "PDF"
        other_label = "PDF" if meta.fmt == "csv" else "CSV"
        snap = await session.snapshot()
        if f"Format, {fmt_label}" not in snap:
            if f"Format, {other_label}" in snap:
                await session.tap(_q("text", other_label))
                await session.sleep(0.3)
            elif "Format" in snap:
                await session.tap(_q("text", "Format"))
                await session.sleep(0.3)
            await session.tap(_q("text", fmt_label))
            await session.sleep(0.25)

        await self._configure_personal_currencies(session, currencies)

        snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None:
            if stage is not None:
                stage.note("revolut.generate", f"artifact={meta.artifact_id} status=empty_marker marker={marker!r}")
            return None, "empty:no-activity"
        if _is_generate_disabled(snap):
            settled = await self._generate_stays_disabled(session)
            if stage is not None:
                stage.note("revolut.generate", f"artifact={meta.artifact_id} status=generate_disabled settled={settled}")
            return None, "empty:generate-disabled" if settled else _GENERATE_NOT_READY

        pulled = await self._pull_with_sharesheet(
            session,
            _q("id", "com.revolut.revolut:id/largeActionButton"),
            suffix=f".{meta.fmt}",
            stage=stage,
            deadline=deadline,
        )
        return pulled, ""

    async def _export_savings(
        self,
        session: AndroidDevice,
        chunk_start: date,
        chunk_end: date,
        meta: _RevolutArtifactMeta,
        *,
        include_closed: bool,
        stage: Stage | None = None,
        deadline: float | None = None,
    ) -> tuple[Path | None, str]:
        snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None and "Select accounts" not in snap and not _has_generator_controls(snap):
            if stage is not None:
                stage.note("revolut.generate", f"artifact={meta.artifact_id} status=empty_marker marker={marker!r}")
            return None, "empty:no-activity"

        if "Select accounts" in snap:
            for _ in range(15):
                cb_ref = _find_first_unchecked_savings_checkbox_ref(snap, include_closed=include_closed)
                if cb_ref:
                    await session.tap(cb_ref)
                    await session.sleep(0.25)
                    snap = await session.snapshot()
                    continue
                break

            snap = await session.snapshot()
            if "com.revolut.revolut:id/goToButton" in snap:
                await session.tap(_q("id", "com.revolut.revolut:id/goToButton"))
                await session.sleep(0.5)
            elif "Select" in snap:
                await session.tap(_q("text", "Select"))
                await session.sleep(0.5)

        return await self._export_shared_generator(
            session, chunk_start, chunk_end, meta, stage=stage, deadline=deadline
        )

    async def _export_shared_generator(
        self,
        session: AndroidDevice,
        chunk_start: date,
        chunk_end: date,
        meta: _RevolutArtifactMeta,
        *,
        stage: Stage | None = None,
        deadline: float | None = None,
    ) -> tuple[Path | None, str]:
        snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None and (not _has_generator_controls(snap) or not _has_period_controls(snap)):
            if stage is not None:
                stage.note("revolut.generate", f"artifact={meta.artifact_id} status=empty_marker marker={marker!r}")
            return None, "empty:no-activity"
        if not _has_period_controls(snap) and _is_generate_disabled(snap):
            settled = await self._generate_stays_disabled(session)
            if stage is not None:
                stage.note("revolut.generate", f"artifact={meta.artifact_id} status=generate_disabled settled={settled}")
            return None, "empty:generate-disabled" if settled else _GENERATE_NOT_READY

        fmt_label = "CSV" if meta.fmt == "csv" else "PDF"
        await session.tap(_q("text", fmt_label))
        await session.sleep(0.25)

        sel_result = await self._select_month_range(session, chunk_start, chunk_end, use_apply=False, stage=stage)
        if sel_result != "ok":
            raise _PeriodUnavailable(sel_result)

        snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None:
            if stage is not None:
                stage.note("revolut.generate", f"artifact={meta.artifact_id} status=empty_marker marker={marker!r}")
            return None, "empty:no-activity"
        if _is_generate_disabled(snap):
            settled = await self._generate_stays_disabled(session)
            if stage is not None:
                stage.note("revolut.generate", f"artifact={meta.artifact_id} status=generate_disabled settled={settled}")
            return None, "empty:generate-disabled" if settled else _GENERATE_NOT_READY
        gen_sel = (
            _q("id", "com.revolut.revolut:id/goToButton")
            if "com.revolut.revolut:id/goToButton" in snap
            else _q("text", "Generate")
        )
        pulled = await self._pull_with_sharesheet(
            session,
            gen_sel,
            suffix=f".{meta.fmt}",
            stage=stage,
            deadline=deadline,
        )
        return pulled, ""

    async def _export_fees(
        self,
        session: AndroidDevice,
        *,
        stage: Stage | None = None,
        deadline: float | None = None,
    ) -> tuple[Path | None, str]:
        snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None:
            if stage is not None:
                stage.note("revolut.generate", f"artifact=statement-of-fees status=empty_marker marker={marker!r}")
            return None, "empty:no-activity"
        if "Custom" in snap and "Generate" not in snap and "com.revolut.revolut:id/largeActionButton" not in snap:
            await session.tap(_q("text", "Custom"))
            await session.sleep(0.5)
            snap = await session.snapshot()
        marker = _find_empty_marker(snap)
        if marker is not None:
            if stage is not None:
                stage.note("revolut.generate", f"artifact=statement-of-fees status=empty_marker marker={marker!r}")
            return None, "empty:no-activity"
        if _is_generate_disabled(snap):
            settled = await self._generate_stays_disabled(session)
            if stage is not None:
                stage.note("revolut.generate", f"artifact=statement-of-fees status=generate_disabled settled={settled}")
            return None, "empty:generate-disabled" if settled else _GENERATE_NOT_READY
        gen_sel = (
            _q("id", "com.revolut.revolut:id/largeActionButton")
            if "com.revolut.revolut:id/largeActionButton" in snap
            else (
                _q("id", "com.revolut.revolut:id/goToButton")
                if "com.revolut.revolut:id/goToButton" in snap
                else _q("text", "Generate")
            )
        )
        pulled = await self._pull_with_sharesheet(
            session,
            gen_sel,
            suffix=".pdf",
            stage=stage,
            deadline=deadline,
        )
        return pulled, ""

    async def fetch(self, session: AndroidDevice, req: FetchRequest, stage: Stage) -> None:
        if req.existing_keys:
            stage.add_existing_keys(req.existing_keys)

        selected = req.artifacts or self.spec.default_artifact_ids()
        currencies = _parse_currencies_opt(str(req.options.get("currencies") or ""))
        include_closed = bool(req.options.get("include_closed", False))
        raw_budget = req.options.get("session_budget_s")
        budget_s = (
            float(raw_budget)
            if isinstance(raw_budget, (int, float)) and not isinstance(raw_budget, bool) and raw_budget > 0
            else _DEFAULT_SESSION_BUDGET_S
        )
        deadline = time.monotonic() + max(0.0, budget_s)

        personal_rel = "-".join(c.lower() for c in currencies) if currencies else "all"
        personal_ccy = currencies[0] if len(currencies) == 1 else ""

        groups: dict[tuple[str, str], list[tuple[str, _RevolutArtifactMeta]]] = {}
        valid_aids: list[str] = []
        aid_chunks: dict[str, list[tuple[date, date]]] = {}
        completed_chunks: dict[str, list[tuple[date, date]]] = {}

        monthly_chunks = _iter_month_chunks_desc(req.period_start, req.period_end)

        for aid in selected:
            meta = _ARTIFACT_TABLE.get(aid)
            if meta is None:
                stage.skip(aid, f"unsupported:{aid}")
                continue
            valid_aids.append(aid)
            aid_chunks[aid] = (
                [(req.period_start, req.period_end)] if meta.generator == "fees" else list(monthly_chunks)
            )
            completed_chunks[aid] = []
            groups.setdefault((meta.hub, meta.item_label), []).append((aid, meta))

        for hub_name, _item_label in groups:
            stage.observe_account(personal_rel, kind=hub_name, currency=personal_ccy)
        for ccy in currencies:
            stage.observe_account(personal_rel, kind="personal", currency=ccy)

        failed_aids: set[str] = set()
        interrupted = True
        try:
            await self._run_fetch_waves(
                session,
                req,
                stage,
                groups=groups,
                monthly_chunks=monthly_chunks,
                aid_chunks=aid_chunks,
                completed_chunks=completed_chunks,
                failed_aids=failed_aids,
                currencies=currencies,
                include_closed=include_closed,
                personal_rel=personal_rel,
                personal_ccy=personal_ccy,
                budget_s=budget_s,
                deadline=deadline,
            )
            interrupted = False
        finally:
            for aid in valid_aids:
                done = completed_chunks[aid]
                total = aid_chunks[aid]
                vi = [(s.isoformat(), e.isoformat()) for s, e in done]
                if aid in failed_aids or not stage.artifact_clean(aid):
                    cov_from = min(s for s, _ in done).isoformat() if done else ""
                    cov_to = max(e for _, e in done).isoformat() if done else ""
                    stage.record_coverage(
                        aid,
                        covered_from=cov_from,
                        covered_to=cov_to,
                        exhausted=False,
                        truncated_reason="provider_error",
                        verified_intervals=vi,
                    )
                elif len(done) >= len(total):
                    stage.record_coverage(
                        aid,
                        covered_from=req.period_start.isoformat(),
                        covered_to=req.period_end.isoformat(),
                        exhausted=True,
                        verified_intervals=[(req.period_start.isoformat(), req.period_end.isoformat())],
                    )
                elif interrupted:
                    cov_from = min(s for s, _ in done).isoformat() if done else ""
                    cov_to = max(e for _, e in done).isoformat() if done else ""
                    stage.record_coverage(
                        aid,
                        covered_from=cov_from,
                        covered_to=cov_to,
                        exhausted=False,
                        truncated_reason="session_interrupted",
                        verified_intervals=vi,
                    )
                elif done:
                    cov_from = min(s for s, _ in done).isoformat()
                    cov_to = max(e for _, e in done).isoformat()
                    stage.record_coverage(
                        aid,
                        covered_from=cov_from,
                        covered_to=cov_to,
                        exhausted=False,
                        truncated_reason="session_budget",
                        verified_intervals=vi,
                    )
                else:
                    stage.skip(aid, "session_budget", exhausted=False)
                    stage.record_coverage(
                        aid,
                        covered_from="",
                        covered_to="",
                        exhausted=False,
                        truncated_reason="session_budget",
                    )

    async def _run_fetch_waves(
        self,
        session: AndroidDevice,
        req: FetchRequest,
        stage: Stage,
        *,
        groups: dict[tuple[str, str], list[tuple[str, _RevolutArtifactMeta]]],
        monthly_chunks: list[tuple[date, date]],
        aid_chunks: dict[str, list[tuple[date, date]]],
        completed_chunks: dict[str, list[tuple[date, date]]],
        failed_aids: set[str],
        currencies: tuple[str, ...],
        include_closed: bool,
        personal_rel: str,
        personal_ccy: str,
        budget_s: float,
        deadline: float,
    ) -> None:
        monthly_groups = {
            k: items for k, items in groups.items() if items[0][1].generator != "fees"
        }
        fees_groups = {
            k: items for k, items in groups.items() if items[0][1].generator == "fees"
        }
        month_waves: list[list[tuple[date, date]]] = [
            monthly_chunks[i : i + _WAVE_MONTHS]
            for i in range(0, len(monthly_chunks), _WAVE_MONTHS)
        ] or [[]]
        wave_steps: list[tuple[int, tuple[str, str], list[tuple[str, _RevolutArtifactMeta]], list[tuple[date, date]]]] = []
        for wave_idx, wave_chunks in enumerate(month_waves, start=1):
            for gk, gi in monthly_groups.items():
                wave_steps.append((wave_idx, gk, gi, wave_chunks))
        for gk, gi in fees_groups.items():
            wave_steps.append((0, gk, gi, [(req.period_start, req.period_end)]))

        structural_skips: dict[tuple[str, str], str] = {}
        current_screen: tuple[str, str] | None = None
        budget_exhausted = False
        logged_wave = 0

        for wave_idx, group_key, group_items, group_chunks in wave_steps:
            if budget_exhausted:
                break
            if group_key in structural_skips:
                continue
            has_pending = any(
                aid not in failed_aids and (cs, ce) not in completed_chunks[aid]
                for cs, ce in group_chunks
                for aid, _ in group_items
            )
            if not has_pending:
                continue
            if wave_idx > 0 and len(month_waves) > 1 and wave_idx != logged_wave and group_chunks:
                logged_wave = wave_idx
                stage.note(
                    "revolut.wave",
                    f"wave={wave_idx}/{len(month_waves)} from={group_chunks[-1][0].isoformat()} to={group_chunks[0][1].isoformat()}",
                )

            if current_screen is not None and current_screen != group_key:
                with contextlib.suppress(Exception):
                    await session.back()
                    await session.sleep(0.3)
                current_screen = None

            for chunk_start, chunk_end in group_chunks:
                if budget_exhausted or group_key in structural_skips:
                    break

                for aid, meta in group_items:
                    if group_key in structural_skips:
                        break
                    if aid in failed_aids:
                        continue
                    if (chunk_start, chunk_end) in completed_chunks[aid]:
                        continue

                    is_annual = meta.generator == "fees"
                    period = _format_period_tag(chunk_start, chunk_end, annual=is_annual)
                    rel = personal_rel if meta.hub == "Personal" else "all"
                    file_scope: Literal["account", "multi", "one"]
                    if meta.generator == "fees":
                        file_scope = "account"
                        currency = ""
                    elif meta.generator == "personal":
                        file_scope = "one" if len(currencies) == 1 else "multi"
                        currency = personal_ccy if file_scope == "one" else ""
                    elif meta.generator == "savings":
                        file_scope = "multi"
                        currency = ""
                    else:
                        file_scope = "one"
                        currency = ""
                    row_meta: dict[str, str] = {"hub": meta.hub, "rel": rel, "owner": "personal", "scope": file_scope}
                    if meta.generator == "personal":
                        row_meta["product"] = "current"
                    filename = format_revolut_filename(rel=rel, kind=meta.kind, period=period, ext=meta.fmt)

                    # Old investment exports can have a correct filename and an incomplete period.
                    if aid != "invest-pdf" and stage.skip_known_existing(aid, filename):
                        stage.note("revolut.artifact", f"{aid} period={period} status=known_existing")
                        completed_chunks[aid].append((chunk_start, chunk_end))
                        continue

                    if req.skip_existing:
                        cached = stage.root / filename
                        if aid == "invest-pdf" and not cached.is_symlink() and cached.is_file():
                            error = _investment_period_error(cached, chunk_start, chunk_end)
                            if error:
                                stage.error(f"{aid} {period}: cached PDF: {error}", artifact_id=aid)
                                failed_aids.add(aid)
                                continue
                        reused = stage.reuse_existing(
                            filename,
                            artifact_id=aid,
                            kind=meta.kind,
                            period=period,
                            currency=currency,
                            scope=file_scope,
                            meta=row_meta,
                        )
                        if reused is not None:
                            stage.note("revolut.artifact", f"{aid} period={period} status=reused")
                            completed_chunks[aid].append((chunk_start, chunk_end))
                            continue

                    if time.monotonic() >= deadline:
                        stage.note(
                            "revolut.budget",
                            f"status=exhausted budget_s={budget_s:.1f} next={aid} period={period}",
                        )
                        budget_exhausted = True
                        break

                    await self._assert_session_unlocked(session)

                    on_screen = False
                    if current_screen == group_key:
                        snap = await session.snapshot()
                        if _is_expected_generator_screen(snap, meta.generator):
                            on_screen = True
                        else:
                            current_screen = None

                    stage.note("revolut.artifact", f"{aid} hub={meta.hub} period={period}")
                    if not on_screen:
                        skip_reason = await self._open_hub_item(session, meta.hub, meta.item_label, stage=stage)
                        if skip_reason is not None:
                            if skip_reason in _STRUCTURAL_EMPTY_REASONS:
                                structural_skips[group_key] = skip_reason
                                for grp_aid, _ in group_items:
                                    if (
                                        grp_aid not in failed_aids
                                        and stage.artifact_clean(grp_aid)
                                        and len(completed_chunks[grp_aid]) < len(aid_chunks[grp_aid])
                                    ):
                                        stage.skip(grp_aid, skip_reason)
                                        completed_chunks[grp_aid] = list(aid_chunks[grp_aid])
                                current_screen = None
                                break
                            if skip_reason == _ITEM_MISSING:
                                # Only this artifact: a sibling may be held already and need no menu entry.
                                stage.skip(aid, skip_reason, exhausted=False)
                                failed_aids.add(aid)
                                current_screen = None
                                continue
                            stage.skip(aid, skip_reason)
                            completed_chunks[aid].append((chunk_start, chunk_end))
                            current_screen = None
                            continue
                        current_screen = group_key

                    t0 = time.monotonic()
                    pulled: Path | None
                    export_skip: str
                    try:
                        if meta.generator == "personal":
                            pulled, export_skip = await self._export_personal(
                                session,
                                chunk_start,
                                chunk_end,
                                meta,
                                currencies,
                                stage=stage,
                                deadline=deadline,
                            )
                        elif meta.generator == "savings":
                            pulled, export_skip = await self._export_savings(
                                session,
                                chunk_start,
                                chunk_end,
                                meta,
                                include_closed=include_closed,
                                stage=stage,
                                deadline=deadline,
                            )
                        elif meta.generator == "shared":
                            pulled, export_skip = await self._export_shared_generator(
                                session, chunk_start, chunk_end, meta, stage=stage, deadline=deadline
                            )
                        else:
                            pulled, export_skip = await self._export_fees(session, stage=stage, deadline=deadline)
                    except _PeriodUnavailable as exc:
                        stage.add_timing(f"dl.{aid}", time.monotonic() - t0)
                        if exc.result == "floor":
                            for grp_aid, _ in group_items:
                                if grp_aid in failed_aids:
                                    continue
                                earlier = [
                                    (rem_start, rem_end)
                                    for rem_start, rem_end in aid_chunks[grp_aid]
                                    if rem_start <= chunk_start and (rem_start, rem_end) not in completed_chunks[grp_aid]
                                ]
                                if earlier:
                                    stage.skip(grp_aid, "empty:before-history")
                                    completed_chunks[grp_aid].extend(earlier)
                            # The picker dialog may still be open; re-open the generator for the next artifact.
                            current_screen = None
                            break
                        stage.note("revolut.picker", f"{aid} period={period} status=not_selected")
                        stage.error(f"{aid} {period}: month picker could not select the period", artifact_id=aid)
                        failed_aids.add(aid)
                        current_screen = None
                        continue
                    except DownloadTimeoutError as exc:
                        stage.add_timing(f"dl.{aid}", time.monotonic() - t0)
                        if isinstance(exc, DownloadRefusedError):
                            reason = exc.reason
                            reason_text = _REFUSAL_REASON_TEXT.get(
                                reason, f"refused to deliver the statement ({reason})"
                            )
                            stage.note("revolut.delivery", f"{aid} period={period} status={reason}")
                            stage.error(f"{aid} {period}: Revolut {reason_text}", artifact_id=aid)
                        else:
                            stage.note("revolut.delivery", f"{aid} period={period} status=not_delivered")
                            stage.error(f"{aid} {period}: {exc}", artifact_id=aid)
                        failed_aids.add(aid)
                        # Only dismiss a share sheet / resolver / sink left on top; never press back inside
                        # Revolut itself (from Home it would exit the app, and it would leave the failure
                        # screen before the close probe). _ensure_documents_hub unwinds in-app screens.
                        with contextlib.suppress(Exception):
                            for _ in range(_MAX_FOREIGN_DISMISS_BACKS):
                                if await session.current_package() not in _FOREIGN_DELIVERY_PACKAGES:
                                    break
                                await session.back()
                                await session.sleep(0.3)
                        current_screen = None
                        continue
                    stage.add_timing(f"dl.{aid}", time.monotonic() - t0)

                    if pulled is None and export_skip == _GENERATE_NOT_READY:
                        stage.skip(aid, export_skip, exhausted=False)
                        failed_aids.add(aid)
                        current_screen = None
                        continue
                    if pulled is None:
                        stage.skip(aid, export_skip or "empty:no-activity")
                        completed_chunks[aid].append((chunk_start, chunk_end))
                        continue

                    if not is_annual:
                        if aid == "invest-pdf":
                            error = _investment_period_error(pulled, chunk_start, chunk_end)
                        else:
                            mismatch = _check_revolut_file_period(
                                pulled, fmt=meta.fmt, expected_start=chunk_start, expected_end=chunk_end,
                            )
                            error = f"pulled file covers {mismatch} instead of {period}" if mismatch else None
                        if error:
                            with contextlib.suppress(OSError):
                                pulled.unlink(missing_ok=True)
                            stage.note("revolut.period_mismatch", f"{aid} period={period} {error}")
                            stage.error(f"{aid} {period}: {error}", artifact_id=aid)
                            failed_aids.add(aid)
                            current_screen = None
                            continue

                    validator = validate_csv if meta.fmt == "csv" else validate_pdf
                    staged = stage.add(
                        pulled,
                        artifact_id=aid,
                        kind=meta.kind,
                        period=period,
                        filename=filename,
                        currency=currency,
                        scope=file_scope,
                        meta=row_meta,
                        validator=validator,
                    )
                    if staged.valid:
                        completed_chunks[aid].append((chunk_start, chunk_end))
                        # Other Android hosts can retain their copies if they lack deferred cleanup.
                        confirm = getattr(session, "confirm_statement_sink", None)
                        if confirm is not None:
                            await confirm(pulled, staged.sha256)

        if current_screen is not None:
            with contextlib.suppress(Exception):
                await session.back()
                await session.sleep(0.3)

    async def logoff(self, session: AndroidDevice) -> None:
        # Android session lock is handled by closing the host session / returning to background.
        with contextlib.suppress(Exception):
            await session.sleep(0.1)
