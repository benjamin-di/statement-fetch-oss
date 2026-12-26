"""Tests for private atomic durable local receipts (`_receipts.py` + `Stage` + providers)."""
from __future__ import annotations

import asyncio
import json
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from pdf_fixtures import make_multipage_pdf as _make_text_pdf

from statement_fetch import api
from statement_fetch._receipts import (
    RECEIPTS_FILENAME,
    RECEIPTS_LOCK_FILENAME,
    merge_receipts,
    read_receipts,
)
from statement_fetch.providers import paypal
from statement_fetch.providers.ibkr import IbkrProvider
from statement_fetch.sinks.directory import DirectorySink


def _ibkr_month_pdf(account_id: str, month_label: str, last_day: int, year: int) -> bytes:
    return _make_text_pdf([
        f"Activity Statement\n{month_label} 1, {year} - {month_label} {last_day}, {year}\n"
        f"Account Information\nAccount {account_id}\n"
    ])


_PAYPAL_PDF = _make_text_pdf(["PayPal Account Statement\nSynthetic test document\n"])
_PAYPAL_CSV = (
    b'"Date","Time","TimeZone","Name","Type","Status","Currency","Gross","Fee","Net","Transaction ID"\n'
    b'"01/10/2026","12:00:00","UTC","Synthetic","Payment","Completed","USD","10.00","0.00","10.00","TX001"\n'
)


class _FakeIbkrPage:
    def __init__(
        self,
        dl_dir: Path,
        *,
        account_id: str = "U0000001",
        monthly_opts: list[str] | None = None,
        fail_dates: set[str] | None = None,
    ) -> None:
        self._dl_dir = dl_dir
        self._account_id = account_id
        self._url = "https://www.interactivebrokers.com/portal/?loginType=1#/dashboard"
        self.modal_period = "string:DAILY"
        self.modal_report_date = ""
        self.monthly_opts = monthly_opts or ["string:202611", "string:202610", "string:202609"]
        self.fail_dates: set[str] = set(fail_dates or ())
        self.modal_open = False
        self.downloads = 0
        self._month_payloads: dict[str, bytes] = {
            "string:202609": _ibkr_month_pdf(account_id, "September", 30, 2026),
            "string:202610": _ibkr_month_pdf(account_id, "October", 31, 2026),
            "string:202611": _ibkr_month_pdf(account_id, "November", 30, 2026),
        }

    async def url(self) -> str:
        return self._url

    async def goto(self, url: str, *, timeout_ms: int = 30_000) -> None:
        self._url = url

    async def sleep(self, seconds: float) -> None:
        return None

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        if "sso/validate" in expression:
            return True
        if "hasLoginForm" in expression:
            return True
        if "#page-head" in expression and '[role="tab"]' in expression:
            return "action=taxreports" in self._url.lower()
        if "#page-head" in expression and "innerText" in expression:
            return f"Tax Documents {self._account_id}"
        if "const want = String(label" in expression:
            return True
        if "openOptionsModal" in expression:
            self.modal_open = True
            return True
        if 'select[ng-model="ctrl.period"]' in expression and "Boolean(" in expression:
            return self.modal_open
        if 'select[ng-model="ctrl.period"]' in expression and "sel.value = val" in expression:
            self.modal_period = str(arg)
            return True
        if 'select[ng-model="ctrl.reportDate"]' in expression and "new RegExp(pat)" in expression:
            return list(self.monthly_opts) if self.modal_period == "string:MONTHLY" else []
        if 'select[ng-model="ctrl.reportDate"]' in expression and "sel.value = val" in expression:
            self.modal_report_date = str(arg)
            return True
        return True

    async def download(self, action: Any, *, suffixes: tuple[str, ...] = (), timeout_s: float = 45.0) -> Path:
        if not self.modal_open:
            raise TimeoutError('button "Download PDF" is not visible')
        self.modal_open = False
        if self.modal_report_date in self.fail_dates:
            raise api.DownloadTimeoutError(f"simulated timeout for {self.modal_report_date}")
        self.downloads += 1
        ym = self.modal_report_date.replace("string:", "")
        p = self._dl_dir / f"{self._account_id}_{ym}_{ym}_{self.downloads}.pdf"
        p.write_bytes(self._month_payloads[self.modal_report_date])
        return p


