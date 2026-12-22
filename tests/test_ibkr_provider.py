from __future__ import annotations

import asyncio
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from statement_fetch import api
from statement_fetch.providers.ibkr import (
    DEFAULT_IBKR_ARTIFACTS,
    IBKR_ARTIFACTS,
    IBKR_LOGIN_URL,
    IbkrProvider,
    _extract_rel_from_text,
    _iter_completed_months,
    _reports_url_for_origin,
    _tax_years_for_window,
    resolve_ibkr_artifacts,
)

_MINIMAL_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"


def _write_sample_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("U0000001.2025.f1042S.pdf", _MINIMAL_PDF)
        zf.writestr("U0000001.2025.dividends.html", "<html><body>Dividends</body></html>")
    return path


class _FakeIbkrPage:
    def __init__(self, dl_dir: Path, *, origin: str = "https://www.interactivebrokers.com") -> None:
        self._dl_dir = dl_dir
        self._url = f"{origin}/portal/?loginType=1#/dashboard"
        self.active_tab = "Tax Documents"
        self.selected_tax_year = "2025"
        self.available_tax_years = ["2025", "2024", "2023"]
        self.modal_period = "string:DAILY"
        self.modal_report_date = ""
        self.monthly_opts = ["string:202611", "string:202610", "string:202609"]
        self.yearly_opts = ["string:2025", "string:2024"]
        self.logged_out = False
        self.modal_open = False
        self.modal_opens = 0
        self._counter = 0
        self.session_valid = True

    async def url(self) -> str:
        return self._url

    async def goto(self, url: str, *, timeout_ms: int = 30_000) -> None:
        self._url = url

    async def sleep(self, seconds: float) -> None:
        return None

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        if "sso/validate" in expression:
            return self.session_valid
        if "hasLoginForm" in expression:
            return "/sso/login" not in self._url.lower()
        if "#page-head" in expression and '[role="tab"]' in expression:
            return "action=taxreports" in self._url.lower()
        if "#page-head" in expression and "innerText" in expression:
            return "Tax Documents U0000001"
        if "const want = String(label" in expression:
            self.active_tab = str(arg)
            return True
        if 'select[aria-label="Select a Tax Year"]' in expression and "Array.from(sel.options)" in expression and "filter" in expression:
            return list(self.available_tax_years)
        if 'select[aria-label="Select a Tax Year"]' in expression and "sel.value = opt.value" in expression:
            if str(arg) in self.available_tax_years:
                self.selected_tax_year = str(arg)
                return True
            return False
        if "getTaxFormOrReport('zip'" in expression:
            return self.selected_tax_year in self.available_tax_years
        if "openOptionsModal" in expression:
            self.modal_open = True
            self.modal_opens += 1
            return True
        if 'select[ng-model="ctrl.period"]' in expression and "Boolean(" in expression:
            return self.modal_open
        if 'select[ng-model="ctrl.period"]' in expression and "sel.value = val" in expression:
            self.modal_period = str(arg)
            return True
        if 'select[ng-model="ctrl.reportDate"]' in expression and "new RegExp(pat)" in expression:
            if self.modal_period == "string:MONTHLY":
                return list(self.monthly_opts)
            if self.modal_period == "string:YEARLY":
                return list(self.yearly_opts)
            return []
        if 'select[ng-model="ctrl.reportDate"]' in expression and "sel.value = val" in expression:
            self.modal_report_date = str(arg)
            return True
        if "Log Out" in expression:
            self.logged_out = True
            return True
        return True

    async def download(self, action: Any, *, suffixes: tuple[str, ...] = (), timeout_s: float = 45.0) -> Path:
        self._counter += 1
        if ".zip" in suffixes:
            p = self._dl_dir / f"U0000001_{self.selected_tax_year}_tax_{self._counter}.zip"
            return _write_sample_zip(p)
        # Live portal: clicking "Download PDF" hides the Run modal (it stays in the DOM, display:none,
        # keeping its selections); clicking the hidden link again fails like the browse relay does.
        if not self.modal_open:
            raise TimeoutError('button "Download PDF" is not visible; waited 15000 ms')
        self.modal_open = False
        p = self._dl_dir / f"U0000001_{self.modal_report_date}_{self._counter}.pdf"
        p.write_bytes(_MINIMAL_PDF)
        return p


