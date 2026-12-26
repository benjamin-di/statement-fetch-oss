"""PayPal personal account deterministic Zero-LLM async provider (`www.paypal.com/reports`).

Implements the public `statement_fetch.api.Provider` contract for any web host
(`--host playwright`, `--host chrome`, `--host chrome-attach`).

PayPal has no reporting API for personal accounts, but its Reports pages are thin clients over
same-origin JSON endpoints. After the human sign-in the provider stays on `/reports/...` and calls
those endpoints with the page's CSRF token, so no menus, date pickers or dialogs are driven:

  - `statement-pdf`: "Statements - monthly and custom" (report type `MSRCSR`), one PDF per
    requested range, created on demand and generated asynchronously (usually within minutes).
  - `activity-csv`: "Activity report" (report type `DLOG`, balance-affecting transactions), one CSV
    per requested range, also generated asynchronously.

Reports that already exist for a month (from an earlier run or made by hand) are reused, so a
report still generating when a run's wait ends is simply downloaded by the next run.
"""
from __future__ import annotations

import base64
import calendar
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..api import (
    ArtifactSpec,
    FetchRequest,
    OptionSpec,
    Page,
    ProviderSpec,
    SessionClosedError,
    Stage,
    WebTarget,
    format_artifact_filename,
    is_allowed_post_login_url,
    load_manifest,
    sha256_file,
    validate_csv,
    validate_pdf,
)

PAYPAL_LOGIN_URL = "https://www.paypal.com/signin"
PAYPAL_STATEMENTS_URL = "https://www.paypal.com/reports/accountStatements"
PAYPAL_ACTIVITY_URL = "https://www.paypal.com/reports/dlog"
PAYPAL_LOGOUT_URL = "https://www.paypal.com/signout"
PAYPAL_HOSTS = ("www.paypal.com",)

STATEMENT_ARTIFACT = "statement-pdf"
ACTIVITY_ARTIFACT = "activity-csv"

# Only these same-origin endpoints may be called from the page.
_API_LIST_STATEMENTS = "/reports/apis/rux/reports/list"
_API_CREATE_STATEMENT = "/reports/apis/rux/report/create"
_API_DOWNLOAD_STATEMENT = "/reports/apis/rux/report/download"
_API_DLOG = "/reports/apis/dlog/ql"
_API_COMMON = "/reports/apis/common/ql"
_ALLOWED_API_PATHS = frozenset(
    {_API_LIST_STATEMENTS, _API_CREATE_STATEMENT, _API_DOWNLOAD_STATEMENT, _API_DLOG, _API_COMMON}
)
_REPORT_FILE_RE = re.compile(r"^s3://[A-Za-z0-9._/-]{1,300}\.(?:PDF|CSV|pdf|csv)$")

_STATEMENT_LIST_MAX_PAGES = 10
DEFAULT_REPORT_WAIT_S = 1200.0
_POLL_INTERVAL_S = 10.0
# Activity reports reach back 7 years; statements only cover ranges within the past 3 years.
_LOOKBACK_DAYS = 7 * 365
_STATEMENT_LOOKBACK_DAYS = 3 * 365
# A statement request PayPal answered with an internal error can still leave a History row that
# stays "InProgress" for good; one older than this is treated as dead and requested again.
_STALE_PENDING = timedelta(minutes=30)