class _FakeHost:
    name = "fake"
    target_kind = "web"

    def __init__(self, page: Any) -> None:
        self._page = page

    async def open(self, target: Any, *, timeout_s: float = 60.0) -> Any:
        return self._page

    async def close(self) -> None:
        return None


class _FakePaypalPage:
    def __init__(self, *, tz: str = "UTC") -> None:
        self._url = paypal.PAYPAL_ACTIVITY_URL
        self.tz = tz
        self.statements: list[dict[str, Any]] = []
        self.activity: list[dict[str, Any]] = []
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.downloads = 0
        self._bufs: dict[str, str] = {}

    async def url(self) -> str:
        return self._url

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 30_000) -> None:
        self._url = url

    async def sleep(self, seconds: float) -> None:
        return None

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        import base64

        if isinstance(arg, dict) and "key" in arg and "start" in arg:
            buf = self._bufs[arg["key"]]
            return buf[arg["start"]: arg["start"] + arg["len"]]
        if isinstance(arg, dict) and "maxBytes" in arg:
            self.downloads += 1
            raw = _PAYPAL_PDF if arg["path"] == paypal._API_DOWNLOAD_STATEMENT else _PAYPAL_CSV
            b64 = base64.b64encode(raw).decode("ascii")
            key = f"k_{self.downloads}"
            self._bufs[key] = b64
            return {"ok": True, "key": key, "totalLen": len(b64)}
        path = arg["path"]
        body = arg["body"]
        pick = arg.get("pick")
        if pick == "activity":
            return {"ok": True, "reports": list(self.activity), "tz": self.tz}
        if pick == "statements":
            return {"ok": True, "reports": list(self.statements), "hasMore": False}
        if pick == "created":
            self.created.append((path, body))
            fd = body["formdata"]
            if path == paypal._API_CREATE_STATEMENT:
                self.statements.append({
                    "status": "AVAILABLE",
                    "format": "PDF",
                    "start": fd["startDate"],
                    "end": fd["endDate"],
                    "files": ["s3://bucket/stmt.PDF"],
                    "id": f"s-{len(self.statements)}",
                    "created": "",
                })
            else:
                s = fd["start_date"]
                e = fd["end_date"]
                self.activity.append({
                    "status": "AVAILABLE",
                    "format": "CSV",
                    "start": f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}",
                    "end": f"{e[:4]}-{e[4:6]}-{e[6:8]} {e[8:10]}:{e[10:12]}:{e[12:14]}",
                    "files": ["s3://bucket/act.CSV"],
                    "id": f"a-{len(self.activity)}",
                })
            return {"ok": True, "id": "doc-1"}
        return {"ok": True}


