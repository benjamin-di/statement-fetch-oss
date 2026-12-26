"""Tests for async Deutsche Bank provider (CSV/PDF, auto-widen, skip-existing, card_csv, Postfach PDFs, accounts)."""
from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from statement_fetch import api
from statement_fetch.api import AccountsRequest, FetchRequest, Stage
from statement_fetch.providers import deutsche_bank as db
from statement_fetch.providers.deutsche_bank import DeutscheBankProvider

_SAMPLE_DB_CSV = (
    "Umsätze\r\n"
    "Konto;Filial-/Kontonummer;IBAN;Währung\r\n"
    "AktivKonto;100 1234567 00;DE00100000000123456700;EUR\r\n"
    "\r\n"
    "Buchungstag;Wert;Umsatzart;Begünstigter / Auftraggeber;Verwendungszweck;IBAN / Kontonummer;BIC;Kundenreferenz;"
    "Mandatsreferenz;Gläubiger ID;Fremde Gebühren;Betrag;Abweichender Empfänger;Anzahl der Aufträge;"
    "Anzahl der Schecks;Soll;Haben;Währung\r\n"
    "18.11.2026;18.11.2026;SEPA-Überweisung;Example Employer;Salary;;;;;;;;;;;;2500,00;EUR\r\n"
    "Kontostand;;;;5000,00;EUR\r\n"
).encode("utf-8-sig")

_EMPTY_DB_CSV = (
    "Umsätze\r\n"
    "Konto;Filial-/Kontonummer;IBAN;Währung\r\n"
    "AktivKonto;100 1234567 00;DE00100000000123456700;EUR\r\n"
    "\r\n"
    "Buchungstag;Wert;Umsatzart;Begünstigter / Auftraggeber;Verwendungszweck;IBAN / Kontonummer;BIC;Kundenreferenz;"
    "Mandatsreferenz;Gläubiger ID;Fremde Gebühren;Betrag;Abweichender Empfänger;Anzahl der Aufträge;"
    "Anzahl der Schecks;Soll;Haben;Währung\r\n"
    "Kontostand;;;;5000,00;EUR\r\n"
).encode("utf-8-sig")

_CARD_CSV_BYTES = (
    "Umsätze\r\n"
    "Konto;Filial-/Kontonummer;IBAN;Währung\r\n"
    "Deutsche Bank Card Virtual;100 1234567 00;;EUR\r\n"
    "\r\n"
    "Buchungstag;Wert;Umsatzart;Begünstigter / Auftraggeber;Verwendungszweck;IBAN / Kontonummer;BIC;Kundenreferenz;"
    "Mandatsreferenz;Gläubiger ID;Fremde Gebühren;Betrag;Abweichender Empfänger;Anzahl der Aufträge;"
    "Anzahl der Schecks;Soll;Haben;Währung\r\n"
    "18.11.2026;18.11.2026;Kartenzahlung;Merchant Example;Card Purchase;;;;;;;;;;;-29,99;;EUR\r\n"
).encode("utf-8-sig")


class _FakeDBKeyboard:
    def __init__(self, pg: _FakeDBPage) -> None:
        self._pg = pg

    async def press(self, key: str) -> None:
        self._pg.keys.append(key)

    async def type(self, text: str) -> None:
        pass


class _FakeDBLocator:
    def __init__(self, pg: _FakeDBPage, selector: str, idx: int = 0) -> None:
        self._pg = pg
        self._sel = selector
        self._idx = idx

    def first(self):
        return _FakeDBLocator(self._pg, self._sel, 0)

    def nth(self, idx: int):
        return _FakeDBLocator(self._pg, self._sel, idx)

    async def count(self) -> int:
        if "metaNavBarMenuLogout" in self._sel:
            return 1
        if "modalCloseButton" in self._sel or "closeButton" in self._sel or "load-more" in self._sel:
            return 0
        return 1

    async def click(self, *, timeout_ms: int = 10_000, force: bool = False) -> None:
        self._pg.clicks.append((self._sel, self._idx))
        if "metaNavBarMenuMessagesMetaItem" in self._sel:
            self._pg._hash = "#/messages/postbox/dashboard/pb-1"
        elif self._sel == "cirrus-file-row":
            self._pg.last_postbox_row = self._idx
        elif "metaNavBarMenuLogout" in self._sel:
            self._pg.logged_off = True

    async def fill(self, value: str, *, timeout_ms: int = 10_000) -> None:
        self._pg.fills.append((self._sel, value))
        if "dateRangeStart" in self._sel:
            self._pg.last_start_de = value
        elif "dateRangeEnd" in self._sel:
            self._pg.last_end_de = value


class _FakeDBPage:
    def __init__(
        self,
        tmp_dir: Path,
        *,
        accounts: list[dict[str, Any]] | None = None,
        cards: list[dict[str, Any]] | None = None,
        postbox_rows: list[dict[str, Any]] | None = None,
        empty_first_csv: bool = False,
    ) -> None:
        self._tmp_dir = tmp_dir
        self._url = "https://meine.deutsche-bank.de/#/banking/financial-overview"
        self._hash = "#/banking/financial-overview"
        self._accounts = accounts if accounts is not None else [
            {
                "index": 0,
                "accountHash": "hash-aktiv",
                "productName": "AktivKonto",
                "rel": "123456700",
                "currency": "EUR",
                "isZeroBalance": False,
            }
        ]
        self._cards = cards if cards is not None else [
            {
                "index": 0,
                "cardHash": "hash-card-virtual",
                "productName": "Deutsche Bank Card Virtual",
                "rel": "8842",
                "currency": "EUR",
            }
        ]
        self._postbox_rows = postbox_rows if postbox_rows is not None else []
        self._empty_first_csv = empty_first_csv
        self._csv_downloads = 0
        self._dl_seq = 0
        self.keyboard = _FakeDBKeyboard(self)
        self.clicks: list[tuple[str, int]] = []
        self.fills: list[tuple[str, str]] = []
        self.keys: list[str] = []
        self.exported_hashes: list[str] = []
        self.downloaded_postbox_rows: list[int] = []
        self.last_postbox_row: int = -1
        self.last_start_de: str = ""
        self.last_end_de: str = ""
        self.logged_off = False

    async def url(self) -> str:
        return self._url

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> None:
        self._url = url

    async def wait_for_selector(self, selector: str, *, timeout_ms: int = 15_000) -> None:
        pass

    async def sleep(self, seconds: float) -> None:
        pass

    def locator(self, selector: str):
        return _FakeDBLocator(self, selector)

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        if "location.hash || ''" in expression:
            return self._hash
        if "location.hash = h" in expression and isinstance(arg, str):
            self._hash = arg
            return None
        if "location.hash = '#/banking/financial-overview'" in expression:
            self._hash = "#/banking/financial-overview"
            return None
        if "location.hash = '#/logout;reason=manual'" in expression:
            self._hash = "#/logout;reason=manual"
            self.logged_off = True
            return None
        if "credit-card-item" in expression and "productListRow-" in expression:
            return {"accounts": self._accounts, "cards": self._cards}
        if "cirrus-file-row" in expression:
            return self._postbox_rows
        return None

    async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
        self._dl_seq += 1
        sel = getattr(trigger, "selector", "")
        if "cirrus-pdf-viewer" in sel:
            idx = self.last_postbox_row
            self.downloaded_postbox_rows.append(idx)
            p = self._tmp_dir / f"postbox_doc_{idx}_{self._dl_seq}.pdf"
            p.write_bytes(b"%PDF-1.4 synthetic postbox")
            return p

        # Extract active hash from self._hash
        if "/turnovers/" in self._hash:
            h_part = self._hash.split("/turnovers/", 1)[1].split("?", 1)[0]
            self.exported_hashes.append(h_part)
        if ".pdf" in suffixes:
            p = self._tmp_dir / f"Kontoumsaetze_100_1234567_00_{self._dl_seq}.pdf"
            p.write_bytes(b"%PDF-1.4 synthetic db turnovers")
            return p

        self._csv_downloads += 1
        if "hash-card-virtual" in self._hash:
            p = self._tmp_dir / f"Kartenumsaetze_8842_{self._dl_seq}.csv"
            p.write_bytes(_CARD_CSV_BYTES)
            return p
        p = self._tmp_dir / f"Kontoumsaetze_100_1234567_00_{self._dl_seq}.csv"
        if self._empty_first_csv and self._csv_downloads == 1:
            p.write_bytes(_EMPTY_DB_CSV)
        else:
            p.write_bytes(_SAMPLE_DB_CSV)
        return p


