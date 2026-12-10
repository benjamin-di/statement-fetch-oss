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