def test_ibkr_narrower_run_preserves_receipts_and_avoids_extra_uploads(tmp_path: Path) -> None:
    """Oct+Nov -> Oct -> Oct+Nov with real Stage, IbkrProvider, genuine PDFs, and DirectorySink."""
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "archive"
    prov = IbkrProvider()

    # Run 1: Oct + Nov
    page1 = _FakeIbkrPage(dl_dir)
    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page1),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"
    assert page1.downloads == 2
    assert sorted(a.name for a in r1.artifacts) == [
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-11.pdf",
    ]
    receipt_file = stage_dir / RECEIPTS_FILENAME
    assert receipt_file.is_file()
    assert stat.S_IMODE(receipt_file.stat().st_mode) == 0o600
    assert [e["name"] for e in read_receipts(stage_dir)] == [
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-11.pdf",
    ]

    # Run 2: narrower Oct-only run with skip_existing=True
    page2 = _FakeIbkrPage(dl_dir)
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page2),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "ok"
    assert page2.downloads == 0
    assert [a.name for a in r2.artifacts] == ["ibkr--rel-u0000001--activity-statement_2026-10.pdf"]

    # Run 2 manifest must ONLY list Oct (no old Nov artifact, no private receipt files)
    assert r2.manifest_path is not None
    m2 = json.loads(r2.manifest_path.read_text(encoding="utf-8"))
    assert [a["name"] for a in m2["artifacts"]] == ["ibkr--rel-u0000001--activity-statement_2026-10.pdf"]

    # Delivering Run 2 manifest to a sink must upload ONLY Oct (no extra uploads, no private files)
    sink_dest = tmp_path / "pushed"
    sink_res = DirectorySink(sink_dest).deliver(r2.manifest_path)
    assert sink_res.ok
    assert list(sink_res.delivered) == ["ibkr--rel-u0000001--activity-statement_2026-10.pdf"]
    assert not (sink_dest / RECEIPTS_FILENAME).exists()
    assert not (sink_dest / RECEIPTS_LOCK_FILENAME).exists()
    assert not (sink_dest / "ibkr--rel-u0000001--activity-statement_2026-11.pdf").exists()

    # Durable receipt index still retains both Oct and Nov
    assert [e["name"] for e in read_receipts(stage_dir)] == [
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-11.pdf",
    ]

    # Run 3: Oct + Nov again -> both reused from durable receipt index with zero downloads
    page3 = _FakeIbkrPage(dl_dir)
    r3 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page3),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r3.status == "ok"
    assert page3.downloads == 0
    assert sorted(a.name for a in r3.artifacts) == [
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-11.pdf",
    ]


