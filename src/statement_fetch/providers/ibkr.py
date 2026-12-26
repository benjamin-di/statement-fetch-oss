"""Interactive Brokers (IBKR) Client Portal deterministic Zero-LLM async provider.

Fetches official PDFs and annual tax packages that IBKR Flex Web Service XML
cannot emit:
  - `tax-forms`: Annual Tax Documents ZIP bundle (Form 1042-S, CRS report,
    FX Income Worksheet, Dividend Report) via Performance & Reports -> Tax Documents.
  - `activity-statement-pdf`: Official Monthly Activity Statement PDF via
    Performance & Reports -> Statements -> Activity Statement.
  - `activity-statement-annual-pdf`: Official Annual Activity Statement PDF
    (opt-in / archive).
"""

from __future__ import annotations

import contextlib
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from ..api import (
    AccountsRequest,
    ArtifactSpec,
    Click,
    DownloadTimeoutError,
    FetchRequest,
    OptionSpec,
    Page,
    ProviderSpec,
    Stage,
    WebTarget,
    format_artifact_filename,
    is_allowed_post_login_url,
    page_states_empty,
    validate_pdf,
    validate_zip,
)

# Start on the account's regional entity login when known (via `--opt region=...`). Logging in on
# the global portal host can make IBKR hand the account over to a regional host, and in a fresh
# browser profile the session may not survive that hand-off ("Your Session Has Expired" on Reports).
IBKR_REGION_HOSTS: dict[str, str] = {
    "global": "www.interactivebrokers.com",
    "us": "www.interactivebrokers.com",
    "hk": "www.interactivebrokers.com.hk",
    "ie": "www.interactivebrokers.ie",
    "uk": "www.interactivebrokers.co.uk",
    "ca": "www.interactivebrokers.ca",
    "au": "www.interactivebrokers.com.au",
    "sg": "www.interactivebrokers.com.sg",
    "jp": "www.interactivebrokers.co.jp",
}
IBKR_LOGIN_URL = "https://www.interactivebrokers.com/sso/Login?deepLinkTo=/"
# Post-login hand-off: retry the jump to Reports when IBKR's own redirect/reload aborts it, after the
# page has kept the same URL with a complete, non-empty document for _SETTLE_STABLE_POLLS polls.
_REPORTS_NAV_ATTEMPTS = 3
_SETTLE_POLL_S = 0.3
_SETTLE_STABLE_POLLS = 5
_SETTLE_MAX_POLLS = 50
IBKR_ALLOWED_HOSTS: tuple[str, ...] = (
    "portal.interactivebrokers.com",
    "www.interactivebrokers.com",
    "www.interactivebrokers.com.hk",
    "www.interactivebrokers.ie",
    "www.interactivebrokers.co.uk",
    "www.interactivebrokers.ca",
    "www.interactivebrokers.com.au",
    "www.interactivebrokers.com.sg",
    "www.interactivebrokers.co.jp",
    "ndcdyn.interactivebrokers.com",
    "ndcdyn.interactivebrokers.com.hk",
    "ndcdyn.interactivebrokers.ie",
    "ndcdyn.interactivebrokers.co.uk",
    "ndcdyn.interactivebrokers.ca",
    "ndcdyn.interactivebrokers.com.au",
    "ndcdyn.interactivebrokers.com.sg",
    "ndcdyn.interactivebrokers.co.jp",
)
IBKR_ARTIFACTS = ("tax-forms", "activity-statement-pdf", "activity-statement-annual-pdf")
DEFAULT_IBKR_ARTIFACTS = ("tax-forms", "activity-statement-pdf")

_NO_TAX_FORMS_PATTERN = r"\bno (?:tax )?(?:forms|documents|reports|statements)\b.{0,40}\b(?:available|found)\b"
_TAX_PANEL = ".panel-body.tax-forms"
_ACCOUNT_ID_PATTERN = r"(?<![A-Za-z0-9])((?:D[UFI]|[UDFIA])\d{6,10})(?![A-Za-z0-9])"
_ACCOUNT_ID_RE = re.compile(_ACCOUNT_ID_PATTERN)
_ACCOUNT_ID_CI_RE = re.compile(_ACCOUNT_ID_PATTERN, re.IGNORECASE)

_HOST_PREFIX_RE = re.compile(r"^\d{3}-")
_CHROME_DUP_SUFFIX_RE = re.compile(r"(?:[\s_]*\(\d+\))+$")