class _FakeHost:
    name = "playwright"
    target_kind = "web"
    downloads_mode = "native"

    def __init__(self, pg: _FakeDBPage) -> None:
        self._pg = pg
        self.closed = False

    async def open(self, target):
        return self._pg

    async def close(self) -> None:
        self.closed = True


def test_deutsche_bank_artifact_resolution_and_defaults():
    expected_defaults = (
        "csv",
        "postbox_kontoauszug",
        "postbox_kontoabrechnung",
        "postbox_kontostandsmitteilung",
        "postbox_depot_reports",
        "postbox_tax_documents",
    )
    assert db.DEFAULT_DB_ARTIFACTS == expected_defaults
    assert db.resolve_db_artifacts("") == expected_defaults
    assert db.resolve_db_artifacts("csv,pdf", skip_estatement=True) == ("csv",)
    assert db.resolve_db_artifacts("cards") == ("card_csv",)
    assert db.resolve_db_artifacts("tax") == ("postbox_tax_documents",)
    assert db.resolve_db_artifacts("postbox") == db.POSTBOX_ARTIFACTS
    assert len(db.POSTBOX_ARTIFACTS) == 7
    assert db.resolve_db_artifacts("all") == db.DB_ARTIFACTS
    assert db.resolve_db_artifacts("card_csv,postbox_kontoauszug,postbox_tax_documents") == (
        "card_csv",
        "postbox_kontoauszug",
        "postbox_tax_documents",
    )
    with pytest.raises(ValueError):
        db.resolve_db_artifacts("nonexistent_artifact")


def test_deutsche_bank_accounts_discovery(tmp_path: Path):
    fake_pg = _FakeDBPage(tmp_path)
    accts = asyncio.run(DeutscheBankProvider().accounts(fake_pg, AccountsRequest()))
    assert len(accts) == 2
    assert accts[0].id == "123456700"
    assert accts[0].kind == "current"
    assert accts[0].currency == "EUR"
    assert accts[1].id == "8842"
    assert accts[1].kind == "credit-card"


def test_deutsche_bank_csv_auto_widen_and_skip_existing(tmp_path: Path):
    dl_dir = tmp_path / "dl"
    out_dir = tmp_path / "out"
    dl_dir.mkdir()

    fake_pg = _FakeDBPage(dl_dir, empty_first_csv=True)
    host = _FakeHost(fake_pg)
    res = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            host,
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=False,
                artifacts=("csv",),
            ),
            stage_dir=out_dir,
        )
    )
    assert res.ok is True
    assert res.status == "ok"
    assert fake_pg.logged_off is True
    assert host.closed is True
    # First CSV had 0 rows, so auto_widen stepped back 3 months (2026-08-01..2026-11-30).
    assert [a.name for a in res.artifacts] == [
        "deutsche-bank-de-123456700-aktivkonto-eur_2026-08-01_to_2026-11-30.csv"
    ]
    assert fake_pg._csv_downloads == 2

    # Second run with skip_existing=True reuses the existing valid file without re-downloading.
    fake_pg2 = _FakeDBPage(dl_dir)
    res2 = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(fake_pg2),
            FetchRequest(
                period_start=date(2026, 8, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("csv",),
                skip_existing=True,
            ),
            stage_dir=out_dir,
        )
    )
    assert res2.ok is True
    assert fake_pg2._csv_downloads == 0
    assert [a.name for a in res2.artifacts] == [
        "deutsche-bank-de-123456700-aktivkonto-eur_2026-08-01_to_2026-11-30.csv"
    ]