def test_ibkr_failed_refresh_preserves_verified_receipts_and_retry_succeeds(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "archive"
    prov = IbkrProvider()

    # Run 1: Sep + Oct succeed
    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakeIbkrPage(dl_dir)),
            api.FetchRequest(
                period_start=date(2026, 9, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"

    # Run 2: refresh Sep..Nov where Nov fails on download timeout
    page2 = _FakeIbkrPage(dl_dir, fail_dates={"string:202611"})
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page2),
            api.FetchRequest(
                period_start=date(2026, 9, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "partial"
    assert page2.downloads == 0
    assert [e["name"] for e in read_receipts(stage_dir)] == [
        "ibkr--rel-u0000001--activity-statement_2026-09.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
    ]

    # Run 3: retry Sep..Nov -> reuses Sep + Oct, downloads only Nov
    page3 = _FakeIbkrPage(dl_dir)
    r3 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page3),
            api.FetchRequest(
                period_start=date(2026, 9, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r3.status == "ok"
    assert page3.downloads == 1
    assert [e["name"] for e in read_receipts(stage_dir)] == [
        "ibkr--rel-u0000001--activity-statement_2026-09.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-11.pdf",
    ]


def test_interrupted_refresh_before_write_manifest_still_persists_verified_artifact(tmp_path: Path) -> None:
    stage_dir = tmp_path / "archive"
    pdf_bytes = _ibkr_month_pdf("U0000001", "October", 31, 2026)

    # Simulate a crash after stage.add_bytes() before write_manifest() is ever called
    s1 = api.Stage("ibkr", stage_dir=stage_dir, spec=IbkrProvider.spec, skip_existing=True)
    art = s1.add_bytes(
        pdf_bytes,
        artifact_id="activity-statement-pdf",
        kind="activity-statement",
        period="2026-10",
        filename="ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        scope="account",
        meta={"rel": "U0000001", "identity_policy": "source-v1"},
        reuse_on_collision=False,
    )
    assert art.valid
    assert not (stage_dir / "manifest.json").exists()
    entries = read_receipts(stage_dir)
    assert len(entries) == 1 and entries[0]["name"] == art.name

    # Next run reuses it without conflict
    s2 = api.Stage("ibkr", stage_dir=stage_dir, spec=IbkrProvider.spec, skip_existing=True)
    reused = s2._reuse_from_manifest(
        art.name,
        artifact_id="activity-statement-pdf",
        kind="activity-statement",
        period="2026-10",
        scope="account",
        meta={"rel": "U0000001"},
        validator=api.validate_pdf,
    )
    assert reused is not None
    assert reused.sha256 == art.sha256


def test_paypal_durable_receipts_narrower_run_timezone_and_bounds(tmp_path: Path) -> None:
    stage_dir = tmp_path / "paypal-archive"
    prov = paypal.PaypalProvider(today_fn=lambda: date(2026, 12, 5), poll_interval_s=0.0)

    # Run 1: Oct and Nov individually (two single-month runs or one combined range -> use two months separately)
    for m_start, m_end in [(date(2026, 10, 1), date(2026, 10, 31)), (date(2026, 11, 1), date(2026, 11, 30))]:
        p = _FakePaypalPage(tz="UTC")
        res = asyncio.run(
            api.run_async_fetch(
                prov,
                _FakeHost(p),
                api.FetchRequest(period_start=m_start, period_end=m_end, explicit_range=True, skip_existing=True),
                stage_dir=stage_dir,
            )
        )
        assert res.status == "ok" and p.downloads == 2

    assert sorted(e["name"] for e in read_receipts(stage_dir)) == [
        "paypal--activity_2026-10.csv",
        "paypal--activity_2026-11.csv",
        "paypal--statement_2026-10.pdf",
        "paypal--statement_2026-11.pdf",
    ]

    # Run 2: narrower Oct-only run -> zero downloads, manifest has only Oct, receipts still have Oct + Nov
    p2 = _FakePaypalPage(tz="UTC")
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(p2),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "ok" and p2.downloads == 0 and not p2.created
    assert r2.manifest_path is not None
    m2 = json.loads(r2.manifest_path.read_text(encoding="utf-8"))
    assert sorted(a["name"] for a in m2["artifacts"]) == [
        "paypal--activity_2026-10.csv",
        "paypal--statement_2026-10.pdf",
    ]
    assert len(read_receipts(stage_dir)) == 4

    # Run 3: Oct + Nov -> zero downloads, reuses all 4 files
    p3 = _FakePaypalPage(tz="UTC")
    r3 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(p3),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r3.status == "ok" and p3.downloads == 0 and not p3.created
    assert len(r3.artifacts) == 4

    # Timezone mismatch refuses reuse and keeps user files intact
    p_tz = _FakePaypalPage(tz="America/New_York")
    r_tz = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(p_tz),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                skip_existing=True,
                options={"timezone": "America/New_York"},
            ),
            stage_dir=stage_dir,
        )
    )
    assert r_tz.status == "error" and "fresh" in str(r_tz.errors)
    assert p_tz.downloads == 0 and not p_tz.created


def test_legacy_manifest_migrates_on_first_use_before_narrower_overwrite(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "legacy"
    prov = IbkrProvider()

    # Create a directory via Run 1, then remove the new receipt index to simulate a legacy folder
    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakeIbkrPage(dl_dir)),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"
    (stage_dir / RECEIPTS_FILENAME).unlink()
    (stage_dir / RECEIPTS_LOCK_FILENAME).unlink(missing_ok=True)
    with pytest.raises(FileNotFoundError):
        read_receipts(stage_dir)

    # Narrower Oct-only run must import both Oct and Nov from legacy manifest.json before overwriting it
    page2 = _FakeIbkrPage(dl_dir)
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page2),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "ok" and page2.downloads == 0
    assert [e["name"] for e in read_receipts(stage_dir)] == [
        "ibkr--rel-u0000001--activity-statement_2026-10.pdf",
        "ibkr--rel-u0000001--activity-statement_2026-11.pdf",
    ]

    # Follow-up Oct+Nov run reuses both from the migrated receipt index
    page3 = _FakeIbkrPage(dl_dir)
    r3 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page3),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r3.status == "ok" and page3.downloads == 0