_FN_DATE_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])(20\d{2})-?(0[1-9]|1[0-2])-?(0[1-9]|[12]\d|3[01])"
    r"[_-]"
    r"(20\d{2})-?(0[1-9]|1[0-2])-?(0[1-9]|[12]\d|3[01])(?![A-Za-z0-9])"
)
_FN_MONTH_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])(20\d{2})-?(0[1-9]|1[0-2])[_-](20\d{2})-?(0[1-9]|1[0-2])(?![A-Za-z0-9])"
)
_FN_YEAR_RANGE_RE = re.compile(r"(?<![A-Za-z0-9])(20\d{2})[_-](20\d{2})(?![A-Za-z0-9])")
_FN_SINGLE_MONTH_RE = re.compile(r"(?<![A-Za-z0-9])(20\d{2})-?(0[1-9]|1[0-2])(?![A-Za-z0-9])")
_FN_SINGLE_YEAR_RE = re.compile(r"(?<![A-Za-z0-9])(20\d{2})(?![A-Za-z0-9])")
_TAX_MEMBER_ACCT_YEAR_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:D[UFI]|[UDFIA])\d{6,10})[._-](20\d{2})(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_PDF_HEADER_MAX_PAGES = 2
_PDF_HEADER_MAX_CHARS = 4000
_PDF_HEADER_MAX_LINES = 50
_ZIP_MAX_MEMBERS = 200

_MONTH_NAMES = {
    spelling: number
    for number, name in enumerate(
        "january february march april may june july august september october november december".split(), 1
    )
    for spelling in (name, name[:3])
}
_MONTH_NAMES["sept"] = 9
_MONTH_TOKEN = "|".join(sorted(_MONTH_NAMES.keys(), key=len, reverse=True))
_DASH_SEP = r"(?:\s*(?:[-–—]|\bto\b)\s*)"

_HDR_ACTIVITY_RE = re.compile(r"\bActivity\s+Statement\b", re.IGNORECASE)
_HDR_BODY_SECTION_RE = re.compile(
    r"(?:^|\n)\s*(?:Net\s+Asset\s+Value|Change\s+in\s+NAV|Mark-to-Market|"
    r"Realized\s*&\s*Unrealized|Cash\s+Report|Open\s+Positions|Trades|Transactions|"
    r"Deposits\s*&\s*Withdrawals|Dividends|Withholding\s+Tax|Interest|Fees|"
    r"Financial\s+Instrument\s+Information|Codes|Notes/Legal\s+Notes)\b",
    re.IGNORECASE,
)
_HDR_PERIOD_LABEL_RE = re.compile(r"\b(?:Statement\s+)?Period\s*[:\-]\s*(.+)", re.IGNORECASE)
_HDR_MDY_RANGE_RE = re.compile(
    rf"\b({_MONTH_TOKEN})\.?\s+(\d{{1,2}}),?\s+(20\d{{2}}){_DASH_SEP}({_MONTH_TOKEN})\.?\s+(\d{{1,2}}),?\s+(20\d{{2}})\b",
    re.IGNORECASE,
)
_HDR_DMY_RANGE_RE = re.compile(
    rf"\b(\d{{1,2}})\s+({_MONTH_TOKEN})\.?,?\s+(20\d{{2}}){_DASH_SEP}(\d{{1,2}})\s+({_MONTH_TOKEN})\.?,?\s+(20\d{{2}})\b",
    re.IGNORECASE,
)
_HDR_ISO_RANGE_RE = re.compile(
    rf"\b(20\d{{2}})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01]){_DASH_SEP}(20\d{{2}})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b",
    re.IGNORECASE,
)
_HDR_MONTH_YEAR_RE = re.compile(rf"\b({_MONTH_TOKEN})\.?,?\s+(20\d{{2}})\b", re.IGNORECASE)
_HDR_ISO_MONTH_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])\b")
_HDR_BARE_YEAR_RE = re.compile(r"^(20\d{2})$")
_HDR_SKIP_PERIOD_LINE_RE = re.compile(
    r"^(?:Account\s+Information|Generated|Run\s+Date|Report\s+Date|Name\b|Account\b)",
    re.IGNORECASE,
)
_HDR_ACCOUNT_RE = re.compile(
    rf"^Account(?:[ \t]+(?:ID|Number|#))?[ \t]*[:\-]?\s*{_ACCOUNT_ID_PATTERN}",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class _PeriodFact:
    kind: Literal["monthly", "annual", "range", "year_only"]
    month: str = ""
    year: str = ""


@dataclass(frozen=True)
class _DownloadEvidenceCheck:
    account_status: Literal["verified", "contradicted", "unknown"]
    period_status: Literal["verified", "contradicted", "unknown"]
    contradiction_sources: tuple[str, ...] = ()

    @property
    def contradicted(self) -> bool:
        return self.account_status == "contradicted" or self.period_status == "contradicted"

    @property
    def verified(self) -> bool:
        return self.account_status == "verified" and self.period_status == "verified"


def _normalize_download_stem(name: str) -> str:
    """Strip host `NNN-` prefix, file extension, and Chrome ` (N)` duplicate suffixes."""
    base = _HOST_PREFIX_RE.sub("", Path(name).name)
    stem = Path(base).stem if Path(base).suffix else base
    return _CHROME_DUP_SUFFIX_RE.sub("", stem).strip()


def _extract_unique_account_id(text: str) -> str | None:
    found = {m.group(1).upper() for m in _ACCOUNT_ID_CI_RE.finditer(text or "")}
    return next(iter(found)) if len(found) == 1 else None


def _period_fact_from_dates(start: date, end: date) -> _PeriodFact | None:
    if end < start:
        return None
    if start.year != end.year:
        return _PeriodFact("range")
    year = str(start.year)
    if start.month == end.month:
        return _PeriodFact("monthly", month=start.strftime("%Y-%m"), year=year)
    if (start.month, start.day) == (1, 1) and (end.month, end.day) == (12, 31):
        return _PeriodFact("annual", year=year)
    return _PeriodFact("range", year=year)


def _extract_period_from_filename(stem: str) -> _PeriodFact | None:
    if not stem:
        return None
    m_dr = _FN_DATE_RANGE_RE.search(stem)
    if m_dr:
        try:
            d1 = date(int(m_dr.group(1)), int(m_dr.group(2)), int(m_dr.group(3)))
            d2 = date(int(m_dr.group(4)), int(m_dr.group(5)), int(m_dr.group(6)))
        except ValueError:
            return None
        return _period_fact_from_dates(d1, d2)

    # Full date ranges above describe the report. A lone ISO date can
    # instead be the generation date, including immediately after a tax year.
    stem = re.sub(r"(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)", " ", stem)
    m_mr = _FN_MONTH_RANGE_RE.search(stem)
    if m_mr:
        y1, mo1, y2, mo2 = m_mr.group(1), m_mr.group(2), m_mr.group(3), m_mr.group(4)
        if (y1, mo1) == (y2, mo2):
            return _PeriodFact(kind="monthly", month=f"{y1}-{mo1}", year=y1)
        if y1 == y2 and mo1 == "01" and mo2 == "12":
            return _PeriodFact("annual", year=y1)
        return _PeriodFact(kind="range", year=y1 if y1 == y2 else "")

    m_yr = _FN_YEAR_RANGE_RE.search(stem)
    if m_yr:
        y1, y2 = m_yr.group(1), m_yr.group(2)
        if y1 == y2:
            return _PeriodFact(kind="annual", year=y1)
        return _PeriodFact(kind="range")

    # A lone timestamp on a generic download can be its generation date.
    if not _ACCOUNT_ID_CI_RE.search(stem) and not re.search(r"(?i)activity|statement|tax", stem):
        return None
    months = set(_FN_SINGLE_MONTH_RE.findall(stem))
    if len(months) > 1:
        return None
    if months:
        y1, mo1 = months.pop()
        return _PeriodFact(kind="monthly", month=f"{y1}-{mo1}", year=y1)

    years = {m.group(1) for m in _FN_SINGLE_YEAR_RE.finditer(stem)}
    if len(years) == 1:
        return _PeriodFact(kind="year_only", year=next(iter(years)))
    return None


def _parse_header_period_text(text: str) -> _PeriodFact | None:
    cleaned = " ".join((text or "").split()).strip(" -–—:")
    if not cleaned:
        return None

    m_mdy = _HDR_MDY_RANGE_RE.search(cleaned)
    if m_mdy:
        try:
            d1 = date(int(m_mdy.group(3)), _MONTH_NAMES[m_mdy.group(1).lower()], int(m_mdy.group(2)))
            d2 = date(int(m_mdy.group(6)), _MONTH_NAMES[m_mdy.group(4).lower()], int(m_mdy.group(5)))
        except (ValueError, KeyError):
            return None
        return _period_fact_from_dates(d1, d2)

    m_dmy = _HDR_DMY_RANGE_RE.search(cleaned)
    if m_dmy:
        try:
            d1 = date(int(m_dmy.group(3)), _MONTH_NAMES[m_dmy.group(2).lower()], int(m_dmy.group(1)))
            d2 = date(int(m_dmy.group(6)), _MONTH_NAMES[m_dmy.group(5).lower()], int(m_dmy.group(4)))
        except (ValueError, KeyError):
            return None
        return _period_fact_from_dates(d1, d2)

    m_iso = _HDR_ISO_RANGE_RE.search(cleaned)
    if m_iso:
        try:
            d1 = date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            d2 = date(int(m_iso.group(4)), int(m_iso.group(5)), int(m_iso.group(6)))
        except ValueError:
            return None
        return _period_fact_from_dates(d1, d2)

    m_my = _HDR_MONTH_YEAR_RE.fullmatch(cleaned)
    if m_my:
        mo = _MONTH_NAMES.get(m_my.group(1).lower())
        if mo is not None:
            yr = m_my.group(2)
            return _PeriodFact(kind="monthly", month=f"{yr}-{mo:02d}", year=yr)

    m_im = _HDR_ISO_MONTH_RE.fullmatch(cleaned)
    if m_im:
        return _PeriodFact(kind="monthly", month=f"{m_im.group(1)}-{m_im.group(2)}", year=m_im.group(1))

    m_yr = _HDR_BARE_YEAR_RE.fullmatch(cleaned)
    if m_yr:
        return _PeriodFact(kind="annual", year=m_yr.group(1))
    return None


def _extract_activity_pdf_header_facts(path: Path) -> tuple[str | None, _PeriodFact | None]:
    """Bounded pypdf read of authoritative Activity Statement header fields only."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = reader.pages[:_PDF_HEADER_MAX_PAGES]
    except Exception:
        return None, None

    page_text = ""
    for page in pages:
        try:
            txt = (page.extract_text() or "")[:_PDF_HEADER_MAX_CHARS]
        except Exception:
            continue
        if _HDR_ACTIVITY_RE.search(txt):
            page_text = txt
            break
    if not page_text:
        return None, None

    m_title = _HDR_ACTIVITY_RE.search(page_text)
    if not m_title:
        return None, None

    header_slice = page_text[m_title.start() :]
    m_body = _HDR_BODY_SECTION_RE.search(header_slice)
    if m_body:
        header_slice = header_slice[: m_body.start()]
    lines = [ln.strip() for ln in header_slice.splitlines()][:_PDF_HEADER_MAX_LINES]
    header_text = "\n".join(lines)

    # Extract authoritative period from Activity Statement title/sub-lines or explicit Period label.
    period_fact: _PeriodFact | None = None
    first_line_tail = _HDR_ACTIVITY_RE.sub("", lines[0], count=1).strip() if lines else ""
    if first_line_tail:
        period_fact = _parse_header_period_text(first_line_tail)
    if period_fact is None:
        non_empty_after_title = [ln for ln in lines[1:] if ln][:3]
        for ln in non_empty_after_title:
            if _HDR_SKIP_PERIOD_LINE_RE.match(ln):
                break
            parsed = _parse_header_period_text(ln)
            if parsed is not None:
                period_fact = parsed
                break
    if period_fact is None:
        m_pl = _HDR_PERIOD_LABEL_RE.search(header_text)
        if m_pl:
            period_fact = _parse_header_period_text(m_pl.group(1))

    match = _HDR_ACCOUNT_RE.search(header_text)
    return (match[1].upper() if match else None), period_fact


def _compare_period_fact(
    fact: _PeriodFact | None,
    *,
    expected_period: str,
    cadence: Literal["monthly", "annual"],
) -> Literal["verified", "contradicted", "unknown"]:
    if fact is None:
        return "unknown"
    if cadence == "monthly":
        expected_year = expected_period[:4]
        if fact.kind == "monthly":
            return "verified" if fact.month == expected_period else "contradicted"
        if fact.kind in ("annual", "range"):
            return "contradicted"
        if fact.year and fact.year != expected_year:
            return "contradicted"
        return "unknown"
    if fact.kind in ("annual", "year_only"):
        return "verified" if fact.year == expected_period else "contradicted"
    if fact.kind == "monthly":
        return "contradicted"
    if fact.year == expected_period:
        # A newly opened account can have a partial first year.
        return "unknown"
    return "contradicted"


_Status = Literal["verified", "contradicted", "unknown"]


def _check_evidence(
    expected_rel: str,
    expected_period: str,
    cadence: Literal["monthly", "annual"],
    facts: list[tuple[str, str | None, _PeriodFact | None]],
) -> _DownloadEvidenceCheck:
    account: _Status = "unknown"
    period: _Status = "unknown"
    sources: list[str] = []
    for source, rel, fact in facts:
        if rel and expected_rel and account != "contradicted":
            account = "verified" if rel == expected_rel.upper() else "contradicted"
            if account == "contradicted":
                sources.append(source)
        status = _compare_period_fact(fact, expected_period=expected_period, cadence=cadence)
        if status == "contradicted":
            sources.append(source)
            period = status
        elif period == "unknown":
            period = status
    return _DownloadEvidenceCheck(account, period, tuple(dict.fromkeys(sources)))


def _filename_facts(path: Path) -> tuple[str, str | None, _PeriodFact | None]:
    stem = _normalize_download_stem(path.name)
    return "filename", _extract_unique_account_id(stem), _extract_period_from_filename(stem)


def _check_activity_pdf_download(
    path: Path,
    *,
    expected_rel: str,
    expected_period: str,
    cadence: Literal["monthly", "annual"],
) -> _DownloadEvidenceCheck:
    return _check_evidence(
        expected_rel, expected_period, cadence,
        [_filename_facts(path), ("pdf_header", *_extract_activity_pdf_header_facts(path))],
    )


def _check_tax_zip_download(
    path: Path,
    *,
    expected_rel: str,
    expected_year: str,
) -> _DownloadEvidenceCheck:
    facts = [_filename_facts(path)]
    # IBKR names tax forms <account>.<year>.<type>.<ext>. A year on an
    # auxiliary file (instructions, release notes) is not a tax year.
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist()[:_ZIP_MAX_MEMBERS]:
                name = info.filename.replace("\\", "/")
                base = Path(name).name
                if info.is_dir() or name.startswith("__MACOSX/") or base.startswith("."):
                    continue
                for match in _TAX_MEMBER_ACCT_YEAR_RE.finditer(base):
                    facts.append(("zip_members", match[1].upper(), _PeriodFact("annual", year=match[2])))
    except (OSError, ValueError, zipfile.BadZipFile):
        pass  # validate_zip still checks the archive before publication.
    return _check_evidence(expected_rel, expected_year, "annual", facts)


def _record_download_contradiction(
    stage: Stage,
    artifact_id: str,
    period_tag: str,
    check: _DownloadEvidenceCheck,
) -> None:
    acct_bad = check.account_status == "contradicted"
    period_bad = check.period_status == "contradicted"
    sources = ",".join(check.contradiction_sources) or "download"
    if acct_bad and period_bad:
        reason = f"identity_mismatch:{period_tag}"
        detail = f"downloaded file contradicts selected account and requested period ({sources})"
    elif acct_bad:
        reason = f"account_mismatch:{period_tag}"
        detail = f"downloaded file contradicts selected account ({sources})"
    else:
        reason = f"period_mismatch:{period_tag}"
        detail = f"downloaded file period contradicts requested period ({sources})"
    stage.skip(artifact_id, reason, exhausted=False)
    stage.error(f"{artifact_id} {period_tag}: {detail}", artifact_id=artifact_id)


def _iter_completed_months(start_date: date, end_date: date, *, today: date | None = None) -> list[tuple[int, int]]:
    """Return completed calendar ``(year, month)`` pairs overlapping ``[start_date, end_date]``."""
    ref_today = today or date.today()
    cur_ym = (ref_today.year, ref_today.month)
    out: list[tuple[int, int]] = []
    y, m = start_date.year, start_date.month
    while (y, m) <= (end_date.year, end_date.month):
        if (y, m) < cur_ym:
            out.append((y, m))
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
    return out


def _tax_years_for_window(start_date: date, end_date: date) -> list[int]:
    """Return tax years to check for ``[start_date, end_date]``.

    IBKR publishes prior-year tax forms (1042-S, CRS, Dividend/FX reports) in Q1/Q2
    of the following calendar year, so same-year windows also check ``start_date.year - 1``
    (existing years are skipped cleanly via ``skip_known_existing``).
    """
    start_year = start_date.year - 1 if start_date.year == end_date.year else start_date.year
    return list(range(start_year, end_date.year + 1))


def _tax_forms_may_be_unpublished(year: int, *, today: date | None = None) -> bool:
    """True until mid-year after `year`: IBKR publishes its forms in Q1/Q2 of the following year."""
    return (today or date.today()) < date(year + 1, 7, 1)


def _reports_url_for_origin(current_url: str) -> str:
    parsed = urlparse(current_url or IBKR_LOGIN_URL)
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc or "portal.interactivebrokers.com"
    return f"{scheme}://{netloc}/AccountManagement/AmAuthentication?action=TaxReports"


def _is_interrupted_navigation(exc: BaseException) -> bool:
    """True when our goto lost a race with a navigation the portal started itself."""
    text = str(exc)
    return "ERR_ABORTED" in text or "interrupted by another navigation" in text


def _extract_rel_from_text(text: str) -> str:
    m = _ACCOUNT_ID_RE.search(text or "")
    return m.group(1) if m else ""


def _ibkr_filename(kind: str, period: str, ext: str, *, rel: str = "") -> str:
    return format_artifact_filename(
        "ibkr",
        kind=kind,
        period=period,
        ext=ext,
        rel=rel.lower() if rel else "",
    )


def resolve_ibkr_artifacts(raw: str) -> tuple[str, ...]:
    tokens = [t.strip() for t in (raw or "").split(",") if t.strip()]
    return IbkrProvider.spec.resolve_artifacts(tokens)


class IbkrProvider:
    """Async ``Provider`` for Interactive Brokers Client Portal PDFs and Tax Documents."""

    spec = ProviderSpec(
        id="ibkr",
        display_name="Interactive Brokers",
        target=WebTarget(
            login_url=IBKR_LOGIN_URL,
            allowed_hosts=IBKR_ALLOWED_HOSTS,
        ),
        artifacts=(
            ArtifactSpec(
                id="tax-forms",
                default=True,
                description="Annual Tax Forms & Information Statements ZIP (1042-S, CRS, FX, Dividends)",
                validator=validate_zip,
                aliases=("tax", "tax-documents", "1042s", "tax-zip"),
                period_mode="listing",
                cadence="annual",
                category="tax",
                format="zip",
                content_addressed=True,
            ),
            ArtifactSpec(
                id="activity-statement-pdf",
                default=True,
                description="Monthly Activity Statement PDF",
                validator=validate_pdf,
                aliases=("statement", "statements", "monthly", "pdf"),
                period_mode="single_period",
                cadence="monthly",
                category="statement",
                format="pdf",
                content_addressed=False,
            ),
            ArtifactSpec(
                id="activity-statement-annual-pdf",
                default=False,
                description="Annual Activity Statement PDF",
                validator=validate_pdf,
                aliases=("annual", "annual-pdf"),
                period_mode="single_period",
                cadence="annual",
                category="statement",
                format="pdf",
                content_addressed=False,
                archive=True,
            ),
        ),
        options=(
            OptionSpec(
                name="region",
                type="str",
                default="global",
                choices=tuple(IBKR_REGION_HOSTS.keys()),
                help="IBKR regional entity portal (start on your account's regional entity to avoid session hand-off expiry)",
            ),
        ),
        supports_accounts=False,
    )

    def resolve_target(self, req: FetchRequest | AccountsRequest) -> WebTarget:
        region = str(req.options.get("region") or "global").strip().lower() or "global"
        host = IBKR_REGION_HOSTS.get(region)
        if not host:
            raise ValueError(
                f"Unknown IBKR region {region!r}; expected one of {', '.join(IBKR_REGION_HOSTS)}"
            )
        return WebTarget(
            login_url=f"https://{host}/sso/Login?deepLinkTo=/",
            allowed_hosts=IBKR_ALLOWED_HOSTS,
        )

    def is_post_login_url(self, url: str) -> bool:
        if not is_allowed_post_login_url(url, allowed_hosts=self.spec.allowed_hosts):
            return False
        low = (url or "").lower()
        if "/sso/login" in low or "/sso/logout" in low or "login.jsp" in low:
            return False
        return "/portal/" in low or "/accountmanagement/" in low

    async def is_logged_in(self, page: Page) -> bool:
        try:
            url = await page.url()
        except Exception:
            return False
        if not self.is_post_login_url(url):
            return False
        try:
            has_shell = bool(
                await page.evaluate(
                    """() => {
                        const hasLoginForm = Boolean(
                            document.querySelector('input[name="username"], input[name="password"], form[action*="Login"]')
                        );
                        if (hasLoginForm) return false;
                        const hasShell = Boolean(
                            document.querySelector('#page-head, [role="tab"], button.nav-item, ._btn.link')
                        );
                        return hasShell;
                    }"""
                )
            )
        except Exception:
            return False
        if not has_shell:
            return False
        # The portal shell also renders on a host the session does not belong to; only the portal's own
        # session check tells a usable login apart from one IBKR is about to expire.
        try:
            return bool(
                await page.evaluate(
                    """async () => {
                        try {
                            const r = await fetch('/portal.proxy/v1/portal/sso/validate', {credentials: 'include', cache: 'no-store'});
                            return r.ok;
                        } catch (e) {
                            return false;
                        }
                    }"""
                )
            )
        except Exception:
            return False

    async def _dismiss_announcements(self, page: Page) -> None:
        with contextlib.suppress(Exception):
            await page.evaluate(
                """() => {
                    const btns = Array.from(document.querySelectorAll('._dlgo button'));
                    const dismiss = btns.find(b => /dismiss/i.test(b.innerText || ''));
                    if (dismiss && dismiss.offsetParent !== null) dismiss.click();
                }"""
            )

    async def _wait_for_settled_page(self, page: Page) -> None:
        """Wait until IBKR's post-login hand-off stops navigating (same URL, document complete).

        Login is detected as soon as the portal shell appears, which can be on the bare portal host
        before IBKR moves the session to the regional host (or reloads the portal). Navigating while
        that is in flight gets ERR_ABORTED. Polls rather than wall-clock time keep this deterministic.
        """
        last_url = ""
        stable = 0
        for _ in range(_SETTLE_MAX_POLLS):
            try:
                url = await page.url()
                ready = bool(
                    await page.evaluate(
                        """() => document.readyState === 'complete' && Boolean(document.body && document.body.childElementCount)"""
                    )
                )
            except Exception:
                url, ready = "", False
            stable = stable + 1 if ready and url == last_url else 0
            if stable >= _SETTLE_STABLE_POLLS:
                return
            last_url = url
            await page.sleep(_SETTLE_POLL_S)

    async def _ensure_reports_page(self, page: Page) -> None:
        for attempt in range(1, _REPORTS_NAV_ATTEMPTS + 1):
            await self._wait_for_settled_page(page)
            cur_url = await page.url()
            if "action=taxreports" in cur_url.lower():
                break
            try:
                await page.goto(_reports_url_for_origin(cur_url), timeout_ms=30_000)
                break
            except Exception as exc:
                if attempt == _REPORTS_NAV_ATTEMPTS or not _is_interrupted_navigation(exc):
                    raise
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            ready = bool(
                await page.evaluate(
                    """() => Boolean(document.querySelector('#page-head') && document.querySelector('[role="tab"]'))"""
                )
            )
            if ready:
                return
            await page.sleep(0.3)
        raise RuntimeError("IBKR Reports page did not finish loading (#page-head / [role='tab'] not found).")

    async def _extract_rel(self, page: Page) -> str:
        try:
            head_text = str(
                await page.evaluate(
                    """() => {
                        const head = document.querySelector('#page-head');
                        return head ? (head.innerText || '') : (document.body ? document.body.innerText.slice(0, 1000) : '');
                    }"""
                )
                or ""
            )
        except Exception:
            return ""
        return _extract_rel_from_text(head_text)

    async def _switch_tab(self, page: Page, tab_label: str) -> None:
        clicked = bool(
            await page.evaluate(
                """(label) => {
                    const want = String(label || '').trim().toLowerCase();
                    const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
                    const match = tabs.find(t => (t.innerText || '').trim().toLowerCase() === want);
                    if (!match) return false;
                    if (match.getAttribute('aria-selected') !== 'true') match.click();
                    return true;
                }""",
                tab_label,
            )
        )
        if not clicked:
            raise RuntimeError(f"IBKR Reports tab {tab_label!r} not found.")
        await page.sleep(0.8)

    async def _fetch_tax_forms(self, page: Page, req: FetchRequest, stage: Stage, *, rel: str) -> None:
        await self._switch_tab(page, "Tax Documents")
        # Wait for the Tax Year select to populate
        deadline = time.monotonic() + 15.0
        available_years: list[str] = []
        while time.monotonic() < deadline:
            available_years = list(
                await page.evaluate(
                    """() => {
                        const sel = document.querySelector('select[aria-label="Select a Tax Year"]');
                        if (!sel) return [];
                        return Array.from(sel.options)
                            .map(o => String(o.text || '').trim())
                            .filter(t => /^20\\d{2}$/.test(t));
                    }"""
                )
                or []
            )
            if available_years:
                break
            await page.sleep(0.3)

        years_to_check = _tax_years_for_window(req.period_start, req.period_end)
        had_error = False
        none_stated = not available_years and await page_states_empty(
            page, _NO_TAX_FORMS_PATTERN, within=_TAX_PANEL
        )
        for yr in years_to_check:
            yr_str = str(yr)
            dest_name = _ibkr_filename("tax-forms", yr_str, ".zip", rel=rel)
            if not available_years and not none_stated:
                stage.skip("tax-forms", f"year-list-not-loaded:{yr_str}", exhausted=False)
                had_error = True
                continue
            if stage.skip_known_existing("tax-forms", dest_name):
                continue
            meta = {"rel": rel} if rel else {}
            if req.skip_existing and stage._reuse_from_manifest(
                dest_name,
                artifact_id="tax-forms",
                kind="tax-forms",
                period=yr_str,
                scope="account",
                meta=meta,
                validator=validate_zip,
                content_addressed=True,
            ) is not None:
                continue
            if yr_str not in available_years:
                stage.skip("tax-forms", f"year-unavailable:{yr_str}", exhausted=True)
                continue

            selected = bool(
                await page.evaluate(
                    """(yrStr) => {
                        const sel = document.querySelector('select[aria-label="Select a Tax Year"]');
                        if (!sel) return false;
                        const opt = Array.from(sel.options).find(o => String(o.text || '').trim() === yrStr);
                        if (!opt) return false;
                        sel.value = opt.value;
                        sel.dispatchEvent(new Event('input', { bubbles: true }));
                        sel.dispatchEvent(new Event('change', { bubbles: true }));
                        return sel.value === opt.value;
                    }""",
                    yr_str,
                )
            )
            if not selected:
                stage.skip("tax-forms", f"year-select-failed:{yr_str}", exhausted=False)
                had_error = True
                continue

            # Wait for the "Download All" button for this year to appear
            dl_ready = False
            dl_deadline = time.monotonic() + 15.0
            while time.monotonic() < dl_deadline:
                dl_ready = bool(
                    await page.evaluate(
                        """() => {
                            const btn = document.querySelector(".panel-body.tax-forms a[ng-click*=\\"getTaxFormOrReport('zip'\\"]");
                            const spinner = document.querySelector('.panel-body.tax-forms .fa-spinner');
                            return Boolean(btn && btn.offsetParent !== null && (!spinner || spinner.offsetParent === null));
                        }"""
                    )
                )
                if dl_ready:
                    break
                await page.sleep(0.3)

            if not dl_ready:
                # Forms for a year appear after it ends, so a year IBKR lists early may have none yet.
                # For an older year the missing link means the panel was not read.
                settled = await page.evaluate(
                    """() => {
                        const shown = (el) => Boolean(el && el.offsetParent !== null);
                        return shown(document.querySelector('.panel-body.tax-forms'))
                            && !shown(document.querySelector('.panel-body.tax-forms .fa-spinner'));
                    }"""
                ) is True
                none_yet = settled and (
                    _tax_forms_may_be_unpublished(yr) or await page_states_empty(page, _NO_TAX_FORMS_PATTERN, within=_TAX_PANEL)
                )
                stage.skip("tax-forms", f"no-download-all:{yr_str}", exhausted=none_yet)
                had_error = had_error or not none_yet
                continue

            try:
                dl = await page.download(
                    Click(".panel-body.tax-forms a[ng-click*=\"getTaxFormOrReport('zip'\"]", timeout_ms=15_000),
                    suffixes=(".zip",),
                    timeout_s=45.0,
                )
            except DownloadTimeoutError:
                stage.skip("tax-forms", f"download_timeout:{yr_str}", exhausted=False)
                stage.error(f"tax-forms {yr_str}: download_timeout", artifact_id="tax-forms")
                had_error = True
                continue

            check = _check_tax_zip_download(dl, expected_rel=rel, expected_year=yr_str)
            if check.contradicted:
                _record_download_contradiction(stage, "tax-forms", yr_str, check)
                had_error = True
                continue

            stage.add(
                dl,
                artifact_id="tax-forms",
                kind="tax-forms",
                period=yr_str,
                filename=dest_name,
                scope="account",
                reuse_on_collision=False,
                meta={**meta, "identity_policy": "source-v1"},
                validator=validate_zip,
                content_addressed=True,
            )

        stage.observe_artifact_complete("tax-forms", not had_error)
        stage.record_coverage(
            "tax-forms",
            covered_from=req.period_start.isoformat() if not had_error else "",
            covered_to=req.period_end.isoformat() if not had_error else "",
            exhausted=not had_error,
            account_refs=[rel] if rel else None,
        )

    async def _open_activity_modal(self, page: Page) -> None:
        run_deadline = time.monotonic() + 15.0
        opened = False
        while time.monotonic() < run_deadline:
            opened = bool(
                await page.evaluate(
                    """() => {
                        const btns = Array.from(document.querySelectorAll('a[ng-click*="openOptionsModal"]'));
                        if (!btns.length) return false;
                        btns[0].click();
                        return true;
                    }"""
                )
            )
            if opened:
                break
            await page.sleep(0.3)
        if not opened:
            raise RuntimeError("IBKR Activity Statement 'Run' button not found.")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            ready = bool(
                await page.evaluate(
                    """() => {
                        const sel = document.querySelector('.modal select[ng-model="ctrl.period"]');
                        return Boolean(sel && sel.offsetParent !== null && sel.options.length >= 2);
                    }"""
                )
            )
            if ready:
                await page.sleep(0.3)
                return
            await page.sleep(0.2)
        raise RuntimeError("IBKR Activity Statement options modal did not open.")

    async def _activity_modal_visible(self, page: Page) -> bool:
        return bool(
            await page.evaluate(
                """() => {
                    const sel = document.querySelector('.modal select[ng-model="ctrl.period"]');
                    return Boolean(sel && sel.offsetParent !== null && sel.options.length >= 2);
                }"""
            )
        )

    async def _close_activity_modal(self, page: Page) -> None:
        with contextlib.suppress(Exception):
            await page.evaluate(
                """() => {
                    const close = document.querySelector('.modal button.close, .modal [ng-click*="cancel"], .modal [ng-click*="close"]');
                    if (close) close.click();
                }"""
            )
            await page.sleep(0.3)

    async def _select_modal_period(self, page: Page, period_value: str, option_pattern: str) -> list[str]:
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            selected = await page.evaluate(
                """(val) => {
                    const sel = document.querySelector('.modal select[ng-model="ctrl.period"]');
                    if (!sel) return false;
                    if (sel.value !== val) {
                        sel.value = val;
                        sel.dispatchEvent(new Event('input', { bubbles: true }));
                        sel.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                    return sel.value === val;
                }""",
                period_value,
            )
            await page.sleep(0.4)
            if not selected:
                continue
            opts = list(
                await page.evaluate(
                    """(pat) => {
                        const sel = document.querySelector('.modal select[ng-model="ctrl.reportDate"], .modal select[name="reportDate"]');
                        if (!sel) return [];
                        const re = new RegExp(pat);
                        return Array.from(sel.options)
                            .map(o => String(o.value || ''))
                            .filter(v => re.test(v));
                    }""",
                    option_pattern,
                )
                or []
            )
            if opts:
                return opts
        return []

    async def _select_modal_report_date(self, page: Page, opt_val: str) -> bool:
        return bool(
            await page.evaluate(
                """(val) => {
                    const sel = document.querySelector('.modal select[ng-model="ctrl.reportDate"], .modal select[name="reportDate"]');
                    if (!sel) return false;
                    sel.value = val;
                    sel.dispatchEvent(new Event('input', { bubbles: true }));
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                    return sel.value === val;
                }""",
                opt_val,
            )
        )

    async def _fetch_activity_pdfs(
        self,
        page: Page,
        req: FetchRequest,
        stage: Stage,
        *,
        rel: str,
        artifact_id: str,
        kind: str,
        period_value: str,
        option_pattern: str,
        targets: list[tuple[str, str]],  # (option_value, period_tag)
    ) -> None:
        if not targets:
            # No period in the range has ended yet, so there was nothing to check.
            stage.skip(artifact_id, "not-issued:current-period", exhausted=False)
            stage.record_coverage(artifact_id, exhausted=False, truncated_reason="not_issued")
            return
        cadence: Literal["monthly", "annual"] = "annual" if period_value == "string:YEARLY" else "monthly"
        await self._switch_tab(page, "Statements")
        await self._open_activity_modal(page)
        had_error = False
        try:
            available_opts = set(await self._select_modal_period(page, period_value, option_pattern))
            meta = {"rel": rel} if rel else {}
            for opt_val, period_tag in targets:
                dest_name = _ibkr_filename(kind, period_tag, ".pdf", rel=rel)
                if not available_opts:
                    stage.skip(artifact_id, f"period-list-not-loaded:{period_tag}", exhausted=False)
                    had_error = True
                    continue
                if stage.skip_known_existing(artifact_id, dest_name):
                    continue
                if req.skip_existing and stage._reuse_from_manifest(
                    dest_name,
                    artifact_id=artifact_id,
                    kind=kind,
                    period=period_tag,
                    scope="account",
                    meta=meta,
                    validator=validate_pdf,
                    content_addressed=False,
                ) is not None:
                    continue
                if opt_val not in available_opts:
                    stage.skip(artifact_id, f"period-unavailable:{period_tag}", exhausted=True)
                    continue
                # "Download PDF" hides the Run modal (display:none, selections kept), so every
                # back-to-back statement after the first must reopen it.
                if not await self._activity_modal_visible(page):
                    await self._open_activity_modal(page)
                    await self._select_modal_period(page, period_value, option_pattern)

                if not await self._select_modal_report_date(page, opt_val):
                    stage.skip(artifact_id, f"period-select-failed:{period_tag}", exhausted=False)
                    had_error = True
                    continue
                await page.sleep(0.5)

                dl: Path | None = None
                select_failed = False
                for attempt in range(2):
                    if attempt > 0:
                        if not await self._activity_modal_visible(page):
                            await self._open_activity_modal(page)
                        await self._select_modal_period(page, period_value, option_pattern)
                        if not await self._select_modal_report_date(page, opt_val):
                            select_failed = True
                            break
                        await page.sleep(0.5)
                    try:
                        dl = await page.download(
                            Click(
                                ".modal button:has-text('Download PDF'), .modal a:has-text('Download PDF')",
                                timeout_ms=15_000,
                            ),
                            suffixes=(".pdf",),
                            timeout_s=60.0,
                        )
                        break
                    except DownloadTimeoutError:
                        dl = None
                        if attempt == 0:
                            await page.sleep(1.5)
                if select_failed:
                    stage.skip(artifact_id, f"period-select-failed:{period_tag}", exhausted=False)
                    had_error = True
                    continue
                if dl is None:
                    stage.skip(artifact_id, f"download_timeout:{period_tag}", exhausted=False)
                    stage.error(f"{artifact_id} {period_tag}: download_timeout", artifact_id=artifact_id)
                    had_error = True
                    continue

                check = _check_activity_pdf_download(
                    dl,
                    expected_rel=rel,
                    expected_period=period_tag,
                    cadence=cadence,
                )
                if check.contradicted:
                    _record_download_contradiction(stage, artifact_id, period_tag, check)
                    had_error = True
                    continue

                stage.add(
                    dl,
                    artifact_id=artifact_id,
                    kind=kind,
                    period=period_tag,
                    filename=dest_name,
                    scope="account",
                    reuse_on_collision=False,
                    meta={**meta, "identity_policy": "source-v1"},
                    validator=validate_pdf,
                    content_addressed=False,
                )
        finally:
            await self._close_activity_modal(page)

        stage.observe_artifact_complete(artifact_id, not had_error)
        stage.record_coverage(
            artifact_id,
            covered_from=req.period_start.isoformat() if not had_error else "",
            covered_to=req.period_end.isoformat() if not had_error else "",
            exhausted=not had_error,
            account_refs=[rel] if rel else None,
        )

    async def fetch(self, page: Page, req: FetchRequest, stage: Stage) -> None:
        if req.existing_keys:
            stage.add_existing_keys(req.existing_keys)
        artifacts = self.spec.resolve_artifacts(req.artifacts)

        await self._dismiss_announcements(page)
        await self._ensure_reports_page(page)
        rel = await self._extract_rel(page)
        if rel:
            stage.observe_account(rel, kind="brokerage")

        if "tax-forms" in artifacts:
            await self._fetch_tax_forms(page, req, stage, rel=rel)

        if "activity-statement-pdf" in artifacts:
            months = _iter_completed_months(req.period_start, req.period_end)
            monthly_targets = [(f"string:{y:04d}{m:02d}", f"{y:04d}-{m:02d}") for y, m in months]
            await self._fetch_activity_pdfs(
                page,
                req,
                stage,
                rel=rel,
                artifact_id="activity-statement-pdf",
                kind="activity-statement",
                period_value="string:MONTHLY",
                option_pattern=r"^string:20\d{4}$",
                targets=monthly_targets,
            )

        if "activity-statement-annual-pdf" in artifacts:
            years = _tax_years_for_window(req.period_start, req.period_end)
            annual_targets = [(f"string:{y:04d}", f"{y:04d}") for y in years]
            await self._fetch_activity_pdfs(
                page,
                req,
                stage,
                rel=rel,
                artifact_id="activity-statement-annual-pdf",
                kind="activity-statement-annual",
                period_value="string:YEARLY",
                option_pattern=r"^string:20\d{2}$",
                targets=annual_targets,
            )

    async def logoff(self, page: Page) -> None:
        with contextlib.suppress(Exception):
            await page.evaluate(
                """() => {
                    const btns = Array.from(document.querySelectorAll('button, a'));
                    const acct = btns.find(b => (b.getAttribute('aria-label') || b.innerText || '').trim() === 'Account');
                    if (acct) acct.click();
                }"""
            )
            await page.sleep(0.4)
            await page.evaluate(
                """() => {
                    const btn = Array.from(document.querySelectorAll('button')).find(
                        b => /^Log Out$/i.test((b.innerText || '').trim())
                    );
                    if (btn) btn.click();
                }"""
            )
            await page.sleep(0.8)