def test_deutsche_bank_card_csv_and_postbox_fetch(tmp_path: Path):
    dl_dir = tmp_path / "dl"
    out_dir = tmp_path / "out"
    dl_dir.mkdir()

    fake_pg = _FakeDBPage(
        dl_dir,
        postbox_rows=[
            {
                "index": 0,
                "name": "Kontoauszug",
                "date": "30.11.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
            {
                "index": 1,
                "name": "Erträgnisaufstellung 2025",
                "date": "15.03.2026",
                "account": "100 1234567 01 EUR",
                "category": "Steuerdokument",
                "rel": "123456700",
            },
            {
                "index": 2,
                "name": "Anlage zum Kontoauszug",
                "date": "30.11.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
        ],
    )
    res = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(fake_pg),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=False,
                artifacts=("card_csv", "postbox_kontoauszug", "postbox_tax_documents"),
            ),
            stage_dir=out_dir,
        )
    )
    assert res.ok is True
    assert res.status == "ok"
    assert fake_pg.exported_hashes == ["hash-card-virtual"]
    # Row 0 (in-range Kontoauszug) + Row 1 (latest available tax doc via auto_widen); Row 2 (notice) skipped.
    assert fake_pg.downloaded_postbox_rows == [0, 1]

    names = sorted(a.name for a in res.artifacts)
    assert names == [
        "deutsche-bank--rel-123456700--postbox-kontoauszug_2026-11-30.pdf",
        "deutsche-bank--rel-123456701--postbox-tax_2026-03-15.pdf",
        "deutsche-bank--rel-8842--card-turnovers_2026-11-01_to_2026-11-30.csv",
    ]

    by_name = {a.name: a for a in res.artifacts}
    card_art = by_name["deutsche-bank--rel-8842--card-turnovers_2026-11-01_to_2026-11-30.csv"]
    assert card_art.provider == "deutsche-bank"
    assert card_art.meta.get("rel") == "8842"
    assert card_art.kind == "card-turnovers"
    assert card_art.path.suffix == ".csv"
    assert card_art.period == "2026-11-01_to_2026-11-30"

    kz_art = by_name["deutsche-bank--rel-123456700--postbox-kontoauszug_2026-11-30.pdf"]
    assert kz_art.provider == "deutsche-bank"
    assert kz_art.meta.get("rel") == "123456700"
    assert kz_art.kind == "postbox-kontoauszug"
    assert kz_art.path.suffix == ".pdf"
    assert kz_art.period == "2026-11-30"

    tax_art = by_name["deutsche-bank--rel-123456701--postbox-tax_2026-03-15.pdf"]
    assert tax_art.provider == "deutsche-bank"
    assert tax_art.meta.get("rel") == "123456701"
    assert tax_art.kind == "postbox-tax"
    assert tax_art.path.suffix == ".pdf"
    assert tax_art.period == "2026-03-15"


def test_deutsche_bank_deduplicates_clamped_180d_starts_and_collision_suffix(tmp_path: Path):
    """Widen offsets that clamp to the same 180d start date must only attempt once, and collision -2 goes before _{period}."""
    prov = DeutscheBankProvider()
    seen_starts: list[str] = []

    class _Kb:
        async def press(self, _k: str) -> None:
            pass

    class _Loc:
        def __init__(self, sel: str):
            self._sel = sel
        def first(self):
            return self
        async def count(self) -> int:
            return 0 if "modal" in self._sel else 1
        async def click(self, **kw) -> None:
            pass
        async def fill(self, val: str, **kw) -> None:
            if "dateRangeStart" in self._sel:
                seen_starts.append(val)

    class _StubPage:
        keyboard = _Kb()
        def locator(self, sel: str):
            return _Loc(sel)
        async def evaluate(self, expr: str, arg: Any = None, **kw):
            return ""
        async def wait_for_selector(self, *a, **kw):
            pass
        async def sleep(self, s: float):
            pass
        async def download(self, trigger: Any, *, suffixes=(), timeout_s=30.0) -> Path:
            p = tmp_path / f"Kontoumsaetze_100_1234567_00_{len(seen_starts)}.csv"
            p.write_text("Umsätze\nBuchungstag;Wert;Verwendungszweck;Betrag\n", encoding="utf-8")
            return p

    stage = Stage("deutsche-bank", stage_dir=tmp_path / "stage_db", spec=prov.spec)
    used_names: set[str] = {"deutsche-bank-de-123456700-aktivkonto-eur_2026-06-03_to_2026-11-30.csv"}
    asyncio.run(
        prov._export_turnovers_for_item(
            _StubPage(),  # type: ignore[arg-type]
            stage,
            item_hash="h1",
            product_name="AktivKonto",
            currency="EUR",
            rel="123456700",
            artifact_id="csv",
            export_kind="csv",
            start_date=date(2025, 1, 1),
            end_date=date(2026, 11, 30),
            offsets=(0, 3, 6, 12),
            use_card_naming=False,
            skip_existing=False,
            used_names=used_names,
        )
    )
    # All 4 offsets clamp to 2026-06-03, so only 1 export attempt should occur
    assert seen_starts == ["03.06.2026"]
    assert len(stage.artifacts) == 1
    assert stage.artifacts[0].name == "deutsche-bank-de-123456700-aktivkonto-eur-2_2026-06-03_to_2026-11-30.csv"


def test_deutsche_bank_postbox_expand_waits_for_slow_load_more_pagination(tmp_path: Path):
    """_list_postbox_rows must click load-more and poll until delayed XHR appends older rows."""
    assert 'data-test="load-more"' in db._DB_EXPAND_POSTBOX_EXPR
    assert "anzeigen" in db._DB_EXPAND_POSTBOX_EXPR

    page1_rows = [
        {
            "index": 0,
            "name": "Kontoabrechnung",
            "date": "30.09.2026",
            "account": "100 1234567 00 EUR",
            "category": "Konto",
            "rel": "123456700",
        },
        {
            "index": 1,
            "name": "Kontoabrechnung",
            "date": "31.10.2025",
            "account": "100 1234567 00 EUR",
            "category": "Konto",
            "rel": "123456700",
        },
    ]
    page2_rows = [
        *page1_rows,
        {
            "index": 2,
            "name": "Kontoabrechnung",
            "date": "31.12.2024",
            "account": "100 1234567 00 EUR",
            "category": "Konto",
            "rel": "123456700",
        },
        {
            "index": 3,
            "name": "Kontoabrechnung",
            "date": "30.11.2023",
            "account": "100 1234567 00 EUR",
            "category": "Konto",
            "rel": "123456700",
        },
    ]

    class _DelayedPostboxPage(_FakeDBPage):
        def __init__(self) -> None:
            super().__init__(tmp_path, postbox_rows=list(page1_rows))
            self.expand_calls = 0
            self.poll_ticks = 0
            self._pending_ticks = 0

        async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
            if expression == db._DB_EXPAND_POSTBOX_EXPR:
                self.expand_calls += 1
                self._pending_ticks = 6  # Simulate ~1.5s XHR before rows appear
                return True
            if expression == db._DB_POSTBOX_ROW_COUNT_EXPR:
                self.poll_ticks += 1
                if self._pending_ticks > 0:
                    self._pending_ticks -= 1
                    if self._pending_ticks == 0:
                        self._postbox_rows = list(page2_rows)
                return len(self._postbox_rows)
            return await super().evaluate(expression, arg, timeout_s=timeout_s)

    fake_pg = _DelayedPostboxPage()
    out_dir = tmp_path / "out"
    res = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(fake_pg),
            FetchRequest(
                period_start=date(2023, 12, 9),
                period_end=date(2026, 12, 8),
                explicit_range=True,
                artifacts=("postbox_kontoabrechnung",),
            ),
            stage_dir=out_dir,
        )
    )
    assert fake_pg.expand_calls == 1
    assert fake_pg.poll_ticks == 6
    assert res.ok is True
    assert res.status == "ok"
    assert res.coverage["postbox_kontoabrechnung"]["exhausted"] is True
    assert res.coverage["postbox_kontoabrechnung"].get("truncated_reason") in (None, "")
    # Rows 0, 1, 2 are within 2023-12-09..2026-12-08; row 3 (2023-11-30) is older so stops pagination.
    assert fake_pg.downloaded_postbox_rows == [0, 1, 2]


