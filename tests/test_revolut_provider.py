"""Unit tests for the private Revolut Personal Android provider (`providers/revolut.py`)."""
from __future__ import annotations

import ast
import asyncio
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from pdf_fixtures import make_multipage_pdf as _make_text_pdf
from pdf_fixtures import make_pdf
from statement_fetch import _agent_device, api, cli
from statement_fetch.providers import revolut

_VALID_PERSONAL_CSV = (
    "Type,Product,Started Date,Completed Date,Description,Amount,Fee,Currency,State,Balance\n"
    "CARD_PAYMENT,Current,2026-11-02 10:00:00,2026-11-02 10:05:00,Coffee Shop,-4.50,0.00,GBP,COMPLETED,100.00\n"
)

_VALID_SAVINGS_CSV = (
    "Date,Description,Money out,Money in,Balance\n"
    "02 Nov 2026,Interest paid,,1.25,501.25\n"
)

_VALID_PDF = make_pdf("revolut synthetic statement")


class _FakeAndroidSession:
    """Scripted mock implementing `AndroidDevice` for deterministic Revolut provider tests."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        active_hubs: set[str] | None = None,
        empty_hubs: set[str] | None = None,
        sink_label: str = "Statement Sink",
        trigger_sharesheet: bool = True,
        savings_snapshot: str = "",
        corrupt_csv: bool = False,
    ) -> None:
        self._tmp_path = tmp_path
        self._active_hubs = active_hubs if active_hubs is not None else {
            "Personal",
            "Savings",
            "Crypto",
            "General Investment",
            "Commodities",
        }
        self._empty_hubs = empty_hubs or set()
        self._sink_label = sink_label
        self._trigger_sharesheet = trigger_sharesheet
        self._savings_checked: set[str] = set()
        self._savings_snapshot = savings_snapshot
        self._corrupt_csv = corrupt_csv

        self.screen = "home"
        self.current_hub = ""
        self.selected_format = "CSV"
        self.selected_month = "Nov 2026"
        self.pkg = revolut.REVOLUT_PACKAGE
        self.taps: list[str] = []
        self.dl_seq = 0

    async def current_package(self) -> str:
        return self.pkg

    async def snapshot(self) -> str:
        if self.pkg == revolut.INTENT_RESOLVER_PACKAGE:
            return f"Share via\n{self._sink_label}\nNearby Share\n"
        if self.screen == "home":
            return 'Home\nMore account actions\nInvest\n@e68 [button] "Profile"\n'
        if self.screen == "profile":
            return "Profile\nDocuments & statements\n"
        if self.screen == "docs_hub":
            return "Documents & statements\n" + "\n".join(sorted(self._active_hubs)) + "\nGeneral\n"
        if self.screen == "hub_menu":
            if self.current_hub in self._empty_hubs:
                return f"{self.current_hub}\nNo statements available\n"
            if self.current_hub == "Personal":
                return "Personal\nAccount statement\nStatement of fees\nAccount confirmation\n"
            if self.current_hub == "Savings":
                return "Savings\nSavings statements\n"
            return f"{self.current_hub}\nAccount statement\n"
        if self.screen == "personal_gen":
            return (
                f"Account statement\nPeriod\n{self.selected_month}\nFormat\nCSV\nPDF\nCurrencies\n"
                "id=com.revolut.revolut:id/largeActionButton Generate\n"
            )
        if self.screen == "period_picker":
            return "Month\nFrom\nTo\nMay 2026\nJun 2026\nJul 2026\nAug 2026\nSep 2026\nOct 2026\nNov 2026\nDec 2026\nApply\n"
        if self.screen == "currencies_picker":
            return "Currencies\nReset\nGBP\nEUR\nHKD\nSelect\n"
        if self.screen == "savings_select":
            if self._savings_snapshot:
                return self._savings_snapshot
            gbp_state = "[checked]" if "@e38" in self._savings_checked else "[unchecked]"
            closed_state = "[checked]" if "@e64" in self._savings_checked else "[unchecked]"
            return (
                'Select accounts\n'
                '@e37 [group] "Savings, Instant Access GBP"\n'
                f'  @e38 [checkbox] "Savings" {gbp_state}\n'
                '@e63 [group] "Savings, Old Vault, Closed"\n'
                f'  @e64 [checkbox] "Savings" {closed_state}\n'
                '@e69 [button] "com.revolut.revolut:id/goToButton"\n'
                '  @e70 [text] "Select"\n'
            )
        if self.screen == "shared_gen":
            return (
                "PDF\nCSV\nFrom\nTo\nMay 2026\nJun 2026\nJul 2026\nAug 2026\nSep 2026\nOct 2026\nNov 2026\nDec 2026\n"
                "id=com.revolut.revolut:id/goToButton Generate\n"
            )
        if self.screen == "fees_gen":
            return "Statement of fees\nid=com.revolut.revolut:id/largeActionButton Generate\n"
        return ""

    async def tap(self, selector: str, *, timeout_ms: int = 10_000) -> None:
        # Enforce real agent-device selector syntax (reject invalid keys like desc= or unquoted spaces)
        if not selector.startswith("@e"):
            if "=" not in selector:
                raise ValueError(f"Expected key=value selector, got {selector!r}")
            key, val = selector.split("=", 1)
            if key not in ("id", "role", "text", "label", "value"):
                raise ValueError(f"Unknown selector key {key!r} in {selector!r}")
            if " " in val and not (val.startswith('"') and val.endswith('"')):
                raise ValueError(f"Multi-word selector value must be quoted: {selector!r}")
        self.taps.append(selector)
        unquoted = selector
        if "=" in selector:
            k, v = selector.split("=", 1)
            if v.startswith('"') and v.endswith('"'):
                unquoted = f"{k}={v[1:-1]}"
        if selector in ("@e38", "@e64"):
            self._savings_checked.add(selector)
            return
        if unquoted in ("label=Profile", "text=Profile", "id=com.revolut.revolut:id/avatar"):
            self.screen = "profile"
        elif unquoted == "text=Documents & statements":
            self.screen = "docs_hub"
        elif unquoted.startswith("text=") and unquoted[5:] in self._active_hubs:
            self.current_hub = unquoted[5:]
            self.screen = "hub_menu"
        elif unquoted == "text=Account statement":
            self.screen = "personal_gen" if self.current_hub == "Personal" else "shared_gen"
        elif unquoted == "text=Savings statements":
            self.screen = "savings_select"
        elif unquoted == "text=Statement of fees":
            self.screen = "fees_gen"
        elif unquoted == "text=Period":
            self.screen = "period_picker"
        elif unquoted == "text=Apply":
            self.screen = "personal_gen"
        elif unquoted == "text=Currencies":
            self.screen = "currencies_picker"
        elif unquoted in ("text=Select", "id=com.revolut.revolut:id/picker_button") and self.screen == "currencies_picker":
            self.screen = "personal_gen"
        elif unquoted in ("id=com.revolut.revolut:id/goToButton", "text=Select") and self.screen == "savings_select":
            self.screen = "shared_gen"
        elif unquoted in ("text=CSV", "text=PDF"):
            self.selected_format = unquoted[5:]
        elif unquoted.startswith("text=") and revolut._parse_month_year(unquoted[5:]) is not None:
            self.selected_month = unquoted[5:]
        elif unquoted in (
            "id=com.revolut.revolut:id/largeActionButton",
            "id=com.revolut.revolut:id/goToButton",
            "text=Generate",
        ):
            if self._trigger_sharesheet:
                self.pkg = revolut.INTENT_RESOLVER_PACKAGE
            else:
                self.pkg = revolut.STATEMENT_SINK_PACKAGE
        elif unquoted in ("text=Statement Sink", "text=Save to Downloads"):
            self.pkg = revolut.REVOLUT_PACKAGE

    async def fill(self, selector: str, value: str, *, timeout_ms: int = 10_000) -> None:
        return None

    async def scroll(self, direction: str = "down", amount: int = 1) -> None:
        return None

    async def back(self) -> None:
        self.pkg = revolut.REVOLUT_PACKAGE
        if self.screen in ("personal_gen", "shared_gen", "fees_gen", "savings_select"):
            self.screen = "docs_hub"
        elif self.screen == "hub_menu":
            self.screen = "docs_hub"
        else:
            self.screen = "home"

    async def reopen_app(self) -> None:
        self.pkg = revolut.REVOLUT_PACKAGE
        self.screen = "home"

    async def wait_for(self, text_or_selector: str, *, timeout_ms: int = 15_000) -> None:
        return None

    async def sleep(self, seconds: float) -> None:
        return None

    def _csv_for_selected_month(self, *, savings: bool = False) -> str:
        parsed = revolut._parse_month_year(self.selected_month)
        yr, mo = parsed if parsed is not None else (2026, 11)
        if savings:
            mo_abbr = revolut._MONTH_ABBRS[mo - 1]
            return f"Date,Description,Money out,Money in,Balance\n02 {mo_abbr} {yr},Interest paid,,1.25,501.25\n"
        return (
            "Type,Product,Started Date,Completed Date,Description,Amount,Fee,Currency,State,Balance\n"
            f"CARD_PAYMENT,Current,{yr:04d}-{mo:02d}-02 10:00:00,{yr:04d}-{mo:02d}-02 10:05:00,Coffee Shop,-4.50,0.00,GBP,COMPLETED,100.00\n"
        )

    async def pull_download(
        self,
        trigger: Any,
        *,
        suffixes: tuple[str, ...] = (),
        timeout_s: float = 30.0,
        cleanup: bool = True,
        refusal_check: Any = None,
    ) -> Path:
        await trigger()
        self.dl_seq += 1
        ext = suffixes[0] if suffixes else ".csv"
        out = self._tmp_path / f"dl-{self.dl_seq}{ext}"
        if ext == ".pdf":
            if self.current_hub == "General Investment":
                out.write_bytes(make_pdf("Period 01 Nov 2026 - 30 Nov 2026"))
            else:
                out.write_bytes(_VALID_PDF)
        elif self._corrupt_csv:
            out.write_text("<html>not csv</html>", encoding="utf-8")
        elif self.current_hub == "Savings":
            out.write_text(self._csv_for_selected_month(savings=True), encoding="utf-8")
        else:
            out.write_text(self._csv_for_selected_month(savings=False), encoding="utf-8")
        self.pkg = revolut.REVOLUT_PACKAGE
        return out


def test_revolut_registration_spec_and_zero_common_imports() -> None:
    reg = cli.get_plugin_registry()
    assert "revolut" in reg.list_provider_ids()
    prov = reg.get_provider("revolut")
    assert isinstance(prov, revolut.RevolutProvider)
    assert isinstance(prov, api.Provider)

    target = prov.spec.target
    assert target.kind == "android"
    assert isinstance(target, _agent_device.AndroidTarget) or type(target).__name__ == "AndroidTarget"
    assert target.package == "com.revolut.revolut"
    assert target.expected_packages == (
        "com.revolut.revolut",
        "com.android.intentresolver",
        "android",
        "io.github.statementfetch.sink",
    )

    assert prov.spec.default_artifact_ids() == ("current-csv", "current-pdf", "savings-csv", "savings-pdf")
    amap = prov.spec.artifact_map()
    assert set(amap) == set(revolut.REVOLUT_ALL_ARTIFACTS)
    for aid, aspec in amap.items():
        assert aspec.period_mode == "range"
        if aid == "statement-of-fees":
            assert aspec.cadence == "annual"
            assert aspec.content_addressed is True
        elif aid.endswith("-csv"):
            assert aspec.cadence == "monthly"
            assert aspec.content_addressed is False
        else:
            assert aspec.cadence == "monthly"
            assert aspec.content_addressed is True

    # Zero _common.py imports (public provider uses statement_fetch.api only)
    src_path = Path(revolut.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert "_common" not in (node.module or ""), "revolut.py must not import _common"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "_common" not in alias.name, "revolut.py must not import _common"


def test_revolut_is_logged_in_checks_package_and_passcode_blockers(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()

    class _ProbeSession(_FakeAndroidSession):
        def __init__(self) -> None:
            super().__init__(tmp_path)
            self.snap_text = "Home\nMore account actions\n"
            self.snap_calls = 0

        async def snapshot(self) -> str:
            self.snap_calls += 1
            return self.snap_text

    async def _run() -> None:
        s = _ProbeSession()
        # Wrong foreground package -> False without calling snapshot
        s.pkg = "com.android.launcher"
        assert await prov.is_logged_in(s) is False
        assert s.snap_calls == 0

        # Passcode prompt -> False
        s.pkg = revolut.REVOLUT_PACKAGE
        s.snap_text = "Passcode\nForgot your passcode?\n"
        assert await prov.is_logged_in(s) is False

        # Home screen -> True
        s.snap_text = "Home\nMore account actions\n"
        assert await prov.is_logged_in(s) is True

        # Already inside Documents & statements -> True
        s.snap_text = "Documents & statements\nPersonal\nSavings\n"
        assert await prov.is_logged_in(s) is True

        # Inner Personal -> Statements screen left open from previous run -> True
        s.snap_text = "Personal\nStatements\nAccount statement\nStatement of fees\nConfirmations\nAccount confirmation\n"
        assert await prov.is_logged_in(s) is True

        # Profile menu -> True
        s.snap_text = "Profile\nSecurity\nLog out\n"
        assert await prov.is_logged_in(s) is True

        # Cold-start blank / splash screen -> False (must not false-positive before passcode)
        s.snap_text = "Revolut\nLoading...\n"
        assert await prov.is_logged_in(s) is False

        # Passcode blocker takes precedence even if background labels leak
        s.snap_text = "Passcode\nAccount statement\n"
        assert await prov.is_logged_in(s) is False

    asyncio.run(_run())


def test_revolut_fetch_all_hubs_sharesheet_and_canonical_filenames(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl_tmp = tmp_path / "dl"
    dl_tmp.mkdir()
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()

    sess = _FakeAndroidSession(dl_tmp, sink_label="Statement Sink", trigger_sharesheet=True)
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=revolut.REVOLUT_ALL_ARTIFACTS,
        options={"currencies": "gbp", "include_closed": False},
    )
    stage = api.Stage("revolut", stage_dir, spec=prov.spec)

    asyncio.run(prov.fetch(sess, req, stage))

    assert stage.errors == ()
    assert stage.skipped == ()
    by_aid = {a.artifact_id: a for a in stage.artifacts}
    assert set(by_aid) == set(revolut.REVOLUT_ALL_ARTIFACTS)

    assert by_aid["current-csv"].name == "revolut--personal--rel-gbp--current_2026-11.csv"
    assert by_aid["current-csv"].kind == "current"
    assert by_aid["current-pdf"].name == "revolut--personal--rel-gbp--current-statement_2026-11.pdf"
    assert by_aid["current-pdf"].kind == "current-statement"
    assert by_aid["savings-csv"].name == "revolut--personal--rel-all--savings_2026-11.csv"
    assert by_aid["savings-csv"].kind == "savings"
    assert by_aid["savings-pdf"].name == "revolut--personal--rel-all--savings-statement_2026-11.pdf"
    assert by_aid["crypto-csv"].name == "revolut--personal--rel-all--crypto-statement_2026-11.csv"
    assert by_aid["invest-pdf"].name == "revolut--personal--rel-all--invest-statement_2026-11.pdf"
    assert by_aid["commodities-csv"].name == "revolut--personal--rel-all--commodities-statement_2026-11.csv"
    assert by_aid["statement-of-fees"].name == "revolut--personal--rel-gbp--statement-of-fees_2026.pdf"

    # ShareSheet tapped "Statement Sink", and closed savings account (@e64) was NOT tapped
    assert 'text="Statement Sink"' in sess.taps
    assert "@e38" in sess.taps
    assert "@e64" not in sess.taps


def test_revolut_sharesheet_target_and_inactive_hub_skip_and_include_closed(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl_tmp = tmp_path / "dl"
    dl_tmp.mkdir()
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()

    sess = _FakeAndroidSession(
        dl_tmp,
        active_hubs={"Personal", "Savings"},
        sink_label='@e2 [text] "Save to Downloads"\n@e3 [text] "Statement Sink"',
        trigger_sharesheet=True,
    )
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("savings-csv", "crypto-csv", "commodities-pdf"),
        options={"include_closed": True},
    )
    stage = api.Stage("revolut", stage_dir, spec=prov.spec)

    asyncio.run(prov.fetch(sess, req, stage))

    assert [a.artifact_id for a in stage.artifacts] == ["savings-csv"]
    assert 'text="Statement Sink"' in sess.taps
    assert 'text="Save to Downloads"' not in sess.taps
    assert "@e64" in sess.taps
    assert stage.skipped == (
        {"artifact": "crypto-csv", "reason": "empty:hub-not-active"},
        {"artifact": "commodities-pdf", "reason": "empty:hub-not-active"},
    )


def test_parse_numberpickers_and_savings_checkbox_helpers() -> None:
    picker_snap = """\
  @e10 [label] "From"
  @e11 [numberpicker]
    @e12 [button] "Nov 2026"
    @e13 [text-field] "Dec 2026"
  @e14 [label] "To"
  @e15 [numberpicker]
    @e16 [button] "Nov 2026"
    @e17 [text-field] "Dec 2026"