def test_temporary_hosted_stage_writes_no_private_receipt_index() -> None:
    stage = api.Stage("ibkr", stage_dir=None, spec=IbkrProvider.spec)
    try:
        pdf_bytes = _ibkr_month_pdf("U0000001", "October", 31, 2026)
        stage.add_bytes(
            pdf_bytes,
            artifact_id="activity-statement-pdf",
            kind="activity-statement",
            period="2026-10",
            filename="ibkr--rel-u0000001--activity-statement_2026-10.pdf",
            scope="account",
            meta={"rel": "U0000001", "identity_policy": "source-v1"},
        )
        manifest = stage.write_manifest(
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            requested_artifacts=("activity-statement-pdf",),
        )
        assert manifest.is_file()
        assert not (stage.root / RECEIPTS_FILENAME).exists()
        assert not (stage.root / RECEIPTS_LOCK_FILENAME).exists()
        with pytest.raises(FileNotFoundError):
            read_receipts(stage.root)
    finally:
        import shutil
        shutil.rmtree(stage.root, ignore_errors=True)


@pytest.mark.parametrize("case", ["bad_json", "bad_schema", "bad_path", "bad_sha", "invalid_flag", "symlink", "dangling_symlink"])
def test_corrupt_or_symlink_receipt_index_rejected_read_only_and_on_reuse(tmp_path: Path, case: str) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "archive"
    prov = IbkrProvider()

    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakeIbkrPage(dl_dir)),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"
    saved = r1.artifacts[0].path
    saved_bytes = saved.read_bytes()
    receipt_path = stage_dir / RECEIPTS_FILENAME
    raw = json.loads(receipt_path.read_text(encoding="utf-8"))

    if case == "bad_json":
        receipt_path.write_text("{broken", encoding="utf-8")
    elif case == "bad_schema":
        raw["schema_version"] = 99
        receipt_path.write_text(json.dumps(raw), encoding="utf-8")
    elif case == "bad_path":
        raw["entries"][saved.name]["path"] = "../escape.pdf"
        receipt_path.write_text(json.dumps(raw), encoding="utf-8")
    elif case == "bad_sha":
        raw["entries"][saved.name]["sha256"] = "not-a-sha"
        receipt_path.write_text(json.dumps(raw), encoding="utf-8")
    elif case == "invalid_flag":
        raw["entries"][saved.name]["valid"] = False
        receipt_path.write_text(json.dumps(raw), encoding="utf-8")
    elif case == "symlink":
        target = tmp_path / "elsewhere.json"
        target.write_text(json.dumps(raw), encoding="utf-8")
        receipt_path.unlink()
        receipt_path.symlink_to(target)
    elif case == "dangling_symlink":
        receipt_path.unlink()
        receipt_path.symlink_to(tmp_path / "nonexistent.json")

    with pytest.raises(ValueError):
        read_receipts(stage_dir)

    page2 = _FakeIbkrPage(dl_dir)
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page2),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "error"
    assert not r2.artifacts
    assert page2.downloads == 0
    assert saved.read_bytes() == saved_bytes


def test_changed_file_on_disk_refuses_reuse_and_preserves_user_file(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "archive"
    prov = IbkrProvider()

    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakeIbkrPage(dl_dir)),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"
    saved = r1.artifacts[0].path
    modified = _ibkr_month_pdf("U0000001", "October", 31, 2026) + b"\n% user annotation\n"
    saved.write_bytes(modified)

    page2 = _FakeIbkrPage(dl_dir)
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page2),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "error"
    assert not r2.artifacts
    assert page2.downloads == 0
    assert saved.read_bytes() == modified


@pytest.mark.parametrize(
    "bad_name",
    [
        RECEIPTS_FILENAME,
        RECEIPTS_LOCK_FILENAME,
        "statement-fetch-receipts.json",
        "statement-fetch-receipts.lock",
        ".statement-fetch-receipts.json.123.part",
    ],
)
def test_reserved_receipt_names_rejected_by_sanitize_filename(bad_name: str) -> None:
    with pytest.raises(ValueError, match="Reserved"):
        api.sanitize_filename(bad_name)