# `args = {path, body, binary, filename}`. Reads the CSRF token PayPal embeds in the Reports page
# state (`"_csrf":"..."`), then POSTs JSON. JSON replies are trimmed by `pick` before returning so
# they stay under hosts' evaluate size limits.
_API_EXPR = """async (args) => {
  const tokenOf = async (force) => {
    if (!force && window.__sfPaypalCsrf) return window.__sfPaypalCsrf;
    const html = await (await fetch(window.location.pathname, { credentials: 'include' })).text();
    const m = html.match(/"_csrf":("(?:[^"\\\\]|\\\\.)*")/);
    if (!m) return '';
    window.__sfPaypalCsrf = JSON.parse(m[1]);
    return window.__sfPaypalCsrf;
  };
  const call = async (force) => {
    const tok = await tokenOf(force);
    if (!tok) return { ok: false, error: 'no_csrf' };
    const res = await fetch(args.path, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'content-type': 'application/json',
        'accept': 'application/json',
        'x-csrf-token': tok,
        'x-requested-with': 'XMLHttpRequest',
      },
      body: JSON.stringify(args.body),
    });
    if (!res.ok) return { ok: false, status: res.status };
    const ct = res.headers.get('content-type') || '';
    if (!/json/i.test(ct)) return { ok: false, status: res.status, error: 'not_json' };
    return { ok: true, json: await res.json() };
  };
  let out = await call(false);
  if (!out.ok && out.status === 403) out = await call(true);
  if (!out.ok) return out;
  const j = out.json;
  const first = Array.isArray(j) ? j[0] : j;
  if (args.pick === 'statements') {
    const reports = ((first && first.reports) || []).map((r) => {
      const a = (r && r.action && r.action.value) || {};
      return {
        status: String(a.status || (r.reportStatus && r.reportStatus.value) || ''),
        format: String(a.fileFormat || (r.fileFormat && r.fileFormat.value) || ''),
        start: String(a.start_time || ''),
        end: String(a.end_time || ''),
        files: Array.isArray(a.fileNames) ? a.fileNames.map(String) : (Array.isArray(a.url) ? a.url.map(String) : []),
        id: String(a.document_id || ''),
        created: String(a.createdOn || ''),
      };
    });
    return { ok: true, reports, hasMore: String((first && first.hasMore) || '') === 'true' };
  }
  if (args.pick === 'activity') {
    const data = (first && first.data) || {};
    const past = (data.pastHistory && data.pastHistory.reportDetails) || [];
    const tz = String((data.dlogRefreshInfo && data.dlogRefreshInfo.request) || '');
    const reports = past.map((r) => ({
      status: String(r.status || ''),
      format: String(r.documentFileFormat || ''),
      start: String(r.documentStartDate || ''),
      end: String(r.documentEndDate || ''),
      files: Array.isArray(r.downloadUrls) ? r.downloadUrls.map(String) : [],
      id: String(r.documentGenId || ''),
    }));
    return { ok: true, reports, tz };
  }
  if (args.pick === 'created') {
    const id = Array.isArray(j) && j[0] ? String(j[0].document_id || '') : '';
    if (id) return { ok: true, id };
    // No report id: describe the reply (shape and any short error text) so a refusal is diagnosable.
    const keys = (o) => (o && typeof o === 'object' ? Object.keys(o).slice(0, 12).join(',') : typeof o);
    const texts = [];
    const walk = (o, depth) => {
      if (!o || typeof o !== 'object' || depth > 3 || texts.length >= 4) return;
      for (const [k, v] of Object.entries(o)) {
        if (typeof v === 'string' && /message|error|code|reason|alert|status/i.test(k)) texts.push(k + '=' + v.slice(0, 120));
        else if (typeof v === 'object') walk(v, depth + 1);
      }
    };
    walk(j, 0);
    return { ok: false, error: 'no_report_id', shape: (Array.isArray(j) ? 'array[' + j.length + ']:' + keys(j[0]) : 'object:' + keys(j)) + (texts.length ? ' ' + texts.join('; ') : '') };
  }
  return { ok: true };
}"""

# Same request as `_API_EXPR`, but the reply is a file. Its bytes stay in the page as base64 and are
# read back in slices (`_READ_CHUNK_EXPR`) small enough for every host's evaluate size limit, so no
# browser download (and no "download multiple files" prompt) is involved.
_FETCH_FILE_EXPR = """async (args) => {
  const tokenOf = async (force) => {
    if (!force && window.__sfPaypalCsrf) return window.__sfPaypalCsrf;
    const html = await (await fetch(window.location.pathname, { credentials: 'include' })).text();
    const m = html.match(/"_csrf":("(?:[^"\\\\]|\\\\.)*")/);
    if (!m) return '';
    window.__sfPaypalCsrf = JSON.parse(m[1]);
    return window.__sfPaypalCsrf;
  };
  const call = async (force) => fetch(args.path, {
    method: 'POST',
    credentials: 'include',
    headers: {
      'content-type': 'application/json',
      'accept': '*/*',
      'x-csrf-token': await tokenOf(force),
      'x-requested-with': 'XMLHttpRequest',
    },
    body: JSON.stringify(args.body),
  });
  let res = await call(false);
  if (res.status === 403) res = await call(true);
  if (!res.ok) return { ok: false, status: res.status };
  const bytes = new Uint8Array(await res.arrayBuffer());
  if (bytes.length > args.maxBytes) return { ok: false, status: 'too_large', size: bytes.length };
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  const b64 = btoa(bin);
  const key = 'p_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 10);
  globalThis.__sfPaypalBuf = globalThis.__sfPaypalBuf || Object.create(null);
  globalThis.__sfPaypalBuf[key] = b64;
  return { ok: true, key, totalLen: b64.length };
}"""

_READ_CHUNK_EXPR = """(args) => {
  const buf = (globalThis.__sfPaypalBuf || {})[args.key];
  if (typeof buf !== 'string') return null;
  const part = buf.slice(args.start, args.start + args.len);
  if (args.start + args.len >= buf.length) delete globalThis.__sfPaypalBuf[args.key];
  return part;
}"""

_CHUNK_CHARS = 30_000
_MAX_FILE_BYTES = 20 * 1024 * 1024


DEFAULT_TIMEZONE = "UTC"
_UTC_ZONE = ZoneInfo("UTC")


class PaypalApiError(RuntimeError):
    """A PayPal Reports endpoint refused a call or answered in an unexpected shape."""