def test_deutsche_bank_postbox_emits_currency_canonical_product_and_depot_reports_not_archive(tmp_path: Path):
    """Multi-currency 01 Postbox rows emit currency + canonical product='depot' and currency-suffixed filenames."""
    depot_spec = next(a for a in DeutscheBankProvider.spec.artifacts if a.id == "postbox_depot_reports")
    assert depot_spec.default is True
    assert depot_spec.archive is True

    dl_dir = tmp_path / "dl"
    out_dir = tmp_path / "out"
    dl_dir.mkdir()

    fake_pg = _FakeDBPage(
        dl_dir,
        postbox_rows=[
            {
                "index": 0,
                "name": "Kontoabrechnung",
                "date": "30.09.2026",
                "account": "100 1234567 01 EUR",
                "category": "Konto",
                "rel": "123456701",
            },
            {
                "index": 1,
                "name": "Kontoabrechnung",
                "date": "30.09.2026",
                "account": "100 1234567 01 USD",
                "category": "Konto",
                "rel": "123456701",
            },
            {
                "index": 2,
                "name": "Kontoabrechnung",
                "date": "30.09.2026",
                "account": "100 1234567 01 GBP",
                "category": "Konto",
                "rel": "123456701",
            },
            {
                "index": 3,
                "name": "Kontoabrechnung",
                "date": "30.09.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
            {
                "index": 4,
                "name": "Jahresdepotauszug",
                "date": "31.12.2025",
                "account": "100 1234567 01",
                "category": "Depot",
                "rel": "123456701",
            },
        ],
    )
    res = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(fake_pg),
            FetchRequest(
                period_start=date(2025, 12, 31),
                period_end=date(2026, 12, 8),
                explicit_range=True,
                artifacts=("csv", "postbox_kontoabrechnung", "postbox_depot_reports"),
            ),
            stage_dir=out_dir,
        )
    )
    assert res.ok is True
    by_name = {a.name: a for a in res.artifacts}
    assert "deutsche-bank--rel-123456701--postbox-kontoabrechnung-eur_2026-09-30.pdf" in by_name
    assert "deutsche-bank--rel-123456701--postbox-kontoabrechnung-usd_2026-09-30.pdf" in by_name
    assert "deutsche-bank--rel-123456701--postbox-kontoabrechnung-gbp_2026-09-30.pdf" in by_name
    assert "deutsche-bank--rel-123456700--postbox-kontoabrechnung_2026-09-30.pdf" in by_name
    assert "deutsche-bank--rel-123456701--postbox-depot-report_2025-12-31.pdf" in by_name

    usd_art = by_name["deutsche-bank--rel-123456701--postbox-kontoabrechnung-usd_2026-09-30.pdf"]
    assert usd_art.currency == "USD"
    assert usd_art.scope == "one"
    assert usd_art.meta["product"] == "depot"
    assert usd_art.meta["currency"] == "USD"

    curr_art = by_name["deutsche-bank--rel-123456700--postbox-kontoabrechnung_2026-09-30.pdf"]
    assert curr_art.currency == "EUR"
    assert curr_art.meta["product"] == "current"

    depot_art = by_name["deutsche-bank--rel-123456701--postbox-depot-report_2025-12-31.pdf"]
    assert depot_art.scope == "account"
    assert depot_art.meta["product"] == "depot"

    csv_art = next(a for a in res.artifacts if a.artifact_id == "csv")
    assert csv_art.meta["product"] == "current"


def test_deutsche_bank_postbox_exhausted_archive_newer_than_start_date(tmp_path: Path):
    """When load-more appends the final page and disappears, oldest_visible_date > start_date is not truncated."""
    page1_rows = [
        {
            "index": 0,
            "name": "Kontoabrechnung",
            "date": "30.09.2026",
            "account": "100 1234567 00 EUR",
            "category": "Konto",
            "rel": "123456700",
        },
    ]
    page2_rows = [
        *page1_rows,
        {
            "index": 1,
            "name": "Kontoabrechnung",
            "date": "30.06.2024",
            "account": "100 1234567 00 EUR",
            "category": "Konto",
            "rel": "123456700",
        },
    ]

    class _ExhaustedArchivePage(_FakeDBPage):
        def __init__(self) -> None:
            super().__init__(tmp_path, postbox_rows=list(page1_rows))
            self._expanded = False

        async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
            if expression == db._DB_EXPAND_POSTBOX_EXPR:
                if not self._expanded:
                    self._expanded = True
                    self._postbox_rows = list(page2_rows)
                    return True
                return False  # load-more disappeared: archive genuinely ended
            if expression == db._DB_POSTBOX_ROW_COUNT_EXPR:
                return len(self._postbox_rows)
            return await super().evaluate(expression, arg, timeout_s=timeout_s)

    fake_pg = _ExhaustedArchivePage()
    res = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(fake_pg),
            FetchRequest(
                period_start=date(2023, 12, 9),
                period_end=date(2026, 12, 8),
                explicit_range=True,
                artifacts=("postbox_kontoabrechnung",),
            ),
            stage_dir=tmp_path / "out",
        )
    )
    assert res.ok is True
    assert res.status == "ok"
    assert res.coverage["postbox_kontoabrechnung"]["exhausted"] is True
    assert res.coverage["postbox_kontoabrechnung"].get("truncated_reason") in (None, "")
    assert fake_pg.downloaded_postbox_rows == [0, 1]


def _make_synthetic_db_csv(acct_branch: str, iban: str, *, empty: bool = False) -> bytes:
    tx_row = (
        ""
        if empty
        else "18.11.2026;18.11.2026;SEPA-Überweisung;Synthetic Counterparty;Payment;;;;;;;;;;;;100,00;EUR\r\n"
    )
    return (
        "Umsätze\r\n"
        "Konto;Filial-/Kontonummer;IBAN;Währung\r\n"
        f"AktivKonto;{acct_branch};{iban};EUR\r\n"
        "\r\n"
        "Buchungstag;Wert;Umsatzart;Begünstigter / Auftraggeber;Verwendungszweck;IBAN / Kontonummer;BIC;Kundenreferenz;"
        "Mandatsreferenz;Gläubiger ID;Fremde Gebühren;Betrag;Abweichender Empfänger;Anzahl der Aufträge;"
        "Anzahl der Schecks;Soll;Haben;Währung\r\n"
        f"{tx_row}"
        "Kontostand;;;;1000,00;EUR\r\n"
    ).encode("utf-8-sig")