def test_locked_concurrent_merge_preserves_all_entries_and_strips_private_fields(tmp_path: Path) -> None:
    stage_dir = tmp_path / "concurrent"
    stage_dir.mkdir(mode=0o700)

    def _entry(idx: int) -> dict[str, Any]:
        name = f"ibkr--rel-u0000001--activity-statement_2026-{idx:02d}.pdf"
        return {
            "artifact_id": "activity-statement-pdf",
            "name": name,
            "path": name,
            "sha256": f"{idx:064x}",
            "bytes": 128 + idx,
            "provider": "ibkr",
            "kind": "activity-statement",
            "period": f"2026-{idx:02d}",
            "valid": True,
            "scope": "account",
            "rel": "U0000001",
            "meta": {"rel": "U0000001", "identity_policy": "source-v1"},
            # Extra private/unnecessary fields must be stripped
            "diagnostics": {"raw": "secret"},
            "stage_dir": "/private/abs/path",
        }

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: merge_receipts(stage_dir, [_entry(i)]), range(1, 13)))

    entries = read_receipts(stage_dir)
    assert len(entries) == 12
    assert stat.S_IMODE((stage_dir / RECEIPTS_FILENAME).stat().st_mode) == 0o600
    for entry in entries:
        assert entry["provider"] == "ibkr"
        assert "diagnostics" not in entry
        assert "stage_dir" not in entry
        assert "sha256" in entry and len(entry["sha256"]) == 64


class _FakeExampleBankPage:
    def __init__(self, dl_dir: Path, *, csv_bytes: bytes, pdf_bytes: bytes) -> None:
        self._dl_dir = dl_dir
        self._csv_bytes = csv_bytes
        self._pdf_bytes = pdf_bytes
        self.csv_downloads = 0
        self.pdf_downloads = 0

    async def url(self) -> str:
        return "https://demo.example-bank.invalid/dashboard"

    async def goto(self, url: str, *, timeout_ms: int = 30_000) -> None:
        return None

    async def sleep(self, seconds: float) -> None:
        return None

    def locator(self, selector: str) -> Any:
        class _Loc:
            async def count(self) -> int:
                return 1 if "dashboard-ready" in selector else 0

            @property
            def first(self) -> Any:
                return lambda: self

            async def click(self, *, timeout_ms: int = 5_000) -> None:
                return None

        return _Loc()

    async def download(self, action: Any, *, suffixes: tuple[str, ...] = (), timeout_s: float = 20.0) -> Path:
        if ".csv" in suffixes:
            self.csv_downloads += 1
            p = self._dl_dir / f"example-{self.csv_downloads}.csv"
            p.write_bytes(self._csv_bytes)
            return p
        self.pdf_downloads += 1
        p = self._dl_dir / f"example-{self.pdf_downloads}.pdf"
        p.write_bytes(self._pdf_bytes)
        return p