def resolve_timezone(raw: str | None) -> tuple[str, ZoneInfo]:
    """Validate an IANA timezone name (defaulting to ``UTC``) and return ``(name, ZoneInfo)``."""
    name = (raw or "").strip() or DEFAULT_TIMEZONE
    try:
        return name, ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown IANA timezone {name!r}; expected e.g. 'UTC' or 'America/New_York'") from exc


def local_to_utc(local: datetime, tz: ZoneInfo = _UTC_ZONE) -> datetime:
    """Convert naive wall-clock ``local`` in ``tz`` to an aware UTC ``datetime``."""
    return local.replace(tzinfo=tz).astimezone(UTC)


def utc_to_local(dt_utc: datetime, tz: ZoneInfo = _UTC_ZONE) -> datetime:
    """Convert a UTC ``datetime`` (naive or aware) to naive wall-clock time in ``tz``."""
    aware = dt_utc.replace(tzinfo=UTC) if dt_utc.tzinfo is None else dt_utc.astimezone(UTC)
    return aware.astimezone(tz).replace(tzinfo=None)


def today_in_tz(tz: ZoneInfo = _UTC_ZONE, now_utc: datetime | None = None) -> date:
    """Today's date on the account's calendar in ``tz``."""
    now = now_utc or datetime.now(UTC)
    aware = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    return aware.astimezone(tz).date()