class _FakeHost:
    name = "fake"
    target_kind = "web"

    def __init__(self, page: _FakeIbkrPage) -> None:
        self._page = page

    async def open(self, target: Any, *, timeout_s: float = 60.0) -> _FakeIbkrPage:
        return self._page

    async def close(self) -> None:
        return None


def test_ibkr_spec_and_helpers() -> None:
    prov = IbkrProvider()
    assert prov.spec.id == "ibkr"
    assert IBKR_ARTIFACTS == ("tax-forms", "activity-statement-pdf", "activity-statement-annual-pdf")
    assert prov.spec.default_artifact_ids() == DEFAULT_IBKR_ARTIFACTS
    assert resolve_ibkr_artifacts("") == DEFAULT_IBKR_ARTIFACTS
    assert resolve_ibkr_artifacts("tax,annual") == ("tax-forms", "activity-statement-annual-pdf")
    assert _extract_rel_from_text("Tax Documents U0000001") == "U0000001"
    assert _reports_url_for_origin("https://www.interactivebrokers.ie/portal/#/dashboard") == (
        "https://www.interactivebrokers.ie/AccountManagement/AmAuthentication?action=TaxReports"
    )
    assert _tax_years_for_window(date(2026, 2, 1), date(2026, 3, 8)) == [2025, 2026]
    assert _tax_years_for_window(date(2024, 1, 1), date(2025, 12, 31)) == [2024, 2025]
    assert _iter_completed_months(date(2026, 10, 1), date(2026, 12, 8), today=date(2026, 12, 8)) == [
        (2026, 10),
        (2026, 11),
    ]
    assert prov.is_post_login_url("https://www.interactivebrokers.ie/portal/?loginType=1#/dashboard") is True
    assert prov.is_post_login_url("https://portal.interactivebrokers.com/sso/Login") is False


def test_ibkr_fetch_tax_forms_and_activity_pdfs(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    out_dir = tmp_path / "out"
    dl_dir.mkdir()
    prov = IbkrProvider()
    fake_page = _FakeIbkrPage(dl_dir)

    res = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(fake_page),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("tax-forms", "activity-statement-pdf", "activity-statement-annual-pdf"),
            ),
            stage_dir=out_dir,
        )
    )
    assert res.status == "ok"
    names = sorted(a.name for a in res.artifacts)
    assert names == [
        "ibkr--rel-u0000001--activity-statement-annual_2025.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-11.pdf",
        "ibkr--rel-u0000001--tax-forms_2025.zip",
    ]
    assert {"artifact": "tax-forms", "reason": "year-unavailable:2026"} in res.skipped
    assert {"artifact": "activity-statement-annual-pdf", "reason": "period-unavailable:2026"} in res.skipped
    assert fake_page.logged_out is True
    for art in res.artifacts:
        assert art.provider == "ibkr"
        assert art.meta.get("rel") == "U0000001"


class _RedirectingIbkrPage(_FakeIbkrPage):
    """Live race: login is detected on the bare portal host while IBKR is still moving the session to the
    regional host, so the first jump to Reports is aborted by IBKR's own navigation."""

    def __init__(self, dl_dir: Path, *, aborts: int) -> None:
        super().__init__(dl_dir, origin="https://portal.interactivebrokers.com")
        self._url = "https://portal.interactivebrokers.com/portal/"
        self._aborts = aborts
        self.gotos: list[str] = []
        self.loading_polls = 0

    async def goto(self, url: str, *, timeout_ms: int = 30_000) -> None:
        self.gotos.append(url)
        if self._aborts > 0:
            self._aborts -= 1
            self._url = "https://www.interactivebrokers.ie/portal/?loginType=1#/dashboard"
            self.loading_polls = 2
            raise RuntimeError(f"Page.goto: net::ERR_ABORTED at {url}")
        self._url = url

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        if "document.readyState" in expression and self.loading_polls > 0:
            self.loading_polls -= 1
            return False
        return await super().evaluate(expression, arg, timeout_s=timeout_s)