def test_reuse_existing_without_expected_digest_rejects_changed_file_and_identity_mismatch(tmp_path: Path) -> None:
    """SF36-1: reuse_existing without expected_sha256 must enforce known digest & identity and never overwrite proof."""
    from statement_fetch.providers.example_bank import ExampleBankProvider

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "archive"
    prov = ExampleBankProvider()
    orig_csv = b"date,description,amount\n2026-10-15,Coffee,1\n"
    changed_csv = b"date,description,amount\n2026-10-15,Coffee,999\n"
    orig_pdf = _make_text_pdf(["Example Bank Statement\n2026-10\n"])

    # Run 1: stage clean CSV (amount=1) and PDF
    page1 = _FakeExampleBankPage(dl_dir, csv_bytes=orig_csv, pdf_bytes=orig_pdf)
    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page1),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("csv", "pdf"),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"
    csv_name = "example-bank--checking-transactions_2026-10-01_to_2026-10-31.csv"
    pdf_name = "example-bank--checking-statement_2026-10.pdf"
    orig_receipts = {e["name"]: e for e in read_receipts(stage_dir)}
    orig_csv_sha = orig_receipts[csv_name]["sha256"]

    # Mutate CSV on disk: 1 -> 999 (still structurally valid CSV)
    csv_path = stage_dir / csv_name
    csv_path.write_bytes(changed_csv)

    # Direct Stage.reuse_existing without expected_sha256 must reject the mutated CSV
    direct = api.Stage("example-bank", stage_dir=stage_dir, spec=prov.spec, skip_existing=True)
    assert (
        direct.reuse_existing(
            csv_name,
            artifact_id="csv",
            kind="checking-transactions",
            period="2026-10-01_to_2026-10-31",
            currency="USD",
            scope="one",
            meta={"account": "checking"},
        )
        is None
    )
    # Identity mismatch on untouched PDF (wrong account / period) must also be rejected
    assert (
        direct.reuse_existing(
            pdf_name,
            artifact_id="pdf",
            kind="checking-statement",
            period="2026-10",
            scope="one",
            meta={"account": "savings"},
        )
        is None
    )
    assert (
        direct.reuse_existing(
            pdf_name,
            artifact_id="pdf",
            kind="checking-statement",
            period="2026-11",
            scope="one",
            meta={"account": "checking"},
        )
        is None
    )
    direct.write_manifest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        requested_artifacts=("csv", "pdf"),
    )
    # Durable receipt proof must NOT have been replaced with the 999 digest
    after_direct = {e["name"]: e for e in read_receipts(stage_dir)}
    assert after_direct[csv_name]["sha256"] == orig_csv_sha

    # Full ExampleBankProvider rerun must refuse to reuse or deliver the 999 CSV and keep user file intact
    page2 = _FakeExampleBankPage(dl_dir, csv_bytes=orig_csv, pdf_bytes=orig_pdf)
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page2),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("csv", "pdf"),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "error"
    assert not any(a.name == csv_name for a in r2.artifacts)
    assert csv_path.read_bytes() == changed_csv
    after_r2 = {e["name"]: e for e in read_receipts(stage_dir)}
    assert after_r2[csv_name]["sha256"] == orig_csv_sha