@dataclass(frozen=True)
class MonthWindow:
    year: int
    month: int

    @property
    def period(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    @property
    def first_day(self) -> date:
        return date(self.year, self.month, 1)

    @property
    def last_day(self) -> date:
        return date(self.year, self.month, calendar.monthrange(self.year, self.month)[1])

    def utc_bounds(self, tz: ZoneInfo = _UTC_ZONE) -> tuple[datetime, datetime]:
        start = local_to_utc(datetime.combine(self.first_day, datetime.min.time()), tz)
        end = local_to_utc(datetime.combine(self.last_day, datetime.min.time()).replace(hour=23, minute=59, second=59), tz)
        return start, end

    def statement_dates(self, tz: ZoneInfo = _UTC_ZONE) -> tuple[str, str]:
        """ISO instants the Statements page sends (`start ... .000Z`, `end ... .999Z`)."""
        start, end = self.utc_bounds(tz)
        return start.strftime("%Y-%m-%dT%H:%M:%S.000Z"), end.strftime("%Y-%m-%dT%H:%M:%S.999Z")

    def activity_dates(self, tz: ZoneInfo = _UTC_ZONE) -> tuple[str, str]:
        """Compact UTC stamps the Activity report page sends (`YYYYMMDDHHMMSS`)."""
        start, end = self.utc_bounds(tz)
        return start.strftime("%Y%m%d%H%M%S"), end.strftime("%Y%m%d%H%M%S")


def complete_months(start: date, end: date, today: date) -> list[MonthWindow]:
    """Calendar months touching `[start, end]` that have fully ended before `today`, oldest first."""
    out: list[MonthWindow] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        win = MonthWindow(y, m)
        if win.last_day < today:
            out.append(win)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


@dataclass(frozen=True)
class ReportWindow:
    """Whole calendar months `start`..`end` (inclusive) requested as one PayPal report."""

    start: MonthWindow
    end: MonthWindow

    @property
    def months(self) -> list[MonthWindow]:
        out: list[MonthWindow] = []
        y, m = self.start.year, self.start.month
        while (y, m) <= (self.end.year, self.end.month):
            out.append(MonthWindow(y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out

    @property
    def period(self) -> str:
        """`YYYY-MM` for one month, else `YYYY-MM-DD_to_YYYY-MM-DD`."""
        if self.start == self.end:
            return self.start.period
        return f"{self.first_day.isoformat()}_to_{self.last_day.isoformat()}"

    @property
    def first_day(self) -> date:
        return self.start.first_day

    @property
    def last_day(self) -> date:
        return self.end.last_day

    def statement_dates(self, tz: ZoneInfo = _UTC_ZONE) -> tuple[str, str]:
        return self.start.statement_dates(tz)[0], self.end.statement_dates(tz)[1]

    def activity_dates(self, tz: ZoneInfo = _UTC_ZONE) -> tuple[str, str]:
        return self.start.activity_dates(tz)[0], self.end.activity_dates(tz)[1]


def plan_windows(months: list[MonthWindow]) -> list[ReportWindow]:
    """Group `months` into reports: consecutive months of one calendar year share a report (PayPal
    makes a 12-month report as fast as a one-month one; activity reports span at most 12 months)."""
    out: list[ReportWindow] = []
    run: list[MonthWindow] = []
    for win in sorted(set(months), key=lambda w: (w.year, w.month)):
        if run and not (win.year == run[-1].year and win.month == run[-1].month + 1):
            out.append(ReportWindow(run[0], run[-1]))
            run = []
        run.append(win)
    if run:
        out.append(ReportWindow(run[0], run[-1]))
    return out


def _local_month_window(start_local: datetime, end_local: datetime) -> ReportWindow | None:
    """The whole-month window a report covers, or None if it does not span whole months."""
    if (start_local.day, start_local.hour, start_local.minute) != (1, 0, 0):
        return None
    last = calendar.monthrange(end_local.year, end_local.month)[1]
    if (end_local.day, end_local.hour, end_local.minute) != (last, 23, 59):
        return None
    if (end_local.year, end_local.month) < (start_local.year, start_local.month):
        return None
    return ReportWindow(MonthWindow(start_local.year, start_local.month), MonthWindow(end_local.year, end_local.month))


def _report_window(report: dict[str, Any], *, statement: bool, tz: ZoneInfo = _UTC_ZONE) -> ReportWindow | None:
    try:
        if statement:
            raw_start, raw_end = str(report.get("start")), str(report.get("end"))
            if not raw_start.endswith("Z") or not raw_end.endswith("Z"):
                return None
            start = utc_to_local(datetime.fromisoformat(raw_start), tz)
            end = utc_to_local(datetime.fromisoformat(raw_end), tz)
        else:
            start = datetime.strptime(str(report.get("start") or ""), "%Y-%m-%d %H:%M:%S")
            end = datetime.strptime(str(report.get("end") or ""), "%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError):
        return None
    return _local_month_window(start, end)


def _report_created_utc(report: dict[str, Any], *, tz: ZoneInfo = _UTC_ZONE) -> datetime | None:
    """When a statement row was requested (`createdOn`, account-local time like `Dec 10, 2026T1:19:35 AM`)."""
    raw = str(report.get("created") or "").strip()
    try:
        local = datetime.strptime(raw, "%b %d, %YT%I:%M:%S %p")
    except ValueError:
        return None
    return local_to_utc(local, tz)


_HELD_RANGE_RE = re.compile(r"^paypal--(statement|activity)_(\d{4}-\d{2}-\d{2})_to_(\d{4}-\d{2}-\d{2})\.(pdf|csv)$")


def held_range_months(keys: tuple[str, ...] | list[str], kind: str) -> dict[str, str]:
    """Months covered by multi-month files the library already holds: `{period: filename}`."""
    out: dict[str, str] = {}
    for key in keys:
        name = str(key).strip().rsplit("/", 1)[-1].lower()
        m = _HELD_RANGE_RE.fullmatch(name)
        if not m or m.group(1) != kind or m.group(4) != ("pdf" if kind == "statement" else "csv"):
            continue
        try:
            start, end = date.fromisoformat(m.group(2)), date.fromisoformat(m.group(3))
        except ValueError:
            continue
        win = _local_month_window(
            datetime.combine(start, datetime.min.time()),
            datetime.combine(end, datetime.min.time()).replace(hour=23, minute=59),
        )
        if win is None:
            continue
        for month in win.months:
            out.setdefault(month.period, name)
    return out


def _statement_matches(report: dict[str, Any], win: MonthWindow | ReportWindow, *, tz: ZoneInfo = _UTC_ZONE) -> bool:
    if str(report.get("format") or "").upper() != "PDF":
        return False
    start_iso, end_iso = win.statement_dates(tz)
    # History rounds the requested .999Z end down to .000Z. Require UTC and
    # the exact second, and exclude reports issued before the month closed.
    start, end = str(report.get("start")), str(report.get("end"))
    if start not in (start_iso, start_iso[:19] + "Z"):
        return False
    if end not in (end_iso, end_iso[:19] + ".000Z", end_iso[:19] + "Z"):
        return False
    created = _report_created_utc(report, tz=tz)
    return created is None or created > datetime.fromisoformat(end_iso)


def _activity_matches(report: dict[str, Any], win: MonthWindow | ReportWindow, *, tz: ZoneInfo = _UTC_ZONE) -> bool:
    del tz
    if str(report.get("format") or "").upper() != "CSV":
        return False
    return (
        str(report.get("start") or "") == f"{win.first_day.isoformat()} 00:00:00"
        and str(report.get("end") or "") == f"{win.last_day.isoformat()} 23:59:59"
    )


def _is_ready(report: dict[str, Any]) -> bool:
    return str(report.get("status") or "").strip().upper() == "AVAILABLE" and bool(_report_files(report))


def _report_files(report: dict[str, Any]) -> list[str]:
    files = report.get("files")
    if not isinstance(files, list):
        return []
    return [str(f) for f in files if _REPORT_FILE_RE.fullmatch(str(f))]


def _is_live(report: dict[str, Any], now: datetime | None, *, tz: ZoneInfo = _UTC_ZONE) -> bool:
    """Ready, or still generating and not a dead row (failed, or stuck long past any real report)."""
    if _is_ready(report):
        return True
    if str(report.get("status") or "").strip().upper() in ("FAILED", "ERROR", "EXPIRED"):
        return False
    created = _report_created_utc(report, tz=tz)
    return not (now is not None and created is not None and now - created > _STALE_PENDING)


def _pick_report(
    reports: list[dict[str, Any]],
    win: MonthWindow | ReportWindow,
    *,
    statement: bool,
    now: datetime | None = None,
    tz: ZoneInfo = _UTC_ZONE,
) -> dict[str, Any] | None:
    """Best existing report for `win`: a ready one first, else one still generating."""
    match = _statement_matches if statement else _activity_matches
    candidates = [r for r in reports if match(r, win, tz=tz) and _is_live(r, now, tz=tz)]
    ready = [r for r in candidates if _is_ready(r)]
    if ready:
        return ready[0]
    return candidates[0] if candidates else None


_REPORT_TYPES = {STATEMENT_ARTIFACT: ("statement", "pdf"), ACTIVITY_ARTIFACT: ("activity", "csv")}
_FRESH_FOLDER = "Cannot verify existing PayPal files. Keep the originals and use a fresh --output-dir."


def _unheld_months(
    stage: Stage, req: FetchRequest, art_id: str, months: list[MonthWindow],
) -> dict[str, MonthWindow]:
    kind, ext = _REPORT_TYPES[art_id]
    held_ranges = held_range_months(req.existing_keys, kind)
    held_named: set[str] = set()
    wanted = {}
    for win in months:
        if win.period in held_ranges:
            name = held_ranges[win.period]
            if name not in held_named:
                held_named.add(name)
                stage.skip(art_id, f"already_held:{name}", exhausted=True)
        elif not stage.skip_known_existing(art_id, format_artifact_filename("paypal", kind, win.period, ext)):
            wanted[win.period] = win
    return wanted


def _previous_reports(stage: Stage) -> dict[str, dict[str, Any]]:
    receipt = stage.root / "manifest.json"
    if receipt.is_symlink():
        raise PaypalApiError(_FRESH_FOLDER)
    if not receipt.exists():
        return {}
    if not receipt.is_file():
        raise PaypalApiError(_FRESH_FOLDER)
    try:
        _, payload = load_manifest(receipt)
    except (OSError, ValueError) as exc:
        raise PaypalApiError(_FRESH_FOLDER) from exc
    records: dict[str, dict[str, Any]] = {}
    if payload.get("provider") != "paypal":
        raise PaypalApiError(_FRESH_FOLDER)
    for entry in payload["artifacts"]:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or name in records:
            raise PaypalApiError(_FRESH_FOLDER)
        records[name] = entry
    return records


def _check_local_reports(
    stage: Stage, wanted: dict[str, dict[str, MonthWindow]], skip_existing: bool, tz_name: str,
) -> None:
    """Check the entire batch before registering files or creating reports.

    Only inspect filenames in the stage. Never follow a path from a receipt.
    A failed preflight must leave the previous manifest and all files intact.
    """
    records = _previous_reports(stage) if skip_existing else {}
    candidates: list[tuple[str, ReportWindow, str, str]] = []
    for art_id, months in wanted.items():
        kind, ext = _REPORT_TYPES[art_id]
        prefix = f"paypal--{kind}_"
        for path in stage.root.glob(f"{prefix}*.{ext}"):
            period = path.stem[len(prefix):]
            if period in months:
                win = ReportWindow(months[period], months[period])
            else:
                match = _HELD_RANGE_RE.fullmatch(path.name)
                if not match:
                    continue
                first, last = months.get(match[2][:7]), months.get(match[3][:7])
                if not first or not last or first.first_day >= last.first_day:
                    continue
                win = ReportWindow(first, last)
                if win.period != period or not all(m.period in months for m in win.months):
                    continue
            name = format_artifact_filename("paypal", kind, win.period, ext)
            entry = records.get(name, {})
            meta = entry.get("meta")
            validator = validate_pdf if art_id == STATEMENT_ARTIFACT else validate_csv
            if (
                path.name != name or path.is_symlink() or not path.is_file()
                or entry.get("provider") != "paypal" or entry.get("path") != name
                or entry.get("artifact_id") != art_id or entry.get("kind") != kind
                or entry.get("period") != period or entry.get("valid") is not True
                or not isinstance(meta, dict) or meta.get("timezone") != tz_name
                or entry.get("sha256") != sha256_file(path) or not validator(path).valid
            ):
                raise PaypalApiError(_FRESH_FOLDER)
            candidates.append((art_id, win, name, entry["sha256"]))

    # History can split a year around existing monthly reports. Prefer the
    # longest complete ranges, and only request the remaining gaps.
    candidates.sort(key=lambda item: (-len(item[1].months), -item[1].first_day.toordinal()))
    for art_id, win, name, digest in candidates:
        if not all(m.period in wanted[art_id] for m in win.months):
            continue
        if stage.reuse_existing(
            name, artifact_id=art_id, kind=_REPORT_TYPES[art_id][0], period=win.period,
            scope="account", meta={"timezone": tz_name}, expected_sha256=digest,
        ) is None:
            raise PaypalApiError(_FRESH_FOLDER)
        for month in win.months:
            del wanted[art_id][month.period]


class PaypalProvider:
    """Async `Provider` for PayPal personal account statements and activity exports."""

    spec = ProviderSpec(
        id="paypal",
        display_name="PayPal",
        target=WebTarget(login_url=PAYPAL_LOGIN_URL, allowed_hosts=PAYPAL_HOSTS),
        artifacts=(
            ArtifactSpec(
                id=STATEMENT_ARTIFACT,
                default=True,
                description="Monthly account statement PDF (Statements - monthly and custom)",
                validator=validate_pdf,
                aliases=("statement", "statements", "pdf"),
                period_mode="range",
                cadence="monthly",
                max_lookback_days=_STATEMENT_LOOKBACK_DAYS,
                category="statement",
                format="pdf",
                content_addressed=True,
                title="Monthly statement",
            ),
            ArtifactSpec(
                id=ACTIVITY_ARTIFACT,
                default=True,
                description="Monthly activity report CSV (balance-affecting transactions)",
                validator=validate_csv,
                aliases=("activity", "csv", "transactions"),
                period_mode="range",
                cadence="monthly",
                max_lookback_days=_LOOKBACK_DAYS,
                category="data_export",
                format="csv",
                content_addressed=True,
                title="Activity report",
            ),
        ),
        options=(
            OptionSpec(
                name="report_wait_s",
                type="str",
                default=str(int(DEFAULT_REPORT_WAIT_S)),
                help="Seconds (all artifacts together) to wait for PayPal to generate requested reports before leaving them for the next run; capped by the runner's time budget.",
            ),
            OptionSpec(
                name="timezone",
                type="str",
                default=DEFAULT_TIMEZONE,
                help="IANA time zone of the PayPal account (e.g. UTC, Europe/Berlin, America/New_York); must match the account's reporting time zone.",
            ),
        ),
        supports_accounts=False,
    )

    def __init__(
        self,
        *,
        today_fn: Any = None,
        clock: Any = None,
        poll_interval_s: float = _POLL_INTERVAL_S,
        now_fn: Any = None,
    ) -> None:
        self._today_fn = today_fn
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._clock = clock or time.monotonic
        self._poll_interval_s = max(0.0, float(poll_interval_s))

    def _today(self, tz: ZoneInfo = _UTC_ZONE) -> date:
        if self._today_fn is not None:
            return self._today_fn()
        return today_in_tz(tz, self._now_fn())

    def is_post_login_url(self, url: str) -> bool:
        if not is_allowed_post_login_url(
            url,
            allowed_hosts=PAYPAL_HOSTS,
            exclude_substrings=("/signin", "/authflow", "/signout", "/agreements/"),
        ):
            return False
        path = url.split("www.paypal.com", 1)[-1]
        return path.startswith(("/myaccount", "/reports", "/mep/", "/businesswallet"))

    async def is_logged_in(self, page: Page) -> bool:
        return self.is_post_login_url(await page.url())

    async def _api(self, page: Page, path: str, body: dict[str, Any], *, pick: str) -> dict[str, Any]:
        if path not in _ALLOWED_API_PATHS:
            raise PaypalApiError(f"refusing PayPal endpoint {path!r}")
        res = await page.evaluate(_API_EXPR, {"path": path, "body": body, "pick": pick}, timeout_s=60.0)
        if not isinstance(res, dict) or not res.get("ok"):
            if isinstance(res, dict):
                detail = res.get("error") or res.get("status")
                if res.get("shape"):
                    detail = f"{detail}: {str(res['shape'])[:400]}"
            else:
                detail = res
            raise PaypalApiError(f"{path} failed ({detail})")
        return res

    async def _goto(self, page: Page, url: str) -> None:
        await page.goto(url, wait_until="domcontentloaded", timeout_ms=30_000)
        if not self.is_post_login_url(await page.url()):
            raise SessionClosedError(f"PayPal left the signed-in Reports pages ({await page.url()})")

    async def _list_statements(self, page: Page) -> list[dict[str, Any]]:
        reports: list[dict[str, Any]] = []
        for page_no in range(_STATEMENT_LIST_MAX_PAGES):
            res = await self._api(
                page,
                _API_LIST_STATEMENTS,
                {"page": page_no, "reportType": "MSRCSR", "filters": [{"csmView": None}], "sortBy": None},
                pick="statements",
            )
            batch = [r for r in res.get("reports") or [] if isinstance(r, dict)]
            reports.extend(batch)
            if not res.get("hasMore") or not batch:
                break
        return reports

    async def _list_activity(self, page: Page, *, expected_tz: str) -> list[dict[str, Any]]:
        res = await self._api(page, _API_DLOG, {"apiType": "activityDownload", "isAdmin": False}, pick="activity")
        tz = str(res.get("tz") or "")
        if not re.fullmatch(r"[A-Za-z0-9_+./-]{1,128}", tz):
            raise PaypalApiError("PayPal did not return a usable reporting time zone. Try again later.")
        if tz != expected_tz:
            try:
                resolve_timezone(tz)
            except (ValueError, OSError) as exc:
                raise PaypalApiError("PayPal returned an unknown reporting time zone. Try again later.") from exc
            raise PaypalApiError(
                f"account time zone {tz!r} does not match configured timezone {expected_tz!r} "
                f"(pass --opt timezone={tz})"
            )
        return [r for r in res.get("reports") or [] if isinstance(r, dict)]

    async def _create_statement(self, page: Page, win: ReportWindow, *, tz: ZoneInfo) -> None:
        start_iso, end_iso = win.statement_dates(tz)
        await self._api(
            page,
            _API_CREATE_STATEMENT,
            {
                "apiType": "createReport",
                "reportType": "MSRCSR",
                "formdata": {
                    "fileFormat": "PDF",
                    "startDate": start_iso,
                    "endDate": end_iso,
                    "name": "MSRCSR",
                    "type": "REQUEST",
                    "file_format": "PDF",
                    "delivery_channel": "WEB",
                    "csmView": None,
                },
            },
            pick="created",
        )

    async def _create_activity(self, page: Page, win: ReportWindow, *, tz: ZoneInfo) -> None:
        start, end = win.activity_dates(tz)
        await self._api(
            page,
            _API_COMMON,
            {
                "apiType": "reportCreate",
                "formdata": {
                    "start_date": start,
                    "end_date": end,
                    "name": "DLOGTEMPLATE",
                    "file_format": "CSV",
                    "delivery_channel": "WEB",
                    "filters": "BALANCE_IMPACTING",
                },
                "isAdmin": None,
                "reportType": "DLOG",
            },
            pick="created",
        )

    async def _download(self, page: Page, *, statement: bool, files: list[str]) -> bytes:
        if statement:
            body: dict[str, Any] = {
                "apiType": "download",
                "files": files,
                "reportType": "MSRCSR",
                "additionalData": {},
                "multiFileNames": files,
            }
            path = _API_DOWNLOAD_STATEMENT
        else:
            body = {"apiType": "download", "reportNames": files, "reportType": "DLOG"}
            path = _API_COMMON
        res = await page.evaluate(
            _FETCH_FILE_EXPR, {"path": path, "body": body, "maxBytes": _MAX_FILE_BYTES}, timeout_s=90.0
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise PaypalApiError(f"download failed ({res.get('status') if isinstance(res, dict) else res})")
        key, total = str(res.get("key") or ""), int(res.get("totalLen") or 0)
        parts: list[str] = []
        for start in range(0, total, _CHUNK_CHARS):
            part = await page.evaluate(_READ_CHUNK_EXPR, {"key": key, "start": start, "len": _CHUNK_CHARS})
            if not isinstance(part, str):
                raise PaypalApiError("download buffer vanished from the page")
            parts.append(part)
        data = base64.b64decode("".join(parts))
        if statement and not data.startswith(b"%PDF-"):
            raise PaypalApiError("statement download is not a PDF")
        if not statement and b"Transaction ID" not in data[:4096]:
            raise PaypalApiError("activity download is not a PayPal activity CSV")
        return data

    def _wait_budget(self, req: FetchRequest) -> float:
        raw = req.options.get("report_wait_s")
        try:
            budget = max(0.0, float(raw)) if raw is not None and raw != "" else DEFAULT_REPORT_WAIT_S
        except (TypeError, ValueError):
            budget = DEFAULT_REPORT_WAIT_S
        if req.time_budget_s is not None:
            # The runner stops the run soon after its budget; stop waiting first to download what is ready.
            budget = min(budget, max(0.0, float(req.time_budget_s)))
        return budget

    async def _collect(
        self,
        page: Page,
        stage: Stage,
        *,
        art_id: str,
        wanted: dict[str, MonthWindow],
        deadline: float,
        tz_name: str,
        tz: ZoneInfo,
        activity: list[dict[str, Any]] | None,
    ) -> None:
        statement = art_id == STATEMENT_ARTIFACT
        kind, ext = _REPORT_TYPES[art_id]

        async def _list_reports() -> list[dict[str, Any]]:
            if statement:
                return await self._list_statements(page)
            return await self._list_activity(page, expected_tz=tz_name)

        if not statement and activity is not None:
            reports = activity
        else:
            await self._goto(page, PAYPAL_STATEMENTS_URL if statement else PAYPAL_ACTIVITY_URL)
            reports = await _list_reports()
        now = self._now_fn()
        # Reuse reports PayPal already has for whole months we still need (ready ones and longer
        # ranges first), then cover the remaining gaps with one report per calendar year.
        reusable: list[tuple[ReportWindow, dict[str, Any]]] = []
        for row in reports:
            rwin = _report_window(row, statement=statement, tz=tz)
            if (
                rwin is not None
                and (_statement_matches if statement else _activity_matches)(row, rwin, tz=tz)  # format, exact bounds
                and _is_live(row, now, tz=tz)
                and all(m.period in wanted for m in rwin.months)
            ):
                reusable.append((rwin, row))
        reusable.sort(key=lambda c: (not _is_ready(c[1]), -len(c[0].months), -c[0].first_day.toordinal()))
        taken: set[str] = set()
        pending: dict[str, ReportWindow] = {}
        for rwin, _rep in reusable:
            periods = [m.period for m in rwin.months]
            if any(p in taken for p in periods):
                continue
            taken.update(periods)
            pending[rwin.period] = rwin
        # Newest first, so the most recent months are requested before older ones.
        queue = sorted(
            plan_windows([w for p, w in wanted.items() if p not in taken]),
            key=lambda w: w.first_day,
            reverse=True,
        )
        create = self._create_statement if statement else self._create_activity
        created = 0
        refusals = 0
        may_create = True  # PayPal accepts only a couple of requests at a time (it answers the
        # next one with an internal error), so after a refusal it waits for a report to finish.
        downloaded = 0
        failed: set[str] = set()
        while True:
            if may_create:
                may_create = False
                while queue and self._clock() < deadline:
                    job = queue[0]
                    try:
                        await create(page, job, tz=tz)
                    except PaypalApiError as exc:
                        if refusals == 0:
                            stage.note(f"paypal.{kind}.create_refused", f"{job.period}: {exc}")
                        refusals += 1
                        break
                    queue.pop(0)
                    pending[job.period] = job
                    created += 1
            if pending:
                reports = await _list_reports()
                now = self._now_fn()
            for period, job in list(pending.items()):
                found = _pick_report(reports, job, statement=statement, now=now, tz=tz)
                if found is None or not _is_ready(found):
                    continue
                row = found
                name = format_artifact_filename("paypal", kind, period, ext)
                del pending[period]
                may_create = True  # a finished report frees a slot
                try:
                    data = await self._download(page, statement=statement, files=_report_files(row))
                except SessionClosedError:
                    raise
                except Exception as exc:
                    stage.error(f"{name}: download failed ({exc})", artifact_id=art_id)
                    failed.add(period)
                    continue
                stage.add_bytes(
                    data, artifact_id=art_id, kind=kind, period=period, filename=name, scope="account",
                    meta={"timezone": tz_name}, reuse_on_collision=False,
                )
                downloaded += 1
            if not pending and not (queue and may_create):
                break  # done, or PayPal refuses with nothing of ours in progress
            if self._clock() >= deadline:
                break
            if not (queue and may_create):
                await page.sleep(self._poll_interval_s)

        for period in sorted(pending):
            stage.skip(art_id, f"pending:{period}", exhausted=False)
        for job in queue:
            stage.skip(art_id, f"{'create_refused' if refusals else 'not_requested'}:{job.period}", exhausted=False)
        stage.note(
            f"paypal.{kind}",
            f"months={len(wanted)} created={created} refusals={refusals} downloaded={downloaded} "
            f"pending={len(pending)} unrequested={len(queue)} failed={len(failed)}",
        )

    async def fetch(self, page: Page, req: FetchRequest, stage: Stage) -> None:
        artifacts = self.spec.resolve_artifacts(req.artifacts)
        tz_name, tz = resolve_timezone(str(req.options.get("timezone") or ""))
        end = self._clock() + self._wait_budget(req)
        # The account calendar also determines whether the last month has ended.
        await self._goto(page, PAYPAL_ACTIVITY_URL)
        activity: list[dict[str, Any]] | None = await self._list_activity(page, expected_tz=tz_name)
        months = complete_months(req.period_start, req.period_end, self._today(tz))
        if not months:
            for art_id in artifacts:
                stage.skip(art_id, "not-issued:current-month", exhausted=False)
                stage.record_coverage(art_id, exhausted=False, truncated_reason="not_issued")
            return

        stage.add_existing_keys(req.existing_keys)
        wanted = {art_id: _unheld_months(stage, req, art_id, months) for art_id in artifacts}
        _check_local_reports(stage, wanted, req.skip_existing, tz_name)
        remaining = [art_id for art_id in artifacts if wanted[art_id]]
        for idx, art_id in enumerate(remaining):
            now = self._clock()
            deadline = now + max(0.0, end - now) / (len(remaining) - idx)
            await self._collect(
                page, stage, art_id=art_id, wanted=wanted[art_id], deadline=deadline,
                tz_name=tz_name, tz=tz, activity=activity,
            )
            activity = None  # refresh history after a potentially long statement run
        for art_id in artifacts:
            stage.record_coverage(
                art_id, covered_from=months[0].first_day.isoformat(), covered_to=months[-1].last_day.isoformat(),
            )

    async def logoff(self, page: Page) -> None:
        try:
            await page.goto(PAYPAL_LOGOUT_URL, wait_until="domcontentloaded", timeout_ms=15_000)
        except Exception:
            pass