def _fetch_tax_forms(prov: IbkrProvider, page: _FakeIbkrPage, out_dir: Path) -> api.FetchResult:
    return asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page),
            api.FetchRequest(
                period_start=date(2025, 1, 1),
                period_end=date(2025, 12, 31),
                explicit_range=True,
                artifacts=("tax-forms",),
            ),
            stage_dir=out_dir,
        )
    )


def test_ibkr_reports_navigation_survives_post_login_redirect(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    page = _RedirectingIbkrPage(dl_dir, aborts=1)

    res = _fetch_tax_forms(IbkrProvider(), page, tmp_path / "out")

    assert res.status == "ok"
    assert "ibkr--rel-u0000001--tax-forms_2025.zip" in {a.name for a in res.artifacts}
    assert page.gotos == [
        "https://portal.interactivebrokers.com/AccountManagement/AmAuthentication?action=TaxReports",
        "https://www.interactivebrokers.ie/AccountManagement/AmAuthentication?action=TaxReports",
    ]


def test_ibkr_reports_navigation_gives_up_after_repeated_aborts(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    page = _RedirectingIbkrPage(dl_dir, aborts=10)

    res = _fetch_tax_forms(IbkrProvider(), page, tmp_path / "out")

    assert res.status != "ok"
    assert len(page.gotos) == 3


def test_ibkr_login_defaults_to_global_and_supports_regional_entities() -> None:
    prov = IbkrProvider()
    assert IBKR_LOGIN_URL == "https://www.interactivebrokers.com/sso/Login?deepLinkTo=/"
    assert prov.spec.login_url == IBKR_LOGIN_URL

    default_target = prov.resolve_target(
        api.FetchRequest(period_start=date(2026, 1, 1), period_end=date(2026, 1, 31))
    )
    assert default_target.login_url == "https://www.interactivebrokers.com/sso/Login?deepLinkTo=/"

    uk_target = prov.resolve_target(
        api.FetchRequest(period_start=date(2026, 1, 1), period_end=date(2026, 1, 31), options={"region": "uk"})
    )
    assert uk_target.login_url == "https://www.interactivebrokers.co.uk/sso/Login?deepLinkTo=/"

    ie_target = prov.resolve_target(
        api.FetchRequest(period_start=date(2026, 1, 1), period_end=date(2026, 1, 31), options={"region": "ie"})
    )
    assert ie_target.login_url == "https://www.interactivebrokers.ie/sso/Login?deepLinkTo=/"

    with pytest.raises(ValueError, match="Unknown IBKR region"):
        prov.resolve_target(
            api.FetchRequest(period_start=date(2026, 1, 1), period_end=date(2026, 1, 31), options={"region": "zz"})
        )


def test_ibkr_portal_shell_without_a_valid_session_is_not_logged_in(tmp_path: Path) -> None:
    page = _FakeIbkrPage(tmp_path, origin="https://portal.interactivebrokers.com")
    prov = IbkrProvider()
    page.session_valid = False
    assert asyncio.run(prov.is_logged_in(page)) is False
    page.session_valid = True
    assert asyncio.run(prov.is_logged_in(page)) is True


@pytest.mark.parametrize("stated,status", [(True, "empty"), (False, "partial")])
def test_ibkr_missing_tax_year_list_needs_a_stated_reason(tmp_path: Path, monkeypatch, stated: bool, status: str) -> None:
    from types import SimpleNamespace

    from statement_fetch._helpers import _VISIBLE_TEXTS_JS
    from statement_fetch.providers import ibkr

    class _NoYears(_FakeIbkrPage):
        async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
            if expression == _VISIBLE_TEXTS_JS:
                return ["No tax forms are available"] if stated else ["Tax forms"]
            return await super().evaluate(expression, arg, timeout_s=timeout_s)

    ticks = iter(range(0, 100_000, 5))
    monkeypatch.setattr(ibkr, "time", SimpleNamespace(monotonic=lambda: float(next(ticks))))
    page = _NoYears(tmp_path)
    page.available_tax_years = []
    stage = api.Stage("ibkr", tmp_path / "stage", spec=IbkrProvider.spec)
    req = api.FetchRequest(date(2025, 1, 1), date(2025, 12, 31), True, ("tax-forms",))
    asyncio.run(IbkrProvider().fetch(page, req, stage))
    assert stage.finalize(req.artifacts, req.period_start, req.period_end) == status