def test_deutsche_bank_rejects_wrong_account_turnover_csv_and_pdf_with_decorators(tmp_path: Path):
    """Contradictory turnover CSV/PDF accounts (via decorated filename or CSV preamble) must be rejected."""
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    accounts = [
        {
            "index": 0,
            "accountHash": "hash-555123400",
            "productName": "AktivKonto",
            "rel": "555123400",
            "currency": "EUR",
            "isZeroBalance": False,
        }
    ]

    class _WrongTurnoverPage(_FakeDBPage):
        def __init__(self, csv_fname: str, csv_bytes: bytes, pdf_fname: str) -> None:
            super().__init__(dl_dir, accounts=accounts)
            self._csv_fname = csv_fname
            self._csv_bytes = csv_bytes
            self._pdf_fname = pdf_fname

        async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
            if ".pdf" in suffixes:
                p = self._tmp_dir / self._pdf_fname
                p.write_bytes(b"%PDF-1.4 synthetic wrong account turnover pdf")
                return p
            p = self._tmp_dir / self._csv_fname
            p.write_bytes(self._csv_bytes)
            return p

    # 1. Wrong account in decorated CSV filename (host sequence prefix + browser duplicate suffix).
    res_csv_fn = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(
                _WrongTurnoverPage(
                    "001-Kontoumsaetze_100_9998888_00_20261130 (1).csv",
                    _make_synthetic_db_csv("100 9998888 00", "DE00100000000999888800"),
                    "unused.pdf",
                )
            ),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("csv",),
            ),
            stage_dir=tmp_path / "out_csv_fn",
        )
    )
    assert res_csv_fn.ok is False
    assert res_csv_fn.status == "error"
    assert res_csv_fn.artifacts == ()
    assert res_csv_fn.coverage["csv"]["exhausted"] is False
    assert res_csv_fn.errors
    joined_fn = " ".join(res_csv_fn.errors)
    assert "9998888" not in joined_fn
    assert "5551234" not in joined_fn
    assert "Kontoumsaetze" not in joined_fn

    # 2. Generic filename, wrong account in CSV preamble.
    res_csv_body = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(
                _WrongTurnoverPage(
                    "002-export (1).csv",
                    _make_synthetic_db_csv("100 9998888 00", "DE00100000000999888800"),
                    "unused.pdf",
                )
            ),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("csv",),
            ),
            stage_dir=tmp_path / "out_csv_body",
        )
    )
    assert res_csv_body.ok is False
    assert res_csv_body.status == "error"
    assert res_csv_body.artifacts == ()
    assert res_csv_body.coverage["csv"]["exhausted"] is False
    assert res_csv_body.errors
    assert "9998888" not in " ".join(res_csv_body.errors)

    # 3. Wrong sub-account (01 vs 00) in decorated turnover PDF filename.
    res_pdf = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(
                _WrongTurnoverPage(
                    "unused.csv",
                    b"",
                    "003-Kontoumsaetze_100_5551234_01_20261130 (2).pdf",
                )
            ),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("pdf",),
            ),
            stage_dir=tmp_path / "out_pdf",
        )
    )
    assert res_pdf.ok is False
    assert res_pdf.status == "error"
    assert res_pdf.artifacts == ()
    assert res_pdf.coverage["pdf"]["exhausted"] is False
    assert res_pdf.errors
    assert "5551234" not in " ".join(res_pdf.errors)


def test_deutsche_bank_positive_leading_zeros_decorators_and_card_behavior(tmp_path: Path):
    """Leading zeros and filename decorators normalize cleanly; card_csv preserves linked-account behavior."""
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    accounts = [
        {
            "index": 0,
            "accountHash": "hash-555123400",
            "productName": "AktivKonto",
            "rel": "00555123400",
            "currency": "EUR",
            "isZeroBalance": False,
        }
    ]
    cards = [
        {
            "index": 0,
            "cardHash": "hash-card-7741",
            "productName": "Deutsche Bank Card Virtual",
            "rel": "7741",
            "currency": "EUR",
        }
    ]

    class _LeadingZeroAndCardPage(_FakeDBPage):
        def __init__(self) -> None:
            super().__init__(dl_dir, accounts=accounts, cards=cards)

        async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
            if ".pdf" in suffixes:
                p = self._tmp_dir / "002-Kontoumsaetze_100_005551234_00_20261130 (2).pdf"
                p.write_bytes(b"%PDF-1.4 synthetic matching turnover pdf")
                return p
            if "hash-card-7741" in self._hash:
                p = self._tmp_dir / "003-Kartenumsaetze_7741_1 (1).csv"
                p.write_bytes(_CARD_CSV_BYTES)
                return p
            p = self._tmp_dir / "001-Kontoumsaetze_100_005551234_00_20261130 (1).csv"
            p.write_bytes(_make_synthetic_db_csv("100 005551234 00", "DE00100000000555123400"))
            return p

    res = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(_LeadingZeroAndCardPage()),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("csv", "pdf", "card_csv"),
            ),
            stage_dir=tmp_path / "out",
        )
    )
    assert res.ok is True
    assert res.status == "ok"
    assert sorted(a.name for a in res.artifacts) == [
        "deutsche-bank--rel-7741--card-turnovers_2026-11-01_to_2026-11-30.csv",
        "deutsche-bank-de-555123400-aktivkonto-eur_2026-11-01_to_2026-11-30.csv",
        "deutsche-bank-de-555123400-aktivkonto-eur_2026-11-01_to_2026-11-30.pdf",
    ]
    assert res.coverage["csv"]["exhausted"] is True
    assert res.coverage["pdf"]["exhausted"] is True
    assert res.coverage["card_csv"]["exhausted"] is True

    retry = asyncio.run(api.run_async_fetch(
        DeutscheBankProvider(), _FakeHost(_LeadingZeroAndCardPage()),
        FetchRequest(
            date(2026, 11, 1), date(2026, 11, 30), explicit_range=True,
            artifacts=("csv", "pdf", "card_csv"), skip_existing=True,
        ),
        stage_dir=tmp_path / "out",
    ))
    assert retry.ok and {a.name for a in retry.artifacts} == {a.name for a in res.artifacts}