"""
    pickers = revolut._parse_numberpickers(picker_snap)
    assert len(pickers) == 2
    assert pickers[0]["current"] == (2026, 12)
    assert pickers[0]["buttons"] == [("@e12", (2026, 11))]
    assert pickers[1]["current"] == (2026, 12)
    assert pickers[1]["buttons"] == [("@e16", (2026, 11))]

    savings_snap = """\
  @e1 [label] "Select accounts"
  @e2 [group] "Savings, Instant Access, Closed"
    @e3 [checkbox] "Savings" [unchecked]
  @e4 [group] "Savings, Instant Access, GBP"
    @e5 [checkbox] "Savings" [checked]
  @e6 [group] "Savings, Bonus Saver, GBP"
    @e7 [checkbox] "Savings" [unchecked]
"""
    assert revolut._find_first_unchecked_savings_checkbox_ref(savings_snap, include_closed=False) == "@e7"
    assert revolut._find_first_unchecked_savings_checkbox_ref(savings_snap, include_closed=True) == "@e3"

    profile_menu_snap = 'Profile\n"Your plan"\n"Personal details"\n"Documents & statements"\n"Security"\n"Help"'
    assert revolut._is_documents_hub(profile_menu_snap) is False

    docs_hub_snap = 'Documents & statements\n"Personal"\n"Savings"\n"Crypto"\n"General Investment"\n"Commodities"\n"General"'
    assert revolut._is_documents_hub(docs_hub_snap) is True

    disabled_snap = (
        '@e35 [list] "No results found"\n'
        '@e48 [text] "There are no relevant transactions to show for the selected products"\n'
        '@e49 [button] "com.revolut.revolut:id/goToButton" [disabled]\n'
        '  @e50 [text] "Generate" [disabled]\n'
    )
    assert revolut._snapshot_has_empty_marker(disabled_snap) is True
    assert revolut._is_generate_disabled(disabled_snap) is True
    assert revolut._is_generate_disabled('@e49 [button] "com.revolut.revolut:id/goToButton"\n  @e50 [text] "Generate"') is False
    assert "android" in revolut.RevolutProvider().spec.target.expected_packages


def test_revolut_records_diagnostic_notes_and_specific_skip_reasons(tmp_path: Path) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    class _SkipVariantsSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path, mode: str) -> None:
            super().__init__(download_dir, active_hubs={"Personal", "Savings", "Crypto"}, trigger_sharesheet=True)
            self._mode = mode

        async def snapshot(self) -> str:
            if self._mode == "item_missing" and self.screen == "hub_menu":
                return 'Crypto\n"Tax summary"'
            if self._mode == "empty_marker" and self.screen == "shared_gen":
                return 'Account statement\n"No relevant transactions"'
            if self._mode == "generate_disabled" and self.screen == "shared_gen":
                return (
                    'Account statement\n'
                    'Nov 2026\n'
                    '@e1 [button] "CSV"\n'
                    '@e49 [button] "com.revolut.revolut:id/goToButton" [disabled]\n'
                    '  @e50 [text] "Generate" [disabled]\n'
                )
            return await super().snapshot()

    prov = revolut.RevolutProvider()
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("crypto-csv",),
    )

    for mode, expected_reason in (
        ("item_missing", "item-missing"),
        ("empty_marker", "empty:no-activity"),
        ("generate_disabled", "empty:generate-disabled"),
    ):
        dl_dir = tmp_path / f"dl-{mode}"
        dl_dir.mkdir()
        st_dir = tmp_path / f"st-{mode}"
        st_dir.mkdir()
        rec = DiagnosticRecorder()
        stage = api.Stage("revolut", st_dir, spec=prov.spec)
        stage.attach_diagnostics(rec)
        sess = _SkipVariantsSession(dl_dir, mode=mode)

        asyncio.run(prov.fetch(sess, req, stage))

        assert stage.skipped == ({"artifact": "crypto-csv", "reason": expected_reason},)
        # A missing menu entry is not proof of an empty hub.
        assert stage.coverage["crypto-csv"]["exhausted"] is (mode != "item_missing")
        actions = [s["action"] for s in rec.to_dict(include_steps=True).get("steps", [])]
        assert "revolut.artifact" in actions
        assert "revolut.open_hub" in actions

    # Also verify ShareSheet milestone note on a successful Personal PDF fetch
    dl_ok = tmp_path / "dl-ok"
    dl_ok.mkdir()
    st_ok = tmp_path / "st-ok"
    st_ok.mkdir()
    rec_ok = DiagnosticRecorder()
    stage_ok = api.Stage("revolut", st_ok, spec=prov.spec)
    stage_ok.attach_diagnostics(rec_ok)
    sess_ok = _FakeAndroidSession(dl_ok, active_hubs={"Personal"}, trigger_sharesheet=True)
    req_ok = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("current-pdf",),
    )
    asyncio.run(prov.fetch(sess_ok, req_ok, stage_ok))
    steps_ok = rec_ok.to_dict(include_steps=True).get("steps", [])
    assert any(s["action"] == "revolut.sharesheet" and "Statement Sink" in s.get("detail", "") for s in steps_ok)


def test_revolut_multi_month_chunking_day1_partial_month_and_existing_keys(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()

    # 1. Day-1 two-month request (2026-11-01..2026-12-01) produces two single-month exports newest-first
    dl1 = tmp_path / "dl1"
    dl1.mkdir()
    st1 = tmp_path / "st1"
    st1.mkdir()
    sess1 = _FakeAndroidSession(dl1, active_hubs={"Personal"}, trigger_sharesheet=True)
    req1 = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 12, 1),
        artifacts=("current-csv",),
    )
    stage1 = api.Stage("revolut", st1, spec=prov.spec)
    asyncio.run(prov.fetch(sess1, req1, stage1))
    assert stage1.errors == ()
    assert [a.name for a in stage1.artifacts] == [
        "revolut--personal--rel-all--current_2026-12-01_to_2026-12-01.csv",
        "revolut--personal--rel-all--current_2026-11.csv",
    ]
    # Stayed on the same Personal Account statement screen across both months
    assert sess1.taps.count('text="Personal"') == 1

    # 2. Partial December + existing_keys skips already-held Nov PDF; fees stays annual (not chunked)
    dl2 = tmp_path / "dl2"
    dl2.mkdir()
    st2 = tmp_path / "st2"
    st2.mkdir()
    sess2 = _FakeAndroidSession(dl2, active_hubs={"Personal"}, trigger_sharesheet=True)
    req2 = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 12, 7),
        artifacts=("current-pdf", "statement-of-fees"),
        existing_keys=("revolut--personal--rel-all--current-statement_2026-11.pdf",),
    )
    stage2 = api.Stage("revolut", st2, spec=prov.spec)
    asyncio.run(prov.fetch(sess2, req2, stage2))
    assert stage2.errors == ()
    assert [a.name for a in stage2.artifacts] == [
        "revolut--personal--rel-all--current-statement_2026-12-01_to_2026-12-07.pdf",
        "revolut--personal--rel-all--statement-of-fees_2026.pdf",
    ]
    assert stage2.skipped == (
        {"artifact": "current-pdf", "reason": "already_held:revolut--personal--rel-all--current-statement_2026-11.pdf"},
    )
    assert stage2.finalize(req2.artifacts, req2.period_start, req2.period_end) == "ok"


def test_revolut_session_budget_truncation_emits_partial_and_truthful_hull(tmp_path: Path, monkeypatch: Any) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    clock = [100.0]

    def _fake_monotonic() -> float:
        return clock[0]

    class _ClockSession(_FakeAndroidSession):
        async def pull_download(self, trigger: Any, **kwargs: Any) -> Path:
            out = await super().pull_download(trigger, **kwargs)
            # First download pushes clock past the 10s budget
            clock[0] += 15.0
            return out

    monkeypatch.setattr(revolut.time, "monotonic", _fake_monotonic)
    sess = _ClockSession(dl, active_hubs={"Personal", "Savings"}, trigger_sharesheet=True)
    req = api.FetchRequest(
        period_start=date(2026, 8, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-csv", "savings-csv"),
        options={"session_budget_s": 10.0},
    )
    stage = api.Stage("revolut", st, spec=prov.spec)
    asyncio.run(prov.fetch(sess, req, stage))

    status = stage.finalize(req.artifacts, req.period_start, req.period_end)
    assert status == "partial"
    assert [a.name for a in stage.artifacts] == ["revolut--personal--rel-all--current_2026-10.csv"]
    assert stage.coverage["current-csv"] == {
        "covered_from": "2026-10-01",
        "covered_to": "2026-10-31",
        "exhausted": False,
        "truncated_reason": "session_budget",
        "verified_intervals": [["2026-10-01", "2026-10-31"]],
    }
    assert stage.coverage["savings-csv"] == {
        "covered_from": "",
        "covered_to": "",
        "exhausted": False,
        "truncated_reason": "session_budget",
    }
    assert {"artifact": "savings-csv", "reason": "session_budget"} in stage.skipped


def test_revolut_relock_and_unreachable_hub_fail_closed(tmp_path: Path) -> None:
    import pytest

    prov = revolut.RevolutProvider()

    # 1. Passcode screen mid-run raises RuntimeError instead of empty:hub-not-active
    class _LockedSession(_FakeAndroidSession):
        async def snapshot(self) -> str:
            return "Passcode\nForgot your passcode?\n"

    dl1 = tmp_path / "dl1"
    dl1.mkdir()
    st1 = tmp_path / "st1"
    st1.mkdir()
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("current-csv",),
    )
    with pytest.raises(RuntimeError, match="locked"):
        asyncio.run(prov.fetch(_LockedSession(dl1), req, api.Stage("revolut", st1, spec=prov.spec)))

    # 2. Unreachable Documents hub raises RuntimeError instead of empty:hub-not-active
    class _StuckHomeSession(_FakeAndroidSession):
        async def tap(self, selector: str, *, timeout_ms: int = 10_000) -> None:
            self.taps.append(selector)

    dl2 = tmp_path / "dl2"
    dl2.mkdir()
    st2 = tmp_path / "st2"
    st2.mkdir()
    with pytest.raises(RuntimeError, match="Documents & statements"):
        asyncio.run(prov.fetch(_StuckHomeSession(dl2), req, api.Stage("revolut", st2, spec=prov.spec)))


def test_revolut_month_empty_marker_does_not_poison_earlier_month(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _DecEmptyNovActiveSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Crypto"}, trigger_sharesheet=True)
            self._selected_month = (2026, 12)

        async def snapshot(self) -> str:
            if self.screen == "shared_gen":
                if self._selected_month == (2026, 12):
                    return (
                        "Account statement\nCSV\nPDF\nFrom\nTo\n"
                        '@e10 [label] "From"\n'
                        '@e11 [numberpicker]\n'
                        '  @e12 [button] "Nov 2026"\n'
                        '  @e13 [text-field] "Dec 2026"\n'
                        '@e14 [label] "To"\n'
                        '@e15 [numberpicker]\n'
                        '  @e16 [button] "Nov 2026"\n'
                        '  @e17 [text-field] "Dec 2026"\n'
                        '"No relevant transactions"\n'
                        '@e49 [button] "com.revolut.revolut:id/goToButton" [disabled]\n'
                        '  @e50 [text] "Generate" [disabled]\n'
                    )
                return (
                    "Account statement\nCSV\nPDF\nFrom\nTo\n"
                    '@e10 [label] "From"\n'
                    '@e11 [numberpicker]\n'
                    '  @e13 [text-field] "Nov 2026"\n'
                    '@e14 [label] "To"\n'
                    '@e15 [numberpicker]\n'
                    '  @e17 [text-field] "Nov 2026"\n'
                    'id=com.revolut.revolut:id/goToButton Generate\n'
                )
            return await super().snapshot()

        async def tap(self, selector: str, *, timeout_ms: int = 10_000) -> None:
            if selector in ("@e12", "@e16"):
                self._selected_month = (2026, 11)
                self.taps.append(selector)
                return
            await super().tap(selector, timeout_ms=timeout_ms)

    sess = _DecEmptyNovActiveSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 12, 31),
        artifacts=("crypto-csv",),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)
    asyncio.run(prov.fetch(sess, req, stage))

    assert stage.errors == ()
    assert [a.name for a in stage.artifacts] == ["revolut--personal--rel-all--crypto-statement_2026-11.csv"]
    assert stage.skipped == ({"artifact": "crypto-csv", "reason": "empty:no-activity"},)
    assert stage.finalize(req.artifacts, req.period_start, req.period_end) == "ok"


def test_revolut_per_artifact_timings_and_diagnostics_steps_count(tmp_path: Path) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    rec = DiagnosticRecorder()
    for idx in range(30):
        rec.record(f"step.{idx}", detail=f"detail-{idx}")
    summary = rec.to_dict(include_steps=False)
    assert "steps" not in summary
    assert summary["steps_count"] == 30

    stage = api.Stage("revolut", st, spec=prov.spec)
    stage.attach_diagnostics(rec)
    sess = _FakeAndroidSession(dl, active_hubs={"Personal"}, trigger_sharesheet=True)
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("current-csv", "current-pdf"),
    )
    asyncio.run(prov.fetch(sess, req, stage))

    assert "dl.current-csv" in stage.timings_s
    assert "dl.current-pdf" in stage.timings_s
    assert stage.timings_s["dl.current-csv"] >= 0.0
    assert stage.timings_s["dl.current-pdf"] >= 0.0
    assert rec.to_dict(include_steps=False)["steps_count"] > 30


def test_revolut_download_timeout_isolates_failed_artifact_and_continues(tmp_path: Path) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _PdfTimeoutSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal"}, trigger_sharesheet=True)
            self.pdf_attempts = 0
            self.csv_attempts = 0

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            await trigger()
            ext = suffixes[0] if suffixes else ".csv"
            if ext == ".pdf":
                self.pdf_attempts += 1
                # Leave app on generator screen / sharesheet as in a real delivery timeout
                raise api.DownloadTimeoutError("Timed out waiting for PDF download")
            self.csv_attempts += 1
            self.dl_seq += 1
            out = self._tmp_path / f"dl-{self.dl_seq}{ext}"
            out.write_text(self._csv_for_selected_month(savings=False), encoding="utf-8")
            self.pkg = revolut.REVOLUT_PACKAGE
            return out

    rec = DiagnosticRecorder()
    stage = api.Stage("revolut", st, spec=prov.spec)
    stage.attach_diagnostics(rec)
    sess = _PdfTimeoutSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 8, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-csv", "current-pdf"),
    )

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert sess.csv_attempts == 3
    assert sess.pdf_attempts == 1
    assert [a.name for a in stage.artifacts] == [
        "revolut--personal--rel-all--current_2026-10.csv",
        "revolut--personal--rel-all--current_2026-09.csv",
        "revolut--personal--rel-all--current_2026-08.csv",
    ]
    assert len(stage.errors) == 1
    assert "current-pdf" in stage.errors[0]
    assert stage.skipped == ()
    assert "dl.current-pdf" in stage.timings_s
    assert stage.coverage["current-csv"] == {
        "covered_from": "2026-08-01",
        "covered_to": "2026-10-31",
        "exhausted": True,
        "verified_intervals": [["2026-08-01", "2026-10-31"]],
    }
    assert stage.coverage["current-pdf"] == {
        "covered_from": "",
        "covered_to": "",
        "exhausted": False,
        "truncated_reason": "provider_error",
    }
    steps = rec.to_dict(include_steps=True).get("steps", [])
    assert any(
        s["action"] == "revolut.delivery"
        and "current-pdf period=2026-10 status=not_delivered" in s.get("detail", "")
        for s in steps
    )


def test_revolut_download_timeout_after_first_month_preserves_partial_coverage(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _SecondPdfTimeoutSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal"}, trigger_sharesheet=True)
            self.pdf_attempts = 0

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            ext = suffixes[0] if suffixes else ".csv"
            if ext == ".pdf":
                self.pdf_attempts += 1
                if self.pdf_attempts >= 2:
                    await trigger()
                    raise api.DownloadTimeoutError("Timed out waiting for second PDF")
            return await super().pull_download(trigger, suffixes=suffixes, timeout_s=timeout_s, cleanup=cleanup)

    sess = _SecondPdfTimeoutSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 8, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-pdf",),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert sess.pdf_attempts == 2
    assert [a.name for a in stage.artifacts] == [
        "revolut--personal--rel-all--current-statement_2026-10.pdf",
    ]
    assert len(stage.errors) == 1
    assert "current-pdf" in stage.errors[0]
    assert stage.skipped == ()
    assert stage.coverage["current-pdf"] == {
        "covered_from": "2026-10-01",
        "covered_to": "2026-10-31",
        "exhausted": False,
        "truncated_reason": "provider_error",
        "verified_intervals": [["2026-10-01", "2026-10-31"]],
    }


def test_revolut_non_timeout_export_error_still_propagates(tmp_path: Path) -> None:
    import pytest

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _CrashSession(_FakeAndroidSession):
        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            await trigger()
            raise RuntimeError("unexpected device error")

    sess = _CrashSession(dl, active_hubs={"Personal"}, trigger_sharesheet=True)
    req = api.FetchRequest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-pdf", "current-csv"),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)

    with pytest.raises(RuntimeError, match="unexpected device error"):
        asyncio.run(prov.fetch(sess, req, stage))


def test_revolut_download_timeout_resets_screen_and_reopens_hub(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _StuckOnGeneratorTimeoutSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal"}, trigger_sharesheet=True)
            self.back_calls = 0

        async def back(self) -> None:
            self.back_calls += 1
            await super().back()

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            ext = suffixes[0] if suffixes else ".csv"
            if ext == ".pdf":
                await trigger()
                # App stays on generator screen (with sharesheet still foregrounded until back())
                self.screen = "personal_gen"
                self.pkg = revolut.INTENT_RESOLVER_PACKAGE
                raise api.DownloadTimeoutError("PDF never delivered")
            return await super().pull_download(trigger, suffixes=suffixes, timeout_s=timeout_s, cleanup=cleanup)

    sess = _StuckOnGeneratorTimeoutSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-csv", "current-pdf"),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert [a.name for a in stage.artifacts] == [
        "revolut--personal--rel-all--current_2026-10.csv",
        "revolut--personal--rel-all--current_2026-09.csv",
    ]
    # Hub was opened initially for Oct, then re-opened after PDF timeout reset for Sep
    assert sess.taps.count('text="Personal"') == 2
    assert sess.taps.count('text="Account statement"') == 2
    assert sess.back_calls >= 1







def test_revolut_download_timeout_never_presses_back_inside_revolut(tmp_path: Path) -> None:
    """After a timeout with Revolut already in front (e.g. it fell back to Home), the provider must not press
    back: from Home that exits the app and aborts the run. In-app screens are unwound by the hub navigation."""
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _FallsHomeOnTimeoutSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal"})
            self.backs_from_home = 0

        async def back(self) -> None:
            if self.screen == "home" and self.pkg == revolut.REVOLUT_PACKAGE:
                self.backs_from_home += 1
                self.pkg = "com.google.android.apps.nexuslauncher"
                return
            await super().back()

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            ext = suffixes[0] if suffixes else ".csv"
            if ext == ".pdf":
                await trigger()
                self.screen = "home"
                self.pkg = revolut.REVOLUT_PACKAGE
                raise api.DownloadTimeoutError("PDF never delivered")
            return await super().pull_download(trigger, suffixes=suffixes, timeout_s=timeout_s, cleanup=cleanup)

    sess = _FallsHomeOnTimeoutSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-csv", "current-pdf"),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert sess.backs_from_home == 0
    assert status == "partial"
    assert [a.name for a in stage.artifacts] == [
        "revolut--personal--rel-all--current_2026-10.csv",
        "revolut--personal--rel-all--current_2026-09.csv",
    ]


def test_revolut_download_timeout_dismisses_stacked_foreign_screens(tmp_path: Path) -> None:
    """A share sheet over the sink needs more than one back to return to Revolut; bounded by a small cap."""
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _StackedForeignSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal"})
            self.foreign_stack: list[str] = []
            self.back_calls = 0

        async def current_package(self) -> str:
            return self.foreign_stack[-1] if self.foreign_stack else self.pkg

        async def back(self) -> None:
            self.back_calls += 1
            if self.foreign_stack:
                self.foreign_stack.pop()
                return
            await super().back()

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            ext = suffixes[0] if suffixes else ".csv"
            if ext == ".pdf":
                await trigger()
                self.screen = "personal_gen"
                self.pkg = revolut.REVOLUT_PACKAGE
                self.foreign_stack = [revolut.STATEMENT_SINK_PACKAGE, revolut.INTENT_RESOLVER_PACKAGE]
                raise api.DownloadTimeoutError("PDF never delivered")
            return await super().pull_download(trigger, suffixes=suffixes, timeout_s=timeout_s, cleanup=cleanup)

    sess = _StackedForeignSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-csv", "current-pdf"),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert sess.foreign_stack == []
    assert len(stage.artifacts) == 2


def test_revolut_delivery_refusal_matcher() -> None:
    assert revolut._revolut_delivery_refusal("Link sent to user@example.com") == "emailed"
    assert (
        revolut._revolut_delivery_refusal("We\u2019ve emailed you a link to download your doc\u2026")
        == "emailed"
    )
    assert revolut._revolut_delivery_refusal("We've emailed you a link to download") == "emailed"
    assert (
        revolut._revolut_delivery_refusal("We couldn't generate your statements\nPlease try again later")
        == "generation_failed"
    )
    assert (
        revolut._revolut_delivery_refusal("We couldn\u2019t generate your statement")
        == "generation_failed"
    )
    assert revolut._revolut_delivery_refusal("Generating your statement...") is None


def test_revolut_download_refused_records_reason_and_continues(tmp_path: Path) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _RefusedSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal", "Savings"}, trigger_sharesheet=True)
            self.seen_refusal_checks: list[Any] = []

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            self.seen_refusal_checks.append(refusal_check)
            await trigger()
            ext = suffixes[0] if suffixes else ".csv"
            if self.current_hub == "Personal" and ext == ".pdf":
                raise api.DownloadRefusedError("emailed")
            if self.current_hub == "Savings" and ext == ".csv":
                raise api.DownloadRefusedError("generation_failed")
            return await super().pull_download(
                lambda: asyncio.sleep(0),
                suffixes=suffixes,
                timeout_s=timeout_s,
                cleanup=cleanup,
            )

    rec = DiagnosticRecorder()
    stage = api.Stage("revolut", st, spec=prov.spec)
    stage.attach_diagnostics(rec)
    sess = _RefusedSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("current-csv", "current-pdf", "savings-csv"),
    )

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert all(cb is revolut._revolut_delivery_refusal for cb in sess.seen_refusal_checks)
    assert [a.artifact_id for a in stage.artifacts] == ["current-csv"]
    assert stage.errors == (
        "current-pdf 2026-11: Revolut emailed the statement instead of delivering it",
        "savings-csv 2026-11: Revolut could not generate the statement",
    )
    assert stage.coverage["current-csv"]["exhausted"] is True
    assert stage.coverage["current-pdf"]["exhausted"] is False
    assert stage.coverage["savings-csv"]["exhausted"] is False
    steps = rec.to_dict(include_steps=True).get("steps", [])
    assert any(
        s["action"] == "revolut.delivery" and "current-pdf period=2026-11 status=emailed" in s.get("detail", "")
        for s in steps
    )
    assert any(
        s["action"] == "revolut.delivery"
        and "savings-csv period=2026-11 status=generation_failed" in s.get("detail", "")
        for s in steps
    )


def test_revolut_emailed_refusal_retries_in_place_and_recovers(tmp_path: Path) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _EventuallyReadySession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal", "Savings"}, trigger_sharesheet=True)
            self.attempts: dict[tuple[str, str], int] = {}
            self.sleeps: list[float] = []

        async def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            await trigger()
            ext = suffixes[0] if suffixes else ".csv"
            key = (self.current_hub, ext)
            self.attempts[key] = self.attempts.get(key, 0) + 1
            # PDF recovers on retry 1; CSV recovers on retry 2; Savings generation_failed never retries.
            if key == ("Personal", ".pdf") and self.attempts[key] == 1:
                raise api.DownloadRefusedError("emailed")
            if key == ("Personal", ".csv") and self.attempts[key] <= 2:
                raise api.DownloadRefusedError("emailed")
            if key == ("Savings", ".csv"):
                raise api.DownloadRefusedError("generation_failed")
            return await super().pull_download(
                lambda: asyncio.sleep(0),
                suffixes=suffixes,
                timeout_s=timeout_s,
                cleanup=cleanup,
            )

    rec = DiagnosticRecorder()
    stage = api.Stage("revolut", st, spec=prov.spec)
    stage.attach_diagnostics(rec)
    sess = _EventuallyReadySession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
        artifacts=("current-csv", "current-pdf", "savings-csv"),
    )

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert [a.artifact_id for a in stage.artifacts] == ["current-csv", "current-pdf"]
    assert stage.coverage["current-csv"]["exhausted"] is True
    assert stage.coverage["current-pdf"]["exhausted"] is True
    assert stage.coverage["savings-csv"]["exhausted"] is False
    # CSV tried 3 times (25 s + 30 s); PDF tried 2 times (25 s); generation_failed tried once (no retry).
    assert sess.attempts == {
        ("Personal", ".csv"): 3,
        ("Personal", ".pdf"): 2,
        ("Savings", ".csv"): 1,
    }
    retry_sleeps = [s for s in sess.sleeps if s >= 20.0]
    assert retry_sleeps == [25.0, 30.0, 25.0]
    steps = rec.to_dict(include_steps=True).get("steps", [])
    assert any(
        s["action"] == "revolut.delivery" and "status=emailed_retry attempt=1 max_attempts=2 wait_s=25" in s.get("detail", "")
        for s in steps
    )
    assert any(
        s["action"] == "revolut.delivery" and "status=emailed_recovered attempt=2" in s.get("detail", "")
        for s in steps
    )
    assert any(
        s["action"] == "revolut.delivery" and "status=emailed_recovered attempt=1" in s.get("detail", "")
        for s in steps
    )


def test_revolut_emailed_retry_respects_budget_and_session_lock(tmp_path: Path) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _AlwaysEmailedSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path, *, lock_on_sleep: bool = False) -> None:
            super().__init__(download_dir, active_hubs={"Personal"}, trigger_sharesheet=True)
            self.attempts = 0
            self.sleeps: list[float] = []
            self._lock_on_sleep = lock_on_sleep
            self._locked = False

        async def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            if self._lock_on_sleep and seconds >= 20.0:
                self._locked = True

        async def snapshot(self) -> str:
            if self._locked:
                return "Enter passcode\nForgot your passcode?\n"
            return await super().snapshot()

        async def pull_download(
            self,
            trigger: Any,
            *,
            suffixes: tuple[str, ...] = (),
            timeout_s: float = 30.0,
            cleanup: bool = True,
            refusal_check: Any = None,
        ) -> Path:
            await trigger()
            self.attempts += 1
            raise api.DownloadRefusedError("emailed")

    # 1) Tight session budget (10 s < 25 s retry wait): skips retry immediately without sleeping 25 s.
    rec = DiagnosticRecorder()
    stage = api.Stage("revolut", st / "budget", spec=prov.spec)
    stage.attach_diagnostics(rec)
    sess_budget = _AlwaysEmailedSession(dl)
    req_budget = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
        artifacts=("current-pdf",),
        options={"session_budget_s": 10.0},
    )
    asyncio.run(prov.fetch(sess_budget, req_budget, stage))
    assert sess_budget.attempts == 1
    assert not any(s >= 20.0 for s in sess_budget.sleeps)
    steps = rec.to_dict(include_steps=True).get("steps", [])
    assert any(
        s["action"] == "revolut.delivery" and "status=emailed_retry_skipped reason=budget" in s.get("detail", "")
        for s in steps
    )

    # 2) App locks during retry wait: fails fast with RuntimeError instead of tapping PIN screen.
    stage_lock = api.Stage("revolut", st / "lock", spec=prov.spec)
    sess_lock = _AlwaysEmailedSession(dl, lock_on_sleep=True)
    req_lock = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
        artifacts=("current-pdf",),
    )
    with pytest.raises(RuntimeError, match="re-locked"):
        asyncio.run(prov.fetch(sess_lock, req_lock, stage_lock))
    assert sess_lock.attempts == 1


def test_revolut_picker_floor_skips_before_history_without_generating(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _FloorPickerSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"General Investment", "Personal"}, trigger_sharesheet=True)
            self.invest_generate_taps = 0
            self.selected_month = "Oct 2026"
            self.personal_selected = (2026, 10)

        async def snapshot(self) -> str:
            if self.pkg == revolut.INTENT_RESOLVER_PACKAGE:
                return await super().snapshot()
            if self.screen == "shared_gen" and self.current_hub == "General Investment":
                # Floor at Oct 2026: no earlier-month button exists in either numberpicker.
                return (
                    "Account statement\nCSV\nPDF\nFrom\nTo\n"
                    '@e10 [label] "From"\n'
                    "@e11 [numberpicker]\n"
                    '  @e13 [text-field] "Oct 2026"\n'
                    '  @e14 [button] "Nov 2026"\n'
                    '@e15 [label] "To"\n'
                    "@e16 [numberpicker]\n"
                    '  @e18 [text-field] "Oct 2026"\n'
                    '  @e19 [button] "Nov 2026"\n'
                    "id=com.revolut.revolut:id/goToButton Generate\n"
                )
            if self.screen == "period_picker":
                y, m = self.personal_selected
                cur_lbl = revolut._month_label(date(y, m, 1))
                prev_m = (y, m - 1) if m > 1 else (y - 1, 12)
                prev_lbl = revolut._month_label(date(prev_m[0], prev_m[1], 1))
                return (
                    "Month\nFrom\nTo\n"
                    "@e21 [numberpicker]\n"
                    f'  @e22 [button] "{prev_lbl}"\n'
                    f'  @e23 [text-field] "{cur_lbl}"\n'
                    "@e24 [numberpicker]\n"
                    f'  @e25 [button] "{prev_lbl}"\n'
                    f'  @e26 [text-field] "{cur_lbl}"\n'
                    "Apply\n"
                )
            return await super().snapshot()

        async def tap(self, selector: str, *, timeout_ms: int = 10_000) -> None:
            if selector == "@e22":
                y, m = self.personal_selected
                self.personal_selected = (y, m - 1) if m > 1 else (y - 1, 12)
                self.selected_month = revolut._month_label(date(*self.personal_selected, 1))
                self.taps.append(selector)
                return
            if selector == "@e25":
                self.taps.append(selector)
                return
            if self.current_hub == "General Investment" and "goToButton" in selector:
                self.selected_month = "Oct 2026"
                self.invest_generate_taps += 1
            await super().tap(selector, timeout_ms=timeout_ms)

    sess = _FloorPickerSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 8, 1),
        period_end=date(2026, 10, 31),
        artifacts=("invest-csv", "current-csv"),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "ok"
    assert stage.errors == ()
    assert sess.invest_generate_taps == 1
    assert [a.name for a in stage.artifacts] == [
        "revolut--personal--rel-all--invest-statement_2026-10.csv",
        "revolut--personal--rel-all--current_2026-10.csv",
        "revolut--personal--rel-all--current_2026-09.csv",
        "revolut--personal--rel-all--current_2026-08.csv",
    ]
    assert stage.skipped == ({"artifact": "invest-csv", "reason": "empty:before-history"},)
    assert stage.coverage["invest-csv"] == {
        "covered_from": "2026-08-01",
        "covered_to": "2026-10-31",
        "exhausted": True,
        "verified_intervals": [["2026-08-01", "2026-10-31"]],
    }
    assert stage.coverage["current-csv"] == {
        "covered_from": "2026-08-01",
        "covered_to": "2026-10-31",
        "exhausted": True,
        "verified_intervals": [["2026-08-01", "2026-10-31"]],
    }


def test_revolut_picker_parse_failure_does_not_generate_and_limits_coverage(tmp_path: Path) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _BrokenPickerSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"General Investment"}, trigger_sharesheet=True)
            self.invest_generate_taps = 0
            self.selected_month = "Oct 2026"

        async def snapshot(self) -> str:
            if self.pkg == revolut.INTENT_RESOLVER_PACKAGE:
                return await super().snapshot()
            if self.screen == "shared_gen":
                if self.invest_generate_taps == 0:
                    return (
                        "Account statement\nCSV\nPDF\nFrom\nTo\n"
                        "@e11 [numberpicker]\n"
                        '  @e13 [text-field] "Oct 2026"\n'
                        "@e16 [numberpicker]\n"
                        '  @e18 [text-field] "Oct 2026"\n'
                        "id=com.revolut.revolut:id/goToButton Generate\n"
                    )
                # Second chunk: broken/unparseable numberpicker (current is None)
                return (
                    "Account statement\nCSV\nPDF\nFrom\nTo\n"
                    "@e11 [numberpicker]\n"
                    '  @e13 [text-field] "???"\n'
                    "@e16 [numberpicker]\n"
                    '  @e18 [text-field] "???"\n'
                    "id=com.revolut.revolut:id/goToButton Generate\n"
                )
            return await super().snapshot()

        async def tap(self, selector: str, *, timeout_ms: int = 10_000) -> None:
            if "goToButton" in selector:
                self.invest_generate_taps += 1
            await super().tap(selector, timeout_ms=timeout_ms)

    rec = DiagnosticRecorder()
    stage = api.Stage("revolut", st, spec=prov.spec)
    stage.attach_diagnostics(rec)
    sess = _BrokenPickerSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 10, 31),
        artifacts=("invest-csv",),
    )

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    assert sess.invest_generate_taps == 1
    assert [a.name for a in stage.artifacts] == [
        "revolut--personal--rel-all--invest-statement_2026-10.csv",
    ]
    assert stage.errors == ("invest-csv 2026-09: month picker could not select the period",)
    assert stage.coverage["invest-csv"] == {
        "covered_from": "2026-10-01",
        "covered_to": "2026-10-31",
        "exhausted": False,
        "truncated_reason": "provider_error",
        "verified_intervals": [["2026-10-01", "2026-10-31"]],
    }
    steps = rec.to_dict(include_steps=True).get("steps", [])
    assert any(
        s["action"] == "revolut.picker" and "status=not_selected" in s.get("detail", "")
        for s in steps
    )


def test_revolut_picker_ceiling_and_label_tap_verification(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()

    class _CeilingSession(_FakeAndroidSession):
        async def snapshot(self) -> str:
            return (
                "@e11 [numberpicker]\n"
                '  @e12 [button] "Sep 2026"\n'
                '  @e13 [text-field] "Oct 2026"\n'
            )

    class _MissingLabelSession(_FakeAndroidSession):
        async def snapshot(self) -> str:
            return "Month\nFrom\nTo\nOct 2026\nApply\n"

    async def _run() -> None:
        r_ceil = await prov._step_numberpicker_to(_CeilingSession(dl), 0, (2026, 11))
        assert r_ceil == "ceiling"
        r_lbl_fail = await prov._select_month_range(
            _MissingLabelSession(dl), date(2026, 9, 1), date(2026, 9, 30), use_apply=True
        )
        assert r_lbl_fail == "failed"

    asyncio.run(_run())


def test_revolut_picker_without_readable_buttons_is_a_failure_not_a_floor() -> None:
    """A picker whose neighbouring months cannot be parsed proves nothing about history: never a floor."""
    prov = revolut.RevolutProvider()

    class _UnreadableButtonsSession:
        def __init__(self) -> None:
            self.taps: list[str] = []

        async def snapshot(self) -> str:
            return (
                "@e11 [numberpicker]\n"
                '  @e12 [button] "2026年9月"\n'
                '  @e13 [text-field] "Oct 2026"\n'
                '  @e14 [button] "2026年11月"\n'
            )

        async def tap(self, selector: str, *, timeout_ms: int = 10_000) -> None:
            self.taps.append(selector)

        async def sleep(self, seconds: float) -> None:
            return None

    sess = _UnreadableButtonsSession()
    result = asyncio.run(prov._step_numberpicker_to(sess, 0, (2026, 9)))  # type: ignore[arg-type]
    assert result == "failed"
    assert sess.taps == []


def test_revolut_current_pdf_runtime_scope_multi_vs_single_currency(tmp_path: Path) -> None:
    """Revolut current-pdf emits scope='multi' + currency='' for rel='all', and scope='one' + currency='GBP' for single currency."""
    prov = revolut.RevolutProvider()

    # Multi-currency (currencies="" -> rel="all")
    dl_multi = tmp_path / "dl_multi"
    dl_multi.mkdir()
    stage_multi = api.Stage("revolut", tmp_path / "stage_multi", spec=prov.spec)
    sess_multi = _FakeAndroidSession(dl_multi, sink_label="Statement Sink", trigger_sharesheet=True)
    req_multi = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("current-pdf",),
        options={"currencies": ""},
    )
    asyncio.run(prov.fetch(sess_multi, req_multi, stage_multi))
    assert len(stage_multi.artifacts) == 1
    a_multi = stage_multi.artifacts[0]
    assert a_multi.meta.get("rel") == "all"
    assert a_multi.scope == "multi"
    assert a_multi.currency == ""
    assert a_multi.product == "current"
    assert a_multi.facts_missing == ()

    # Single-currency (currencies="gbp" -> rel="gbp")
    dl_one = tmp_path / "dl_one"
    dl_one.mkdir()
    stage_one = api.Stage("revolut", tmp_path / "stage_one", spec=prov.spec)
    sess_one = _FakeAndroidSession(dl_one, sink_label="Statement Sink", trigger_sharesheet=True)
    req_one = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("current-pdf",),
        options={"currencies": "gbp"},
    )
    asyncio.run(prov.fetch(sess_one, req_one, stage_one))
    assert len(stage_one.artifacts) == 1
    a_one = stage_one.artifacts[0]
    assert a_one.meta.get("rel") == "gbp"
    assert a_one.scope == "one"
    assert a_one.currency == "GBP"
    assert a_one.product == "current"
    assert a_one.facts_missing == ()


def test_revolut_savings_emits_multi_scope_and_empty_currency(tmp_path: Path) -> None:
    """Revolut savings exports select all savings pockets together -> scope='multi', currency='', product='savings'."""
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl_sav"
    dl.mkdir()
    stage = api.Stage("revolut", tmp_path / "stage_sav", spec=prov.spec)
    sess = _FakeAndroidSession(dl, active_hubs={"Savings"}, sink_label="Statement Sink", trigger_sharesheet=True)
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("savings-csv",),
    )
    asyncio.run(prov.fetch(sess, req, stage))
    assert len(stage.artifacts) == 1
    art = stage.artifacts[0]
    assert art.scope == "multi"
    assert art.currency == ""
    assert art.product == "savings"
    assert art.facts_missing == ()


def test_revolut_sept_abbreviation_personal_period_and_commodities_empty_without_pickers(tmp_path: Path) -> None:
    """Sept (4-letter UK abbr) parses cleanly, and empty shared hubs without pickers skip cleanly."""
    assert revolut._parse_month_year("1 \u2013 30 Sept 2026") == (2026, 9)
    assert revolut._parse_month_year("Sept. 2026") == (2026, 9)

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _SeptAndCommoditiesSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal", "Commodities"}, trigger_sharesheet=True)
            self._personal_range_label = "Dec 2026"

        async def snapshot(self) -> str:
            if self.pkg == revolut.INTENT_RESOLVER_PACKAGE:
                return await super().snapshot()
            if self.screen == "personal_gen":
                return (
                    'Account statement\nCustom\n'
                    f'@e15 [text-field] "{self._personal_range_label}" [editable]\n'
                    f'Format, {self.selected_format}\nCurrencies, All\n'
                    'id=com.revolut.revolut:id/largeActionButton Generate\n'
                )
            if self.screen == "shared_gen" and self.current_hub == "Commodities":
                return (
                    'Statement\n'
                    '@e35 [list] "No results found"\n'
                    '  @e41 [group] "PDF" [selected]\n'
                    '  @e43 [group] "CSV"\n'
                    '  @e48 [text] "There are no relevant transactions to show for the selected products"\n'
                    '@e49 [button] "com.revolut.revolut:id/goToButton" [disabled]\n'
                    '  @e50 [text] "Generate" [disabled]\n'
                )
            return await super().snapshot()

        async def tap(self, selector: str, *, timeout_ms: int = 10_000) -> None:
            if selector == "@e15":
                self.taps.append(selector)
                self.screen = "period_picker"
                return
            if selector == 'text="Apply"':
                self._personal_range_label = "1 \u2013 30 Sept 2026"
            await super().tap(selector, timeout_ms=timeout_ms)

    stage = api.Stage("revolut", st, spec=prov.spec)
    sess = _SeptAndCommoditiesSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
        artifacts=("current-csv", "current-pdf", "commodities-csv", "commodities-pdf"),
    )

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "ok"
    assert stage.errors == ()
    assert [a.artifact_id for a in stage.artifacts] == ["current-csv", "current-pdf"]
    assert stage.coverage["current-csv"]["exhausted"] is True
    assert stage.coverage["current-pdf"]["exhausted"] is True
    assert stage.coverage["commodities-csv"]["exhausted"] is True
    assert stage.coverage["commodities-pdf"]["exhausted"] is True
    assert {"artifact": "commodities-csv", "reason": "empty:no-activity"} in stage.skipped
    assert {"artifact": "commodities-pdf", "reason": "empty:no-activity"} in stage.skipped


def test_revolut_ensure_documents_hub_reopens_app_if_back_exits_to_launcher(tmp_path: Path) -> None:
    """If back() from a standalone deep-link activity exits to launcher, reopen_app() recovers onto Home."""
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _DeepLinkExitSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal"}, trigger_sharesheet=True)
            self.screen = "standalone_deeplink"
            self.reopen_calls = 0

        async def snapshot(self) -> str:
            if self.pkg != revolut.REVOLUT_PACKAGE:
                return ""
            if self.screen == "standalone_deeplink":
                return "Account statement\nCustom\n"
            return await super().snapshot()

        async def back(self) -> None:
            if self.screen == "standalone_deeplink":
                self.pkg = "com.google.android.apps.nexuslauncher"
                self.screen = "launcher"
                return
            await super().back()

        async def reopen_app(self) -> None:
            self.reopen_calls += 1
            await super().reopen_app()

    stage = api.Stage("revolut", st, spec=prov.spec)
    sess = _DeepLinkExitSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-csv",),
    )

    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "ok"
    assert sess.reopen_calls == 1
    assert [a.artifact_id for a in stage.artifacts] == ["current-csv"]


def test_revolut_three_month_waves_advance_all_hubs_and_declare_session_budget_opt(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from statement_fetch._runner import parse_provider_options

    prov = revolut.RevolutProvider()
    parsed = parse_provider_options(["session_budget_s=120"], prov.spec)
    assert parsed["session_budget_s"] == 120

    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()
    clock = [100.0]

    def _fake_monotonic() -> float:
        return clock[0]

    class _WaveBudgetSession(_FakeAndroidSession):
        async def pull_download(self, trigger: Any, **kwargs: Any) -> Path:
            out = await super().pull_download(trigger, **kwargs)
            # 12 downloads (Wave 1: 6 Personal + 6 Savings) take 120s; 13th download pushes past 125s budget
            clock[0] += 10.0
            return out

    monkeypatch.setattr(revolut.time, "monotonic", _fake_monotonic)
    sess = _WaveBudgetSession(dl, active_hubs={"Personal", "Savings"}, trigger_sharesheet=True)
    req = api.FetchRequest(
        period_start=date(2026, 5, 1),
        period_end=date(2026, 12, 31),
        artifacts=("current-csv", "savings-csv"),
        options={"session_budget_s": 125},
    )
    stage = api.Stage("revolut", st, spec=prov.spec)
    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "partial"
    # Wave 1 (2026-12..2026-07) finishes BOTH Personal and Savings before Wave 2 starts!
    assert [a.name for a in stage.artifacts] == [
        "revolut--personal--rel-all--current_2026-12.csv",
        "revolut--personal--rel-all--current_2026-11.csv",
        "revolut--personal--rel-all--current_2026-10.csv",
        "revolut--personal--rel-all--current_2026-09.csv",
        "revolut--personal--rel-all--current_2026-08.csv",
        "revolut--personal--rel-all--current_2026-07.csv",
        "revolut--personal--rel-all--savings_2026-12.csv",
        "revolut--personal--rel-all--savings_2026-11.csv",
        "revolut--personal--rel-all--savings_2026-10.csv",
        "revolut--personal--rel-all--savings_2026-09.csv",
        "revolut--personal--rel-all--savings_2026-08.csv",
        "revolut--personal--rel-all--savings_2026-07.csv",
        "revolut--personal--rel-all--current_2026-06.csv",
    ]
    assert stage.coverage["current-csv"]["verified_intervals"] == [["2026-06-01", "2026-12-31"]]
    assert stage.coverage["savings-csv"]["verified_intervals"] == [["2026-07-01", "2026-12-31"]]
    assert stage.coverage["current-csv"]["exhausted"] is False
    assert stage.coverage["savings-csv"]["exhausted"] is False


def test_revolut_midrun_interruption_preserves_verified_intervals(tmp_path: Path) -> None:
    import pytest

    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _LockMidRunSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Personal"}, trigger_sharesheet=True)
            self.downloads_done = 0

        async def pull_download(self, trigger: Any, **kwargs: Any) -> Path:
            out = await super().pull_download(trigger, **kwargs)
            self.downloads_done += 1
            return out

        async def snapshot(self) -> str:
            if self.downloads_done >= 1:
                return "Passcode\nForgot your passcode?\n"
            return await super().snapshot()

    sess = _LockMidRunSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 8, 1),
        period_end=date(2026, 10, 31),
        artifacts=("current-csv",),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)
    with pytest.raises(RuntimeError, match="locked"):
        asyncio.run(prov.fetch(sess, req, stage))
    assert stage.coverage["current-csv"] == {
        "covered_from": "2026-10-01",
        "covered_to": "2026-10-31",
        "exhausted": False,
        "truncated_reason": "session_interrupted",
        "verified_intervals": [["2026-10-01", "2026-10-31"]],
    }





def test_revolut_period_validator_catches_mismatched_pdfs_and_csvs(tmp_path: Path) -> None:
    # 1. Invest / Crypto "Period 04 Oct 2026 - 31 Oct 2026" rejected for 2024-12, accepted for 2026-10
    p_invest = tmp_path / "invest.pdf"
    p_invest.write_bytes(_make_text_pdf(["Account Statement Period 04 Oct 2026 - 31 Oct 2026"]))
    assert (
        revolut._check_revolut_file_period(
            p_invest, fmt="pdf", expected_start=date(2024, 12, 6), expected_end=date(2024, 12, 31)
        )
        == "2026-10-04..2026-10-31"
    )
    assert (
        revolut._check_revolut_file_period(
            p_invest, fmt="pdf", expected_start=date(2026, 10, 1), expected_end=date(2026, 10, 31)
        )
        is None
    )

    # 2. Multi-page Personal PDF with empty AED page 1 and "from June 1, 2026 to June 23, 2026" on page 2
    p_pers = tmp_path / "personal.pdf"
    p_pers.write_bytes(_make_text_pdf(["AED Statement Generated on Dec 6, 2026", "Account transactions from June 1, 2026 to June 23, 2026"]))
    assert (
        revolut._check_revolut_file_period(
            p_pers, fmt="pdf", expected_start=date(2026, 6, 1), expected_end=date(2026, 6, 30)
        )
        is None
    )
    assert (
        revolut._check_revolut_file_period(
            p_pers, fmt="pdf", expected_start=date(2026, 5, 1), expected_end=date(2026, 5, 31)
        )
        == "2026-06-01..2026-06-23"
    )

    # 3. Savings PDF "1 Dec 2024 – 1 Jan 2025" accepted for 2024-12
    p_sav = tmp_path / "savings.pdf"
    p_sav.write_bytes(_make_text_pdf(["Savings statement 1 Dec 2024 - 1 Jan 2025"]))
    assert (
        revolut._check_revolut_file_period(
            p_sav, fmt="pdf", expected_start=date(2024, 12, 6), expected_end=date(2024, 12, 31)
        )
        is None
    )

    # 4. CSV mismatch vs boundary spillover
    c_bad = tmp_path / "bad.csv"
    c_bad.write_text("Date,Amount\n2026-10-05,10.00\n", encoding="utf-8")
    assert (
        revolut._check_revolut_file_period(
            c_bad, fmt="csv", expected_start=date(2024, 12, 1), expected_end=date(2024, 12, 31)
        )
        == "2026-10-05..2026-10-05"
    )
    c_spill = tmp_path / "spill.csv"
    c_spill.write_text("Date,Amount\n2024-11-30,5.00\n2024-12-01,10.00\n", encoding="utf-8")
    assert (
        revolut._check_revolut_file_period(
            c_spill, fmt="csv", expected_start=date(2024, 12, 6), expected_end=date(2024, 12, 31)
        )
        is None
    )


def test_revolut_fetch_rejects_mismatched_period_pdf_and_preserves_clean_coverage(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _WrongPeriodPdfSession(_FakeAndroidSession):
        async def pull_download(self, trigger: Any, **kwargs: Any) -> Path:
            out = await super().pull_download(trigger, **kwargs)
            if out.suffix.lower() == ".pdf":
                # Drop an Oct-2026 statement when Sep-2026 is requested
                out.write_bytes(_make_text_pdf(["Account Statement Period 04 Oct 2026 - 31 Oct 2026"]))
            return out

    sess = _WrongPeriodPdfSession(dl, active_hubs={"Personal"}, trigger_sharesheet=True)
    req = api.FetchRequest(
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
        artifacts=("current-pdf",),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)
    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "error"
    assert stage.artifacts == ()
    assert any("2026-10-04..2026-10-31 instead of 2026-09" in e for e in stage.errors)
    assert stage.coverage["current-pdf"]["exhausted"] is False
    assert "verified_intervals" not in stage.coverage["current-pdf"]


def test_revolut_picker_batched_seek_recovers_from_undershoot_and_overshoot(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    def _shift_ym(ym: tuple[int, int], delta: int) -> tuple[int, int]:
        total = ym[0] * 12 + (ym[1] - 1) + delta
        return total // 12, (total % 12) + 1

    class _BatchedWheelSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Crypto"}, trigger_sharesheet=True)
            self.wheels = [(2026, 12), (2026, 12)]
            self.burst_calls: list[tuple[str, int, int | None]] = []
            self._burst_idx = 0

        async def snapshot(self) -> str:
            if self.screen == "shared_gen":
                parts = ["Account statement\nCSV\nPDF\nFrom\nTo\n"]
                for i, cur in enumerate(self.wheels):
                    p = _shift_ym(cur, -1)
                    n = _shift_ym(cur, 1)
                    base = 10 + i * 10
                    parts.append(
                        f"@e{base} [numberpicker]\n"
                        f'  @e{base + 1} [button] "{revolut._month_label(date(p[0], p[1], 1))}"\n'
                        f'  @e{base + 2} [text-field] "{revolut._month_label(date(cur[0], cur[1], 1))}"\n'
                        f'  @e{base + 3} [button] "{revolut._month_label(date(n[0], n[1], 1))}"\n'
                    )
                parts.append("id=com.revolut.revolut:id/goToButton Generate\n")
                return "".join(parts)
            return await super().snapshot()

        async def tap(
            self,
            selector: str,
            *,
            timeout_ms: int = 10_000,
            count: int = 1,
            interval_ms: int | None = None,
        ) -> None:
            if selector in ("@e11", "@e13", "@e21", "@e23"):
                self.burst_calls.append((selector, count, interval_ms))
                idx = 0 if selector in ("@e11", "@e13") else 1
                sign = -1 if selector in ("@e11", "@e21") else 1
                self._burst_idx += 1
                # First burst undershoots by 1, second burst overshoots by 1, rest exact.
                actual = count
                if self._burst_idx == 1 and count >= 5:
                    actual = count - 1
                elif self._burst_idx == 2 and count >= 5:
                    actual = count + 1
                self.wheels[idx] = _shift_ym(self.wheels[idx], sign * actual)
                return
            await super().tap(selector, timeout_ms=timeout_ms)

    sess = _BatchedWheelSession(dl)
    sess.screen = "shared_gen"
    stage = api.Stage("revolut", st, spec=prov.spec)
    res = asyncio.run(
        prov._select_month_range(sess, date(2025, 4, 1), date(2025, 4, 30), use_apply=False, stage=stage)
    )
    assert res == "ok"
    assert sess.wheels == [(2025, 4), (2025, 4)]
    # 20-month seek on each wheel should take <= 6 batched calls total (not 40 single taps).
    assert len(sess.burst_calls) <= 6
    assert any(c[1] == 10 and c[2] == revolut._PICKER_BURST_INTERVAL_MS for c in sess.burst_calls)


def test_revolut_picker_floor_shares_across_group_and_skips_second_picker(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _GroupFloorSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"General Investment"}, trigger_sharesheet=True)
            self.invest_opens = 0
            self.second_picker_taps = 0
            self.selected_month = "Oct 2026"

        async def snapshot(self) -> str:
            if self.pkg == revolut.INTENT_RESOLVER_PACKAGE:
                return await super().snapshot()
            if self.screen == "shared_gen" and self.current_hub == "General Investment":
                return (
                    "Account statement\nCSV\nPDF\nFrom\nTo\n"
                    "@e11 [numberpicker]\n"
                    '  @e13 [text-field] "Oct 2026"\n'
                    '  @e14 [button] "Nov 2026"\n'
                    "@e16 [numberpicker]\n"
                    '  @e17 [button] "Sep 2026"\n'
                    '  @e18 [text-field] "Oct 2026"\n'
                    '  @e19 [button] "Nov 2026"\n'
                    "id=com.revolut.revolut:id/goToButton Generate\n"
                )
            return await super().snapshot()

        async def tap(
            self,
            selector: str,
            *,
            timeout_ms: int = 10_000,
            count: int = 1,
            interval_ms: int | None = None,
        ) -> None:
            if selector == 'text="General Investment"':
                self.invest_opens += 1
            if selector == "@e17":
                self.second_picker_taps += 1
            await super().tap(selector, timeout_ms=timeout_ms)

    sess = _GroupFloorSession(dl)
    req = api.FetchRequest(
        period_start=date(2026, 7, 1),
        period_end=date(2026, 9, 30),
        artifacts=("invest-csv", "invest-pdf"),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)
    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "empty"
    assert sess.invest_opens == 1
    assert sess.second_picker_taps == 0
    assert stage.skipped == (
        {"artifact": "invest-csv", "reason": "empty:before-history"},
        {"artifact": "invest-pdf", "reason": "empty:before-history"},
    )
    assert stage.coverage["invest-csv"]["exhausted"] is True
    assert stage.coverage["invest-pdf"]["exhausted"] is True


def test_revolut_open_hub_skips_commodities_empty_marker_with_tabs_structurally(tmp_path: Path) -> None:
    prov = revolut.RevolutProvider()
    dl = tmp_path / "dl"
    dl.mkdir()
    st = tmp_path / "st"
    st.mkdir()

    class _CommoditiesEmptyTabsSession(_FakeAndroidSession):
        def __init__(self, download_dir: Path) -> None:
            super().__init__(download_dir, active_hubs={"Commodities"}, trigger_sharesheet=True)
            self.commodities_opens = 0

        async def snapshot(self) -> str:
            if self.screen == "shared_gen" and self.current_hub == "Commodities":
                # Live Commodities layout: PDF/CSV tabs + "No results found" + disabled Generate + no pickers.
                return (
                    '@e36 [list] "No results found"\n'
                    '  @e42 [group] "PDF" [selected]\n'
                    '  @e44 [group] "CSV"\n'
                    '@e50 [button] "com.revolut.revolut:id/goToButton" [disabled]\n'
                    '  @e51 [text] "Generate" [disabled]\n'
                )
            return await super().snapshot()

        async def tap(
            self,
            selector: str,
            *,
            timeout_ms: int = 10_000,
            count: int = 1,
            interval_ms: int | None = None,
        ) -> None:
            if selector == 'text="Commodities"':
                self.commodities_opens += 1
            await super().tap(selector, timeout_ms=timeout_ms)

    sess = _CommoditiesEmptyTabsSession(dl)
    req = api.FetchRequest(
        period_start=date(2025, 5, 1),
        period_end=date(2025, 7, 31),
        artifacts=("commodities-csv", "commodities-pdf"),
    )
    stage = api.Stage("revolut", st, spec=prov.spec)
    asyncio.run(prov.fetch(sess, req, stage))
    status = stage.finalize(req.artifacts, req.period_start, req.period_end)

    assert status == "empty"
    assert sess.commodities_opens == 1
    assert stage.skipped == (
        {"artifact": "commodities-csv", "reason": "empty:no-activity"},
        {"artifact": "commodities-pdf", "reason": "empty:no-activity"},
    )
    assert stage.coverage["commodities-csv"]["exhausted"] is True
    assert stage.coverage["commodities-pdf"]["exhausted"] is True


@pytest.mark.parametrize(
    ("screen", "expected"),
    [
        ('@e1 [text] "Open with Statement Sink"\n@e2 [button] "Just once"\n@e3 [button] "Always"',
         ['text="Just once"']),
        ('@e1 [text] "Open with Viewer"\n@e2 [button] "Just once"\n@e3 [group] "Statement Sink"',
         ['text="Statement Sink"']),
        ('@e1 [text] "Open with Viewer"\n@e2 [button] "Just once"', []),
        ('@e1 [text] "Open with Statement Sink Plus"\n@e2 [button] "Just once"', []),
        ('@e1 [text] "Complete action using Viewer"\n@e2 [button] "Just once"\n@e3 [group] "Statement Sink"',
         ['text="Statement Sink"']),
        ('@e2 [button] "Just once"\n@e3 [group] "Statement Sink"', ['text="Statement Sink"']),
        ('@e1 [text] "Open with Save to Downloads"\n@e2 [button] "Just once"', []),
        (('@e1 [text] "Open with Viewer"\n@e3 [group] "Statement Sink"',
          '@e1 [text] "Open with Statement Sink"\n@e2 [button] "Just once"'),
         ['text="Statement Sink"', 'text="Just once"']),
    ],
    ids=["preferred-sink", "other-preferred", "missing-sink", "similar-name", "other-title", "missing-title", "generic-viewer", "confirmed-after-tap"],
)
def test_revolut_android_pdf_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, screen: str | tuple[str, str], expected: list[str],
) -> None:
    # Android VIEW can offer the previous handler in the title instead of a selectable row.
    taps: list[str] = []

    async def device(cmd: list[str], **kwargs: Any) -> tuple[int, str, str]:
        if cmd[0] == "adb":
            return 0, "mCurrentFocus=Window{abc u0 android/com.android.internal.app.ResolverActivity}", ""
        if cmd[1] == "snapshot":
            return 0, screen[int(bool(taps))] if isinstance(screen, tuple) else screen, ""
        assert cmd[1] == "click"
        taps.append(cmd[2])
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", device)
    session = _agent_device.AgentDeviceSession(session_id="test", serial="", download_dir=tmp_path)
    asyncio.run(revolut.RevolutProvider()._handle_sharesheet_if_present(session, max_polls=2))
    assert taps == expected


@pytest.mark.parametrize("case", [
    "concurrent", "ambiguous", "late", "wrong-month", "invalid", "replaced",
    "stale", "partial", "late-start", "missing", "unlabelled", "conflicting", "exact", "name-only",
])
def test_revolut_statement_sink_custody(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Real provider, Android collector and Stage with a synthetic phone at the command boundary."""
    import hashlib
    import shlex

    provider = revolut.RevolutProvider()
    target = provider.spec.target
    stage = api.Stage("revolut", tmp_path / "stage", spec=provider.spec)
    ui = _FakeAndroidSession(tmp_path, trigger_sharesheet=False)
    sink = "/sdcard/Download/StatementSink/"
    statement = sink + "100-trading-account-statement.pdf"
    other = "/sdcard/Download/Other.pdf"
    another = sink + "101-trading-account-statement.pdf"
    valid = make_pdf("Period 01 Nov 2026 - 30 Nov 2026")
    contents = {
        "wrong-month": make_pdf("Period 01 Oct 2026 - 31 Oct 2026"),
        "invalid": b"not a pdf",
        "stale": make_pdf("Period 01 Nov 2026 - 08 Nov 2026"),
        "partial": make_pdf("Period 01 Nov 2026 - 18 Nov 2026"),
        "late-start": make_pdf("Period 10 Nov 2026 - 30 Nov 2026"),
        "missing": make_pdf("Unrelated receipt"),
        "unlabelled": make_pdf("Transactions 01 Nov 2026 - 30 Nov 2026"),
        "conflicting": _make_text_pdf(["Period 01 Nov 2026 - 30 Nov 2026", "Period 01 Nov 2026 - 08 Nov 2026"]),
        "exact": _make_text_pdf(["Cover", "Period 09 Nov 2026 - 30 Nov 2026"]),
    }.get(case, valid)
    unrelated = make_pdf("Unrelated receipt")
    phone = {sink + "old.pdf": unrelated}
    removed: list[tuple[str, bool]] = []
    pulls: list[str] = []

    async def device(cmd: list[str], **kwargs: Any) -> tuple[int, str, str]:
        if cmd[0] == "agent-device":
            if cmd[1] == "snapshot":
                return 0, await ui.snapshot(), ""
            if cmd[1] == "click":
                await ui.tap(cmd[2])
                if ui.pkg == revolut.STATEMENT_SINK_PACKAGE:
                    phone[statement] = contents
                    if case == "concurrent":
                        phone[other] = unrelated
                    if case == "ambiguous":
                        phone[another] = unrelated
            return 0, "", ""
        if cmd[1] == "pull":
            pulls.append(cmd[2])
            Path(cmd[3]).write_bytes(phone[cmd[2]])
            if case == "late":
                phone[another] = unrelated
            if case == "replaced":
                phone[statement] = unrelated
            return 0, "", ""
        if cmd[2] == "dumpsys":
            return 0, f"mCurrentFocus=Window{{abc u0 {ui.pkg}/.Main}}", ""
        args = shlex.split(cmd[2])
        if "find" in args:
            folder = args[args.index("find") + 1]
            sep = "\0" if "-print0" in cmd[2] else "\n"
            return 0, sep.join(p for p in phone if p.startswith(folder + "/")), ""
        if args[0] == "stat":
            return 0, str(len(phone[args[4]])), ""
        if args[0] == "sha256sum":
            return 0, hashlib.sha256(phone[args[-1]]).hexdigest() + "  " + args[-1], ""
        if args[0] == "rm":
            removed.append((args[-1], any(a.valid and a.path.is_file() for a in stage.artifacts)))
            phone.pop(args[-1], None)
            return 0, "", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", device)
    session = _agent_device.AgentDeviceSession(
        session_id="test", serial="", download_dir=tmp_path / "dl", poll_interval=0.02,
        package=target.package, allowed_packages=frozenset(target.expected_packages),
    )
    name = "revolut--personal--rel-all--invest-statement_2026-11-09_to_2026-11-30.pdf"
    req = api.FetchRequest(
        date(2026, 11, 9), date(2026, 11, 30), artifacts=("invest-pdf",),
        existing_keys=(name,) if case == "name-only" else (),
    )
    asyncio.run(provider.fetch(session, req, stage))
    assert phone[sink + "old.pdf"] == unrelated
    if case in {"concurrent", "exact", "name-only"}:
        assert pulls == [statement]
        if case == "concurrent":
            assert phone[other] == unrelated
        assert removed == [(statement, True)]
        assert stage.artifacts[0].path.read_bytes() == contents
        assert stage.coverage["invest-pdf"]["verified_intervals"] == [["2026-11-09", "2026-11-30"]]
    else:
        assert not removed
        assert statement in phone
        if case == "replaced":
            assert phone[statement] == unrelated
        else:
            assert stage.errors and not stage.artifacts
            assert not stage.coverage["invest-pdf"]["exhausted"]
            assert not stage.coverage["invest-pdf"].get("verified_intervals")
        if case in {"ambiguous", "late"}:
            assert phone[another] == unrelated
        if case == "ambiguous":
            assert not pulls