def test_corrupt_index_preflights_before_publish_and_failed_write_recovers_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SF36-2: corrupt index must not leave a stranded new month; failed receipt write must roll back only new file."""
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "archive"
    prov = IbkrProvider()

    # Run 1: stage October cleanly
    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakeIbkrPage(dl_dir)),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"
    oct_name = "ibkr--rel-u0000001--activity-statement_2026-10.pdf"
    nov_name = "ibkr--rel-u0000001--activity-statement_2026-11.pdf"
    oct_bytes = (stage_dir / oct_name).read_bytes()
    good_receipt_bytes = (stage_dir / RECEIPTS_FILENAME).read_bytes()

    # Corrupt receipt index and attempt to fetch NEW month (November)
    (stage_dir / RECEIPTS_FILENAME).write_text("{corrupt", encoding="utf-8")
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakeIbkrPage(dl_dir)),
            api.FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "error"
    assert not r2.artifacts
    assert not (stage_dir / nov_name).exists(), "corrupt index must not leave stranded November PDF"
    assert (stage_dir / oct_name).read_bytes() == oct_bytes
    assert (stage_dir / RECEIPTS_FILENAME).read_text(encoding="utf-8") == "{corrupt"

    # Restore healthy receipt index, then simulate a receipt write failure after preflight
    (stage_dir / RECEIPTS_FILENAME).write_bytes(good_receipt_bytes)
    from statement_fetch import _receipts

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated disk full")

    monkeypatch.setattr(_receipts, "_write_atomic_private", _boom)
    st = api.Stage("ibkr", stage_dir=stage_dir, spec=IbkrProvider.spec, skip_existing=True)
    with pytest.raises(OSError, match="simulated disk full"):
        st.add_bytes(
            _ibkr_month_pdf("U0000001", "November", 30, 2026),
            artifact_id="activity-statement-pdf",
            kind="activity-statement",
            period="2026-11",
            filename=nov_name,
            scope="account",
            meta={"rel": "U0000001", "identity_policy": "source-v1"},
            reuse_on_collision=False,
        )
    assert not (stage_dir / nov_name).exists(), "failed receipt write must roll back newly published file"
    assert not st.artifacts
    assert (stage_dir / oct_name).read_bytes() == oct_bytes
    assert [e["name"] for e in read_receipts(stage_dir)] == [oct_name]


def test_reupgrade_after_rollback_merges_nonconflicting_legacy_without_overwriting_index(tmp_path: Path) -> None:
    """SF36-3: candidate Oct + v2.36 legacy Nov manifest -> re-upgraded candidate merges Nov, keeps verified Oct."""
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stage_dir = tmp_path / "archive"
    prov = IbkrProvider()

    # Step 1: Candidate runs October -> receipt index has Oct
    r1 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakeIbkrPage(dl_dir)),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r1.status == "ok"
    oct_name = "ibkr--rel-u0000001--activity-statement_2026-10.pdf"
    nov_name = "ibkr--rel-u0000001--activity-statement_2026-11.pdf"
    orig_oct_sha = read_receipts(stage_dir)[0]["sha256"]

    # Step 2: Simulate rollback to v2.36 writing November + legacy manifest.json (with a conflicting Oct entry too)
    nov_bytes = _ibkr_month_pdf("U0000001", "November", 30, 2026)
    nov_path = stage_dir / nov_name
    nov_path.write_bytes(nov_bytes)
    nov_sha = api.sha256_file(nov_path)

    legacy_manifest = json.loads((stage_dir / "manifest.json").read_text(encoding="utf-8"))
    conflicting_oct = dict(legacy_manifest["artifacts"][0])
    conflicting_oct["sha256"] = "0" * 64
    legacy_nov = {
        "artifact_id": "activity-statement-pdf",
        "name": nov_name,
        "path": nov_name,
        "sha256": nov_sha,
        "bytes": len(nov_bytes),
        "provider": "ibkr",
        "kind": "activity-statement",
        "period": "2026-11",
        "valid": True,
        "scope": "account",
        "rel": "U0000001",
        "meta": {"rel": "U0000001", "identity_policy": "source-v1"},
    }
    legacy_manifest["artifacts"] = [conflicting_oct, legacy_nov]
    (stage_dir / "manifest.json").write_text(json.dumps(legacy_manifest, indent=2) + "\n", encoding="utf-8")

    # Step 3: Re-upgraded candidate runs narrower October-only run
    page2 = _FakeIbkrPage(dl_dir)
    r2 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page2),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r2.status == "ok" and page2.downloads == 0
    # Run-only manifest still lists only October
    assert r2.manifest_path is not None
    m2 = json.loads(r2.manifest_path.read_text(encoding="utf-8"))
    assert [a["name"] for a in m2["artifacts"]] == [oct_name]

    # Durable receipt index must now contain BOTH verified Oct (not overwritten by legacy!) and merged Nov
    receipts_after = {e["name"]: e for e in read_receipts(stage_dir)}
    assert sorted(receipts_after) == [oct_name, nov_name]
    assert receipts_after[oct_name]["sha256"] == orig_oct_sha
    assert receipts_after[nov_name]["sha256"] == nov_sha

    # Step 4: Follow-up Oct+Nov run reuses both with zero downloads
    page3 = _FakeIbkrPage(dl_dir)
    r3 = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(page3),
            api.FetchRequest(
                period_start=date(2026, 10, 1),
                period_end=date(2026, 11, 30),
                explicit_range=True,
                artifacts=("activity-statement-pdf",),
                skip_existing=True,
            ),
            stage_dir=stage_dir,
        )
    )
    assert r3.status == "ok" and page3.downloads == 0
    assert sorted(a.name for a in r3.artifacts) == [oct_name, nov_name]