def test_deutsche_bank_mixed_accounts_and_widening_retry_behavior(tmp_path: Path):
    """Valid sibling accounts are retained on mismatch; widening retries still reject wrong-account exports."""
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()

    # 1. Mixed accounts: Account 1 succeeds, Account 2 receives Account 1's CSV -> partial, Account 1 retained.
    mixed_accounts = [
        {
            "index": 0,
            "accountHash": "hash-555123400",
            "productName": "AktivKonto",
            "rel": "555123400",
            "currency": "EUR",
            "isZeroBalance": False,
        },
        {
            "index": 1,
            "accountHash": "hash-666234500",
            "productName": "MaxBlue",
            "rel": "666234500",
            "currency": "EUR",
            "isZeroBalance": False,
        },
    ]

    class _MixedAccountsPage(_FakeDBPage):
        def __init__(self) -> None:
            super().__init__(dl_dir, accounts=mixed_accounts)

        async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
            self._dl_seq += 1
            # Both accounts return 555123400's CSV (stale export for Account 2).
            p = self._tmp_dir / f"{self._dl_seq:03d}-Kontoumsaetze_100_5551234_00_20261130 ({self._dl_seq}).csv"
            p.write_bytes(_make_synthetic_db_csv("100 5551234 00", "DE00100000000555123400"))
            return p

    res_mixed = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(_MixedAccountsPage()),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("csv",),
            ),
            stage_dir=tmp_path / "out_mixed",
        )
    )
    assert res_mixed.ok is False
    assert res_mixed.status == "partial"
    assert [a.name for a in res_mixed.artifacts] == [
        "deutsche-bank-de-555123400-aktivkonto-eur_2026-11-01_to_2026-11-30.csv"
    ]
    assert res_mixed.coverage["csv"]["exhausted"] is False
    assert res_mixed.coverage["csv"]["covered_from"] == ""
    assert res_mixed.coverage["csv"]["covered_to"] == ""
    assert res_mixed.errors
    assert "6662345" not in " ".join(res_mixed.errors)
    assert "5551234" not in " ".join(res_mixed.errors)

    # 2. Widening retry: step 0 empty CSV for right account widens to step 1, which returns wrong account -> rejected.
    class _WidenThenWrongPage(_FakeDBPage):
        def __init__(self) -> None:
            super().__init__(dl_dir, accounts=[mixed_accounts[0]])
            self.calls = 0

        async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
            self.calls += 1
            if self.calls == 1:
                p = self._tmp_dir / "001-Kontoumsaetze_100_5551234_00_20261130.csv"
                p.write_bytes(_make_synthetic_db_csv("100 5551234 00", "DE00100000000555123400", empty=True))
                return p
            p = self._tmp_dir / "002-Kontoumsaetze_100_9998888_00_20261130 (1).csv"
            p.write_bytes(_make_synthetic_db_csv("100 9998888 00", "DE00100000000999888800"))
            return p

    widen_pg = _WidenThenWrongPage()
    res_widen = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(widen_pg),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=False,
                artifacts=("csv",),
            ),
            stage_dir=tmp_path / "out_widen",
        )
    )
    assert widen_pg.calls == 2
    assert res_widen.ok is False
    assert res_widen.status == "error"
    assert res_widen.artifacts == ()
    assert res_widen.coverage["csv"]["exhausted"] is False
    assert res_widen.errors
    assert "9998888" not in " ".join(res_widen.errors)


def test_db_counterparty_iban_is_not_an_account_header():
    from statement_fetch.providers.deutsche_bank import _extract_rels_from_db_csv_bytes

    assert not _extract_rels_from_db_csv_bytes(
        b"Date;Payee;IBAN\n2026-10-15;Synthetic;DE00100000000987654300\n"
    )
    assert _extract_rels_from_db_csv_bytes(
        b'Konto;"Filial-/Kontonummer";"IBAN"\nExample;"100 1234567 00";"DE00100000000987654300"\n'
    ) == {"123456700", "987654300"}


@pytest.mark.parametrize("rel", ["", "555123400"])
def test_db_repeat_with_identity_or_currency_resolved_from_csv(tmp_path: Path, rel: str):
    accounts = [{
        "index": 0, "accountHash": "synthetic", "productName": "AktivKonto",
        "rel": rel, "currency": "CHF", "isZeroBalance": False,
    }]
    content = _make_synthetic_db_csv("100 5551234 00", "DE00100000000555123400")

    class Page(_FakeDBPage):
        async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
            p = tmp_path / "001-Kontoumsaetze_100_5551234_00_20261130.csv"
            p.write_bytes(content)
            return p

    def fetch():
        return asyncio.run(api.run_async_fetch(
            DeutscheBankProvider(), _FakeHost(Page(tmp_path, accounts=accounts)),
            FetchRequest(date(2026, 11, 1), date(2026, 11, 30), artifacts=("csv",), skip_existing=True),
            stage_dir=tmp_path / "out",
        ))

    first, retry = fetch(), fetch()
    assert first.ok and retry.ok
    assert first.artifacts[0].currency == retry.artifacts[0].currency == "EUR"
    if not rel:
        content = content.replace(b"Payment", b"Correction")
        result = fetch()
        assert not result.ok and not result.artifacts
        assert b"Payment" in first.artifacts[0].path.read_bytes()


def _make_minimal_pdf(label: str) -> bytes:
    """Build a minimal structurally valid single-page PDF 1.4 with distinct text content."""
    safe = label.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET\n".encode("ascii")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"endstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)


class _PerRowPdfDBPage(_FakeDBPage):
    """Fake Deutsche Bank page serving distinct real synthetic PDFs per Postfach row index."""

    def __init__(
        self,
        tmp_dir: Path,
        *,
        postbox_rows: list[dict[str, Any]],
        pdf_by_index: dict[int, bytes],
    ) -> None:
        super().__init__(tmp_dir, postbox_rows=postbox_rows)
        self._pdf_by_index = pdf_by_index

    async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
        self._dl_seq += 1
        sel = getattr(trigger, "selector", "")
        if "cirrus-pdf-viewer" in sel:
            idx = self.last_postbox_row
            self.downloaded_postbox_rows.append(idx)
            p = self._tmp_dir / f"postbox_doc_{idx}_{self._dl_seq}.pdf"
            p.write_bytes(self._pdf_by_index[idx])
            return p
        return await super().download(trigger, suffixes=suffixes, timeout_s=timeout_s)


