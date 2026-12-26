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


def _write_sample_zip(path: Path, *, year: str = "2025") -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"U0000001.{year}.f1042S.pdf", _MINIMAL_PDF)
        zf.writestr(f"U0000001.{year}.dividends.html", "<html><body>Dividends</body></html>")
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
            return _write_sample_zip(p, year=self.selected_tax_year)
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


def _make_text_pdf(pages_text: list[str]) -> bytes:
    """Build a minimal valid PDF with real pypdf-extractable text (multi-line supported)."""
    objs: list[bytes] = []
    page_ids: list[int] = []
    next_id = 4
    page_objs: list[tuple[int, int, bytes]] = []
    for txt in pages_text:
        p_id = next_id
        c_id = next_id + 1
        next_id += 2
        page_ids.append(p_id)
        lines = txt.splitlines() or [""]
        commands = ["BT", "/F1 12 Tf", "72 720 Td", "14 TL"]
        for idx, line in enumerate(lines):
            safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            commands.append(f"({safe}) Tj" if idx == 0 else f"T* ({safe}) Tj")
        commands.append("ET")
        stream = "\n".join(commands).encode("latin-1")
        page_objs.append((p_id, c_id, stream))
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs.append(b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n")
    objs.append(f"2 0 obj << /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >> endobj\n".encode("ascii"))
    objs.append(b"3 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n")
    for p_id, c_id, stream in page_objs:
        objs.append(
            f"{p_id} 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {c_id} 0 R >> endobj\n".encode("ascii")
        )
        objs.append(
            f"{c_id} 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def _write_custom_zip(path: Path, members: dict[str, bytes | str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return path


class _ConfigurableIbkrPage(_FakeIbkrPage):
    def __init__(self, dl_dir: Path, *, account_id: str = "U0000001") -> None:
        super().__init__(dl_dir)
        self.account_id = account_id
        self.pdf_downloads: dict[str, tuple[str, bytes]] = {}
        self.zip_downloads: dict[str, tuple[str, dict[str, bytes | str]]] = {}

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        if "#page-head" in expression and "innerText" in expression:
            return f"Tax Documents {self.account_id}"
        return await super().evaluate(expression, arg, timeout_s=timeout_s)

    async def download(self, action: Any, *, suffixes: tuple[str, ...] = (), timeout_s: float = 45.0) -> Path:
        self._counter += 1
        if ".zip" in suffixes and self.selected_tax_year in self.zip_downloads:
            fname, members = self.zip_downloads[self.selected_tax_year]
            return _write_custom_zip(self._dl_dir / fname, members)
        if ".pdf" in suffixes and self.modal_report_date in self.pdf_downloads:
            if not self.modal_open:
                raise TimeoutError('button "Download PDF" is not visible; waited 15000 ms')
            self.modal_open = False
            fname, payload = self.pdf_downloads[self.modal_report_date]
            p = self._dl_dir / fname
            p.write_bytes(payload)
            return p
        return await super().download(action, suffixes=suffixes, timeout_s=timeout_s)


def _assert_no_raw_identifiers(stage: api.Stage, forbidden: tuple[str, ...]) -> None:
    diagnostics = [*stage.errors, *(s["reason"] for s in stage.skipped)]
    for text in diagnostics:
        for token in forbidden:
            assert token.lower() not in text.lower(), f"Leaked raw identifier {token!r} in {text!r}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Tax Documents U0000001", "U0000001"),
        ("Tax Documents F0000002", "F0000002"),
        ("Tax Documents I0000003", "I0000003"),
        ("Tax Documents D0000004", "D0000004"),
        ("Tax Documents A0000005", "A0000005"),
        ("Tax Documents DU0000006", "DU0000006"),
        ("Tax Documents DF0000007", "DF0000007"),
        ("Tax Documents DI0000008", "DI0000008"),
        ("Account USD1234567", ""),
    ],
)
def test_ibkr_extract_rel_supports_all_account_prefixes(text: str, expected: str) -> None:
    assert _extract_rel_from_text(text) == expected


