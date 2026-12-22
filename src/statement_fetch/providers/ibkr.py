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
from datetime import date
from pathlib import Path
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
_ACCOUNT_ID_RE = re.compile(r"\b([UDFA]\d{6,10})\b")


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
            if stage.skip_known_existing("tax-forms", dest_name):
                continue
            meta = {"rel": rel} if rel else {}
            if req.skip_existing and stage.reuse_existing(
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
            if not available_years and not none_stated:
                stage.skip("tax-forms", f"year-list-not-loaded:{yr_str}", exhausted=False)
                had_error = True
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
                        return true;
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

            stage.add(
                dl,
                artifact_id="tax-forms",
                kind="tax-forms",
                period=yr_str,
                filename=dest_name,
                scope="account",
                meta=meta,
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
            await page.evaluate(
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
        await self._switch_tab(page, "Statements")
        await self._open_activity_modal(page)
        had_error = False
        try:
            available_opts = set(await self._select_modal_period(page, period_value, option_pattern))
            meta = {"rel": rel} if rel else {}
            for opt_val, period_tag in targets:
                dest_name = _ibkr_filename(kind, period_tag, ".pdf", rel=rel)
                if stage.skip_known_existing(artifact_id, dest_name):
                    continue
                if req.skip_existing and stage.reuse_existing(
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
                if not available_opts:
                    stage.skip(artifact_id, f"period-list-not-loaded:{period_tag}", exhausted=False)
                    had_error = True
                    continue
                if opt_val not in available_opts:
                    stage.skip(artifact_id, f"period-unavailable:{period_tag}", exhausted=True)
                    continue
                # "Download PDF" hides the Run modal (display:none, selections kept), so every
                # back-to-back statement after the first must reopen it.
                if not await self._activity_modal_visible(page):
                    await self._open_activity_modal(page)
                    await self._select_modal_period(page, period_value, option_pattern)

                selected = bool(
                    await page.evaluate(
                        """(val) => {
                            const sel = document.querySelector('.modal select[ng-model="ctrl.reportDate"], .modal select[name="reportDate"]');
                            if (!sel) return false;
                            sel.value = val;
                            sel.dispatchEvent(new Event('input', { bubbles: true }));
                            sel.dispatchEvent(new Event('change', { bubbles: true }));
                            return true;
                        }""",
                        opt_val,
                    )
                )
                if not selected:
                    stage.skip(artifact_id, f"period-select-failed:{period_tag}", exhausted=False)
                    had_error = True
                    continue
                await page.sleep(0.5)

                dl: Path | None = None
                for _attempt in range(2):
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
                        await page.sleep(1.5)
                        if not await self._activity_modal_visible(page):
                            await self._open_activity_modal(page)
                if dl is None:
                    stage.skip(artifact_id, f"download_timeout:{period_tag}", exhausted=False)
                    stage.error(f"{artifact_id} {period_tag}: download_timeout", artifact_id=artifact_id)
                    had_error = True
                    continue

                stage.add(
                    dl,
                    artifact_id=artifact_id,
                    kind=kind,
                    period=period_tag,
                    filename=dest_name,
                    scope="account",
                    meta=meta,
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