def test_deutsche_bank_postbox_same_day_replacement_and_reordering_not_skipped(tmp_path: Path):
    """Same-day replacements and reordered Postfach rows must re-fetch, preserve originals, and compare digests."""
    import hashlib

    pdf_a = _make_minimal_pdf("Synthetic Kontoauszug A 2026-11-30")
    pdf_b = _make_minimal_pdf("Synthetic Kontoauszug B 2026-11-30")
    sha_a = hashlib.sha256(pdf_a).hexdigest()
    sha_b = hashlib.sha256(pdf_b).hexdigest()
    assert sha_a != sha_b

    row_template = {
        "index": 0,
        "name": "Kontoauszug",
        "date": "30.11.2026",
        "account": "100 1234567 00 EUR",
        "category": "Konto",
        "rel": "123456700",
    }
    older_sentinel = {
        "index": 9,
        "name": "Anlage zum Kontoauszug",
        "date": "15.10.2026",
        "account": "100 1234567 00 EUR",
        "category": "Konto",
        "rel": "123456700",
    }

    # 1. Run 1 downloads A.
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    out_local = tmp_path / "out_local"
    pg1 = _PerRowPdfDBPage(dl_dir, postbox_rows=[dict(row_template), dict(older_sentinel)], pdf_by_index={0: pdf_a})
    res1 = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg1),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
            ),
            stage_dir=out_local,
        )
    )
    assert res1.ok is True
    assert len(res1.artifacts) == 1
    orig_name = res1.artifacts[0].name
    assert orig_name == "deutsche-bank--rel-123456700--postbox-kontoauszug_2026-11-30.pdf"
    assert res1.artifacts[0].sha256 == sha_a

    # 2. A then B same day with known filename (existing_keys) in a fresh stage dir must NOT skip B.
    pg_known = _PerRowPdfDBPage(
        dl_dir, postbox_rows=[dict(row_template), dict(older_sentinel)], pdf_by_index={0: pdf_b}
    )
    res_known = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_known),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
                existing_keys=(orig_name,),
            ),
            stage_dir=tmp_path / "out_known",
        )
    )
    assert res_known.ok is True
    assert pg_known.downloaded_postbox_rows == [0]
    assert len(res_known.artifacts) == 1
    assert res_known.artifacts[0].sha256 == sha_b
    assert res_known.artifacts[0].path.read_bytes() == pdf_b

    # 3. A then B same day in the SAME stage dir with skip_existing=True must NOT blindly reuse A.
    #    Original A must remain untouched on disk; B is staged deterministically under digest suffix.
    pg_replace = _PerRowPdfDBPage(
        dl_dir, postbox_rows=[dict(row_template), dict(older_sentinel)], pdf_by_index={0: pdf_b}
    )
    res_replace = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_replace),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
                skip_existing=True,
            ),
            stage_dir=out_local,
        )
    )
    assert res_replace.ok is True
    assert pg_replace.downloaded_postbox_rows == [0]
    assert (out_local / orig_name).read_bytes() == pdf_a
    assert len(res_replace.artifacts) == 1
    assert res_replace.artifacts[0].sha256 == sha_b
    assert res_replace.artifacts[0].name == f"deutsche-bank--rel-123456700--postbox-kontoauszug-{sha_b[:8]}_2026-11-30.pdf"
    assert res_replace.artifacts[0].path.read_bytes() == pdf_b
    assert res_replace.artifacts[0].kind == "postbox-kontoauszug"
    assert res_replace.artifacts[0].meta["rel"] == "123456700"

    # 4. Reordered same-day entries [A, B] then [B, A] produce identical deterministic names and digests.
    out_reorder = tmp_path / "out_reorder"
    rows_ab = [{**row_template, "index": 0}, {**row_template, "index": 1}, dict(older_sentinel)]
    pg_ab = _PerRowPdfDBPage(dl_dir, postbox_rows=rows_ab, pdf_by_index={0: pdf_a, 1: pdf_b})
    res_ab = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_ab),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
                skip_existing=True,
            ),
            stage_dir=out_reorder,
        )
    )
    assert res_ab.ok is True
    ab_map = {a.name: a.sha256 for a in res_ab.artifacts}
    assert ab_map == {
        f"deutsche-bank--rel-123456700--postbox-kontoauszug-{sha_a[:8]}_2026-11-30.pdf": sha_a,
        f"deutsche-bank--rel-123456700--postbox-kontoauszug-{sha_b[:8]}_2026-11-30.pdf": sha_b,
    }

    pg_ba = _PerRowPdfDBPage(dl_dir, postbox_rows=rows_ab, pdf_by_index={0: pdf_b, 1: pdf_a})
    res_ba = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_ba),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
                skip_existing=True,
            ),
            stage_dir=out_reorder,
        )
    )
    assert res_ba.ok is True
    assert {a.name: a.sha256 for a in res_ba.artifacts} == ab_map

    # 5. Symlink collision at local target flags explicit local_receipt_conflict for affected account only.
    out_conflict = tmp_path / "out_conflict"
    out_conflict.mkdir()
    decoy = tmp_path / "decoy.pdf"
    decoy.write_bytes(pdf_a)
    (out_conflict / orig_name).symlink_to(decoy)
    rows_conflict = [
        dict(row_template),
        {
            "index": 1,
            "name": "Kontoauszug",
            "date": "30.11.2026",
            "account": "100 2223334 00 EUR",
            "category": "Konto",
            "rel": "222333400",
        },
        dict(older_sentinel),
    ]
    pg_conflict = _PerRowPdfDBPage(dl_dir, postbox_rows=rows_conflict, pdf_by_index={0: pdf_b, 1: pdf_b})
    res_conflict = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_conflict),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
                skip_existing=True,
            ),
            stage_dir=out_conflict,
        )
    )
    assert res_conflict.ok is False
    assert res_conflict.status == "partial"
    assert (out_conflict / orig_name).is_symlink()
    assert [a.meta["rel"] for a in res_conflict.artifacts] == ["222333400"]
    by_acct = {row["account_ref"]: row for row in res_conflict.coverage["postbox_kontoauszug"]["by_account"]}
    assert by_acct["123456700"]["exhausted"] is False
    assert by_acct["123456700"]["truncated_reason"] == "local_receipt_conflict"
    assert by_acct["123456700"]["covered_from"] == ""
    assert by_acct["123456700"]["covered_to"] == ""
    assert by_acct["222333400"]["exhausted"] is True


@pytest.mark.parametrize(
    ("explicit_range", "bad_date"),
    [
        (True, ""),
        (True, "31.02.2026"),
        (False, ""),
        (False, "unreadable"),
    ],
)
def test_deutsche_bank_postbox_unreadable_date_explicit_and_auto_widen_never_fabricates(
    tmp_path: Path, explicit_range: bool, bad_date: str
):
    """Undated or malformed relevant Postfach rows never fabricate end_date and never produce clean coverage."""
    import json

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    out_dir = tmp_path / "out"
    pdf_a = _make_minimal_pdf("Synthetic Undated Kontoauszug")
    pg = _PerRowPdfDBPage(
        dl_dir,
        postbox_rows=[
            {
                "index": 0,
                "name": "Kontoauszug",
                "date": bad_date,
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            }
        ],
        pdf_by_index={0: pdf_a},
    )
    res = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=explicit_range,
                artifacts=("postbox_kontoauszug",),
            ),
            stage_dir=out_dir,
        )
    )
    assert pg.downloaded_postbox_rows == []
    assert res.artifacts == ()
    assert res.ok is False
    assert res.status == "partial"
    cov = res.coverage["postbox_kontoauszug"]
    assert cov["exhausted"] is False
    assert cov["truncated_reason"] == "unresolved_row"
    assert cov["covered_from"] == ""
    assert cov["covered_to"] == ""
    assert cov["account_refs"] == ["123456700"]
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["observed"]["complete"] is False
    assert manifest["observed"]["artifacts"]["postbox_kontoauszug"]["complete"] is False