@pytest.mark.parametrize(
    ("dl_name", "forbidden"),
    [
        ("001-U0000002_202610_202610 (1).pdf", ("U0000001", "U0000002", "001-U0000002_202610_202610")),
        ("002-U0000001_202609_202609 (2).pdf", ("U0000001", "002-U0000001_202609_202609")),
    ],
)
def test_ibkr_rejects_wrong_account_and_wrong_month_monthly_pdf(
    tmp_path: Path, dl_name: str, forbidden: tuple[str, ...]
) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "stage"
    page = _ConfigurableIbkrPage(dl_dir, account_id="U0000001")
    page.pdf_downloads["string:202610"] = (dl_name, _MINIMAL_PDF)

    stage = api.Stage("ibkr", stage_dir, spec=IbkrProvider.spec)
    req = api.FetchRequest(date(2026, 10, 1), date(2026, 10, 31), True, ("activity-statement-pdf",))
    asyncio.run(IbkrProvider().fetch(page, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "error"
    assert stage.artifacts == ()
    assert list(stage_dir.glob("*.pdf")) == []
    assert stage.errors
    assert any(s["artifact"] == "activity-statement-pdf" for s in stage.skipped)
    assert stage.coverage["activity-statement-pdf"]["exhausted"] is False
    assert stage.coverage["activity-statement-pdf"]["covered_from"] == ""
    _assert_no_raw_identifiers(stage, forbidden)


@pytest.mark.parametrize(
    ("header_text", "forbidden"),
    [
        (
            "Activity Statement\nOctober 1, 2026 - October 31, 2026\nAccount Information\nAccount DU0000002\n",
            ("DU0000001", "DU0000002", "001-download"),
        ),
        (
            "Activity Statement\nSeptember 1, 2026 - September 30, 2026\nAccount Information\nAccount DU0000001\n",
            ("DU0000001", "001-download"),
        ),
    ],
)
def test_ibkr_rejects_generic_filename_when_pdf_header_conflicts(
    tmp_path: Path, header_text: str, forbidden: tuple[str, ...]
) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "stage"
    page = _ConfigurableIbkrPage(dl_dir, account_id="DU0000001")
    page.pdf_downloads["string:202610"] = ("001-download (1).pdf", _make_text_pdf([header_text]))

    stage = api.Stage("ibkr", stage_dir, spec=IbkrProvider.spec)
    req = api.FetchRequest(date(2026, 10, 1), date(2026, 10, 31), True, ("activity-statement-pdf",))
    asyncio.run(IbkrProvider().fetch(page, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "error"
    assert stage.artifacts == ()
    assert list(stage_dir.glob("*.pdf")) == []
    assert stage.errors
    assert stage.coverage["activity-statement-pdf"]["exhausted"] is False
    _assert_no_raw_identifiers(stage, forbidden)


def test_ibkr_accepts_positive_pdf_ignores_incidental_body_and_allows_generic_unknown(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "stage"
    page = _ConfigurableIbkrPage(dl_dir, account_id="DU0000001")
    valid_pdf = _make_text_pdf(
        [
            "Activity Statement\n"
            "October 1, 2026 - October 31, 2026\n"
            "Account Information\n"
            "Name Synthetic Holder\n"
            "Account DU0000001\n"
            "Generated: 2026-11-05\n"
            "Trades\n"
            "2026-09-28 Transfer from Account U0000099\n"
        ]
    )
    page.pdf_downloads["string:202610"] = ("001-DU0000001_202610_202610 (1).pdf", valid_pdf)
    page.pdf_downloads["string:202611"] = ("002-download (1).pdf", _MINIMAL_PDF)

    stage = api.Stage("ibkr", stage_dir, spec=IbkrProvider.spec)
    req = api.FetchRequest(date(2026, 10, 1), date(2026, 11, 30), True, ("activity-statement-pdf",))
    asyncio.run(IbkrProvider().fetch(page, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "ok"
    assert stage.errors == ()
    assert sorted(a.name for a in stage.artifacts) == [
        "ibkr--rel-du0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-du0000001--activity-statement_2026-11.pdf",
    ]
    assert stage.coverage["activity-statement-pdf"]["exhausted"] is True


def test_ibkr_mixed_valid_and_contradicted_months_retains_valid_sibling(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "stage"
    page = _ConfigurableIbkrPage(dl_dir, account_id="U0000001")
    nov_pdf = _make_text_pdf(
        [
            "Activity Statement\n"
            "November 1, 2026 - November 30, 2026\n"
            "Account Information\n"
            "Account U0000001\n"
        ]
    )
    page.pdf_downloads["string:202610"] = ("001-U0000001_202609_202609.pdf", _MINIMAL_PDF)
    page.pdf_downloads["string:202611"] = ("002-U0000001_202611_202611.pdf", nov_pdf)

    stage = api.Stage("ibkr", stage_dir, spec=IbkrProvider.spec)
    req = api.FetchRequest(date(2026, 10, 1), date(2026, 11, 30), True, ("activity-statement-pdf",))
    asyncio.run(IbkrProvider().fetch(page, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert [a.name for a in stage.artifacts] == ["ibkr--rel-u0000001--activity-statement_2026-11.pdf"]
    assert len(stage.errors) == 1
    assert stage.coverage["activity-statement-pdf"]["exhausted"] is False
    _assert_no_raw_identifiers(stage, ("U0000001", "001-U0000001_202609_202609"))


def test_ibkr_retry_after_timeout_reselects_stale_modal_period_and_date(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "stage"

    class _StaleRetryPage(_ConfigurableIbkrPage):
        def __init__(self, dl_dir: Path) -> None:
            super().__init__(dl_dir, account_id="U0000001")
            self.fail_first = True
            self.seen_on_download: list[tuple[str, str]] = []

        async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
            if "openOptionsModal" in expression:
                self.modal_open = True
                self.modal_opens += 1
                # Portal resets/stales selections when modal reopens
                self.modal_period = "string:DAILY"
                self.modal_report_date = "string:202609"
                return True
            return await super().evaluate(expression, arg, timeout_s=timeout_s)

        async def download(self, action: Any, *, suffixes: tuple[str, ...] = (), timeout_s: float = 45.0) -> Path:
            if self.fail_first:
                self.fail_first = False
                self.modal_open = False
                raise api.DownloadTimeoutError("timed out waiting for download")
            self.seen_on_download.append((self.modal_period, self.modal_report_date))
            self.modal_open = False
            period_num = self.modal_report_date.replace("string:", "")
            p = self._dl_dir / f"001-U0000001_{period_num}_{period_num}.pdf"
            p.write_bytes(_MINIMAL_PDF)
            return p

    page = _StaleRetryPage(dl_dir)
    stage = api.Stage("ibkr", stage_dir, spec=IbkrProvider.spec)
    req = api.FetchRequest(date(2026, 10, 1), date(2026, 10, 31), True, ("activity-statement-pdf",))
    asyncio.run(IbkrProvider().fetch(page, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "ok"
    assert page.seen_on_download == [("string:MONTHLY", "string:202610")]
    assert [a.name for a in stage.artifacts] == ["ibkr--rel-u0000001--activity-statement_2026-10.pdf"]


def test_ibkr_annual_pdf_guard_accepts_matching_and_rejects_contradictions(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()

    # Positive annual match (F-prefix account + host prefix + Chrome duplicate suffix)
    ok_page = _ConfigurableIbkrPage(dl_dir, account_id="F0000001")
    ok_page.yearly_opts = ["string:2025"]
    ok_pdf = _make_text_pdf(
        [
            "Activity Statement\n"
            "January 1, 2025 - December 31, 2025\n"
            "Account Information\n"
            "Account F0000001\n"
        ]
    )
    ok_page.pdf_downloads["string:2025"] = ("001-F0000001_20250101_20251231 (1).pdf", ok_pdf)
    ok_stage = api.Stage("ibkr", tmp_path / "stage_ok", spec=IbkrProvider.spec)
    req = api.FetchRequest(date(2025, 1, 1), date(2025, 12, 31), True, ("activity-statement-annual-pdf",))
    asyncio.run(IbkrProvider().fetch(ok_page, req, ok_stage))
    assert ok_stage.finalize(req.artifacts, req.period_start, req.period_end) == "ok"
    assert [a.name for a in ok_stage.artifacts] == ["ibkr--rel-f0000001--activity-statement-annual_2025.pdf"]

    # Contradiction: wrong year in header with generic filename
    wrong_yr_page = _ConfigurableIbkrPage(dl_dir, account_id="F0000001")
    wrong_yr_page.yearly_opts = ["string:2025"]
    wrong_yr_pdf = _make_text_pdf(
        [
            "Activity Statement\n"
            "January 1, 2024 - December 31, 2024\n"
            "Account Information\n"
            "Account F0000001\n"
        ]
    )
    wrong_yr_page.pdf_downloads["string:2025"] = ("001-statement.pdf", wrong_yr_pdf)
    wrong_yr_stage = api.Stage("ibkr", tmp_path / "stage_yr", spec=IbkrProvider.spec)
    asyncio.run(IbkrProvider().fetch(wrong_yr_page, req, wrong_yr_stage))
    assert wrong_yr_stage.finalize(req.artifacts, req.period_start, req.period_end) == "error"
    assert wrong_yr_stage.artifacts == ()
    _assert_no_raw_identifiers(wrong_yr_stage, ("F0000001", "001-statement"))

    # Contradiction: monthly header when annual was requested
    monthly_hdr_page = _ConfigurableIbkrPage(dl_dir, account_id="F0000001")
    monthly_hdr_page.yearly_opts = ["string:2025"]
    monthly_hdr_pdf = _make_text_pdf(
        [
            "Activity Statement\n"
            "October 1, 2025 - October 31, 2025\n"
            "Account Information\n"
            "Account F0000001\n"
        ]
    )
    monthly_hdr_page.pdf_downloads["string:2025"] = ("002-statement.pdf", monthly_hdr_pdf)
    monthly_hdr_stage = api.Stage("ibkr", tmp_path / "stage_mon", spec=IbkrProvider.spec)
    asyncio.run(IbkrProvider().fetch(monthly_hdr_page, req, monthly_hdr_stage))
    assert monthly_hdr_stage.finalize(req.artifacts, req.period_start, req.period_end) == "error"
    assert monthly_hdr_stage.artifacts == ()


def test_ibkr_tax_zip_guard_checks_member_facts_and_allows_generic_unknown(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    req = api.FetchRequest(date(2025, 1, 1), date(2025, 12, 31), True, ("tax-forms",))

    # Wrong account in ZIP member despite generic ZIP filename
    bad_acct_page = _ConfigurableIbkrPage(dl_dir, account_id="U0000001")
    bad_acct_page.available_tax_years = ["2025"]
    bad_acct_page.zip_downloads["2025"] = (
        "001-tax_forms (1).zip",
        {"U0000002.2025.f1042S.pdf": _MINIMAL_PDF},
    )
    bad_acct_stage = api.Stage("ibkr", tmp_path / "stage_bad_acct", spec=IbkrProvider.spec)
    asyncio.run(IbkrProvider().fetch(bad_acct_page, req, bad_acct_stage))
    assert bad_acct_stage.finalize(req.artifacts, req.period_start, req.period_end) == "error"
    assert bad_acct_stage.artifacts == ()
    assert bad_acct_stage.coverage["tax-forms"]["exhausted"] is False
    _assert_no_raw_identifiers(bad_acct_stage, ("U0000001", "U0000002", "001-tax_forms"))

    # Wrong year in ZIP member despite generic ZIP filename
    bad_yr_page = _ConfigurableIbkrPage(dl_dir, account_id="U0000001")
    bad_yr_page.available_tax_years = ["2025"]
    bad_yr_page.zip_downloads["2025"] = (
        "002-tax_forms.zip",
        {"U0000001.2024.f1042S.pdf": _MINIMAL_PDF, "U0000001.2024.dividends.html": "<html></html>"},
    )
    bad_yr_stage = api.Stage("ibkr", tmp_path / "stage_bad_yr", spec=IbkrProvider.spec)
    asyncio.run(IbkrProvider().fetch(bad_yr_page, req, bad_yr_stage))
    assert bad_yr_stage.finalize(req.artifacts, req.period_start, req.period_end) == "error"
    assert bad_yr_stage.artifacts == ()
    assert bad_yr_stage.coverage["tax-forms"]["exhausted"] is False

    # Positive match with DF account prefix
    ok_page = _ConfigurableIbkrPage(dl_dir, account_id="DF0000001")
    ok_page.available_tax_years = ["2025"]
    ok_page.zip_downloads["2025"] = (
        "003-DF0000001_2025 (1).zip",
        {"DF0000001.2025.f1042S.pdf": _MINIMAL_PDF, "instructions_2026.txt": "notes"},
    )
    ok_stage = api.Stage("ibkr", tmp_path / "stage_ok", spec=IbkrProvider.spec)
    asyncio.run(IbkrProvider().fetch(ok_page, req, ok_stage))
    assert ok_stage.finalize(req.artifacts, req.period_start, req.period_end) == "ok"
    assert [a.name for a in ok_stage.artifacts] == ["ibkr--rel-df0000001--tax-forms_2025.zip"]

    # Generic ZIP filename + generic member names (unknown evidence) must not be rejected
    unk_page = _ConfigurableIbkrPage(dl_dir, account_id="I0000001")
    unk_page.available_tax_years = ["2025"]
    unk_page.zip_downloads["2025"] = (
        "004-download.zip",
        {"1042s.pdf": _MINIMAL_PDF, "dividends.html": "<html></html>"},
    )
    unk_stage = api.Stage("ibkr", tmp_path / "stage_unk", spec=IbkrProvider.spec)
    asyncio.run(IbkrProvider().fetch(unk_page, req, unk_stage))
    assert unk_stage.finalize(req.artifacts, req.period_start, req.period_end) == "ok"
    assert [a.name for a in unk_stage.artifacts] == ["ibkr--rel-i0000001--tax-forms_2025.zip"]


def test_ibkr_unknown_evidence_is_neither_rejected_nor_marked_verified(tmp_path: Path) -> None:
    from statement_fetch.providers.ibkr import _check_activity_pdf_download, _check_tax_zip_download

    generic_pdf = tmp_path / "001-download (1).pdf"
    generic_pdf.write_bytes(_MINIMAL_PDF)
    pdf_check = _check_activity_pdf_download(
        generic_pdf,
        expected_rel="U0000001",
        expected_period="2026-10",
        cadence="monthly",
    )
    assert pdf_check.contradicted is False
    assert pdf_check.verified is False
    assert pdf_check.account_status == "unknown"
    assert pdf_check.period_status == "unknown"

    generic_zip = _write_custom_zip(
        tmp_path / "002-tax_package (1).zip",
        {"1042s.pdf": _MINIMAL_PDF, "dividends.html": "<html></html>"},
    )
    zip_check = _check_tax_zip_download(
        generic_zip,
        expected_rel="U0000001",
        expected_year="2025",
    )
    assert zip_check.contradicted is False
    assert zip_check.verified is False
    assert zip_check.account_status == "unknown"
    assert zip_check.period_status == "unknown"

    # Positive evidence IS marked verified
    verified_pdf = tmp_path / "003-DI0000001_202610_202610 (1).pdf"
    verified_pdf.write_bytes(
        _make_text_pdf(
            [
                "Activity Statement\n"
                "October 1, 2026 - October 31, 2026\n"
                "Account Information\n"
                "Account DI0000001\n"
            ]
        )
    )
    pos_check = _check_activity_pdf_download(
        verified_pdf,
        expected_rel="DI0000001",
        expected_period="2026-10",
        cadence="monthly",
    )
    assert pos_check.contradicted is False
    assert pos_check.verified is True


@pytest.mark.parametrize("change", ["bytes", "account", "period", "legacy", "missing", "duplicate", "none"])
def test_ibkr_reuse_requires_matching_receipt(tmp_path: Path, change: str) -> None:
    import json

    dl = tmp_path / "downloads"
    dl.mkdir()
    output = tmp_path / "output"

    def fetch():
        return asyncio.run(api.run_async_fetch(
            IbkrProvider(), _FakeHost(_FakeIbkrPage(dl)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30),
                             artifacts=("activity-statement-pdf",), skip_existing=True),
            stage_dir=output,
        ))

    first = fetch()
    assert first.status == "ok"
    saved = first.artifacts[0].path
    receipt = output / "manifest.json"
    payload = json.loads(receipt.read_bytes())
    entry = payload["artifacts"][0]
    if change == "bytes":
        saved.write_bytes(_MINIMAL_PDF + b"\n% replaced copy")
    if change == "account":
        entry["meta"]["rel"] = "U0000002"
    if change == "period":
        entry["period"] = "2026-10"
    if change == "legacy":
        entry["meta"].pop("identity_policy", None)
    if change == "duplicate":
        payload["artifacts"].append(entry)
    receipt.write_text(json.dumps(payload))
    if change == "missing":
        receipt.unlink()
    before = {p.name: p.read_bytes() for p in output.iterdir()}
    second = fetch()
    if change == "none":
        assert second.status == "ok"
        assert second.artifacts[0].sha256 == first.artifacts[0].sha256
    else:
        assert second.status == "error"
        assert not second.artifacts
        assert not second.coverage.get("activity-statement-pdf", {}).get("exhausted")
        assert {p.name: p.read_bytes() for p in output.iterdir()} == before
        assert "U0000001" not in str(second.errors)


def test_ibkr_annual_month_range_and_auxiliary_tax_year(tmp_path: Path) -> None:
    from statement_fetch.providers.ibkr import _check_activity_pdf_download, _check_tax_zip_download

    pdf = tmp_path / "U0000001_202501_202512.pdf"
    pdf.write_bytes(_MINIMAL_PDF)
    assert _check_activity_pdf_download(
        pdf, expected_rel="U0000001", expected_period="2025", cadence="annual"
    ).verified
    archive = _write_custom_zip(tmp_path / "download.zip", {"instructions_2026.txt": "help"})
    result = _check_tax_zip_download(archive, expected_rel="U0000001", expected_year="2025")
    assert result.period_status == "unknown"
    _write_custom_zip(archive, {"U0000001.2025.f1042S.pdf": _MINIMAL_PDF, "U0000002.2025.csv": "a,b"})
    assert _check_tax_zip_download(archive, expected_rel="U0000001", expected_year="2025").contradicted


def test_ibkr_reuse_conflict_preserves_sibling_and_previous_receipt(tmp_path: Path) -> None:
    dl = tmp_path / "downloads"
    dl.mkdir()
    output = tmp_path / "output"
    req = api.FetchRequest(
        period_start=date(2026, 10, 1), period_end=date(2026, 11, 30),
        artifacts=("activity-statement-pdf",), skip_existing=True,
    )

    def fetch():
        return asyncio.run(api.run_async_fetch(
            IbkrProvider(), _FakeHost(_FakeIbkrPage(dl)), req, stage_dir=output,
        ))

    first = fetch()
    assert first.status == "ok" and len(first.artifacts) == 2
    good, changed = first.artifacts
    changed.path.write_bytes(_MINIMAL_PDF + b"\n% different")
    before = {p: p.read_bytes() for p in output.iterdir()}
    second = fetch()
    assert second.status == "partial"
    assert [art.name for art in second.artifacts] == [good.name]
    assert not second.coverage.get("activity-statement-pdf", {}).get("exhausted")
    assert second.manifest_path and second.manifest_path != first.manifest_path
    assert all(p.read_bytes() == data for p, data in before.items())


@pytest.mark.parametrize("stamp", ["2026-01-02", "1 January 2026", "January 1, 2026"])
def test_ibkr_single_generation_date_is_not_a_period(tmp_path: Path, stamp: str) -> None:
    from statement_fetch.providers.ibkr import _check_activity_pdf_download

    pdf = tmp_path / "001-ActivityStatement_2026-01-02.pdf"
    pdf.write_bytes(_make_text_pdf([f"Activity Statement\n{stamp}\nAccount U0000001"]))
    check = _check_activity_pdf_download(
        pdf, expected_rel="U0000001", expected_period="2025-12", cadence="monthly"
    )
    assert check.period_status == "unknown"


@pytest.mark.parametrize("prefix", ["2025", "tax"])
def test_ibkr_tax_year_ignores_package_generation_date(tmp_path: Path, prefix: str) -> None:
    from statement_fetch.providers.ibkr import _check_tax_zip_download

    archive = _write_custom_zip(
        tmp_path / f"001-U0000001_{prefix}_2026-03-15.zip", {"U0000001.2025.f1042S.pdf": _MINIMAL_PDF}
    )
    assert _check_tax_zip_download(archive, expected_rel="U0000001", expected_year="2025").verified


def test_ibkr_hyphenated_month_range_and_unrelated_months(tmp_path: Path) -> None:
    from statement_fetch.providers.ibkr import _check_activity_pdf_download, _extract_period_from_filename

    pdf = tmp_path / "001-U0000001_2025-01_2025-12.pdf"
    pdf.write_bytes(_MINIMAL_PDF)
    assert _check_activity_pdf_download(
        pdf, expected_rel="U0000001", expected_period="2025", cadence="annual"
    ).verified
    assert _extract_period_from_filename("U0000001_2025-01_export_2025-12") is None