@pytest.mark.parametrize("other", ["Save to Downloads", "Statement Sink Plus", "Viewer"])
def test_revolut_sharesheet_requires_statement_sink(tmp_path: Path, other: str) -> None:
    session = _FakeAndroidSession(tmp_path, sink_label=other)
    session.pkg = revolut.INTENT_RESOLVER_PACKAGE
    asyncio.run(revolut.RevolutProvider()._handle_sharesheet_if_present(session, max_polls=2))
    assert session.taps == []


@pytest.mark.parametrize("end", [8, 30])
def test_investment_pdf_reuse_requires_period_evidence(tmp_path: Path, end: int) -> None:
    provider = revolut.RevolutProvider()
    stage = api.Stage("revolut", tmp_path / "stage", spec=provider.spec, skip_existing=True)
    cached = stage.root / "revolut--personal--rel-all--invest-statement_2026-11-09_to_2026-11-30.pdf"
    data = make_pdf(f"Period 01 Nov 2026 - {end:02d} Nov 2026")
    # A previous version saved these bytes under the requested name with a matching receipt.
    src = tmp_path / "previous.pdf"
    src.write_bytes(data)
    previous = api.Stage("revolut", stage.root, spec=provider.spec)
    previous.add(
        src, filename=cached.name, artifact_id="invest-pdf", kind="invest-statement",
        period="2026-11-09_to_2026-11-30", scope="one",
        meta={"hub": "General Investment", "rel": "all", "owner": "personal", "scope": "one"},
    )
    session = _FakeAndroidSession(tmp_path)
    req = api.FetchRequest(date(2026, 11, 9), date(2026, 11, 30), artifacts=("invest-pdf",), skip_existing=True)
    asyncio.run(provider.fetch(session, req, stage))
    assert cached.read_bytes() == data
    assert session.dl_seq == 0
    if end == 8:
        assert stage.errors and not stage.artifacts
        assert not stage.coverage["invest-pdf"]["exhausted"]
        assert not stage.coverage["invest-pdf"].get("verified_intervals")
    else:
        assert stage.artifacts[0].path == cached
        assert stage.coverage["invest-pdf"]["exhausted"]