def test_deutsche_bank_postbox_unreadable_date_mixed_keeps_valid_siblings_and_scopes_coverage(tmp_path: Path):
    """Mixed dated/undated rows retain valid siblings and scope unresolved_row to the affected account/artifact."""
    import json

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    pdf_ok_1 = _make_minimal_pdf("Valid Kontoauszug Account 123456700")
    pdf_ok_2 = _make_minimal_pdf("Valid Kontoauszug Account 999888700")
    pdf_tax = _make_minimal_pdf("Valid Tax Document Account 123456700")

    # 1. Mixed accounts & mixed rows on one account, plus unrelated undated notice as control.
    out_mixed = tmp_path / "out_mixed"
    pg_mixed = _PerRowPdfDBPage(
        dl_dir,
        postbox_rows=[
            {
                "index": 0,
                "name": "Kontoauszug",
                "date": "30.11.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
            {
                "index": 1,
                "name": "Kontoauszug",
                "date": "",
                "account": "100 9998887 00 EUR",
                "category": "Konto",
                "rel": "999888700",
            },
            {
                "index": 2,
                "name": "Kontoauszug",
                "date": "15.11.2026",
                "account": "100 9998887 00 EUR",
                "category": "Konto",
                "rel": "999888700",
            },
            {
                "index": 3,
                "name": "Erträgnisaufstellung 2026",
                "date": "20.11.2026",
                "account": "100 1234567 00 EUR",
                "category": "Steuerdokument",
                "rel": "123456700",
            },
            {
                "index": 4,
                "name": "Anlage zum Kontoauszug",
                "date": "???",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
            {
                "index": 5,
                "name": "Anlage zum Kontoauszug",
                "date": "15.10.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
        ],
        pdf_by_index={0: pdf_ok_1, 2: pdf_ok_2, 3: pdf_tax},
    )
    res_mixed = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_mixed),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug", "postbox_tax_documents"),
            ),
            stage_dir=out_mixed,
        )
    )
    assert res_mixed.ok is False
    assert res_mixed.status == "partial"
    assert pg_mixed.downloaded_postbox_rows == [0, 2, 3]
    by_name = {a.name: a for a in res_mixed.artifacts}
    assert sorted(by_name) == [
        "deutsche-bank--rel-123456700--postbox-kontoauszug_2026-11-30.pdf",
        "deutsche-bank--rel-123456700--postbox-tax_2026-11-20.pdf",
        "deutsche-bank--rel-999888700--postbox-kontoauszug_2026-11-15.pdf",
    ]
    assert by_name["deutsche-bank--rel-123456700--postbox-kontoauszug_2026-11-30.pdf"].path.read_bytes() == pdf_ok_1
    assert by_name["deutsche-bank--rel-999888700--postbox-kontoauszug_2026-11-15.pdf"].path.read_bytes() == pdf_ok_2
    assert by_name["deutsche-bank--rel-123456700--postbox-tax_2026-11-20.pdf"].path.read_bytes() == pdf_tax

    kz_cov = res_mixed.coverage["postbox_kontoauszug"]
    assert kz_cov["exhausted"] is False
    assert kz_cov["truncated_reason"] == "account_scoped"
    by_acct = {row["account_ref"]: row for row in kz_cov["by_account"]}
    assert by_acct["123456700"] == {
        "account_ref": "123456700",
        "covered_from": "2026-11-01",
        "covered_to": "2026-11-30",
        "exhausted": True,
    }
    assert by_acct["999888700"] == {
        "account_ref": "999888700",
        "covered_from": "",
        "covered_to": "",
        "exhausted": False,
        "truncated_reason": "unresolved_row",
    }
    # Sibling artifact without unresolved rows stays clean.
    tax_cov = res_mixed.coverage["postbox_tax_documents"]
    assert tax_cov["exhausted"] is True
    assert tax_cov["covered_from"] == "2026-11-01"
    assert tax_cov["covered_to"] == "2026-11-30"
    manifest = json.loads((out_mixed / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["observed"]["complete"] is False
    assert manifest["observed"]["artifacts"]["postbox_kontoauszug"]["complete"] is False

    # 2. Control: undated unrequested notice does NOT poison requested postbox_kontoauszug.
    out_ctrl = tmp_path / "out_ctrl"
    pg_ctrl = _PerRowPdfDBPage(
        dl_dir,
        postbox_rows=[
            {
                "index": 0,
                "name": "Kontoauszug",
                "date": "30.11.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
            {
                "index": 1,
                "name": "Anlage zum Kontoauszug",
                "date": "not-a-date",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
            {
                "index": 2,
                "name": "Anlage zum Kontoauszug",
                "date": "15.10.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
        ],
        pdf_by_index={0: pdf_ok_1},
    )
    res_ctrl = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_ctrl),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
            ),
            stage_dir=out_ctrl,
        )
    )
    assert res_ctrl.ok is True
    assert res_ctrl.status == "ok"
    assert res_ctrl.coverage["postbox_kontoauszug"]["exhausted"] is True

    # 3. Unknown-account undated row falls back to unscoped unresolved_row while retaining valid sibling.
    out_unknown = tmp_path / "out_unknown"
    pg_unknown = _PerRowPdfDBPage(
        dl_dir,
        postbox_rows=[
            {
                "index": 0,
                "name": "Kontoauszug",
                "date": "30.11.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
            {
                "index": 1,
                "name": "Kontoauszug",
                "date": "",
                "account": "",
                "category": "Konto",
                "rel": "",
            },
            {
                "index": 2,
                "name": "Anlage zum Kontoauszug",
                "date": "15.10.2026",
                "account": "100 1234567 00 EUR",
                "category": "Konto",
                "rel": "123456700",
            },
        ],
        pdf_by_index={0: pdf_ok_1},
    )
    res_unknown = asyncio.run(
        api.run_async_fetch(
            DeutscheBankProvider(),
            _FakeHost(pg_unknown),
            FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("postbox_kontoauszug",),
            ),
            stage_dir=out_unknown,
        )
    )
    assert res_unknown.ok is False
    assert res_unknown.status == "partial"
    assert [a.name for a in res_unknown.artifacts] == [
        "deutsche-bank--rel-123456700--postbox-kontoauszug_2026-11-30.pdf"
    ]
    cov_u = res_unknown.coverage["postbox_kontoauszug"]
    assert cov_u["exhausted"] is False
    assert cov_u["truncated_reason"] == "unresolved_row"
    assert cov_u["covered_from"] == ""
    assert cov_u["covered_to"] == ""
