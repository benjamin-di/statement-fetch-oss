"""PayPal provider: Reports JSON endpoints driven through a scripted fake page (synthetic data only)."""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pdf_fixtures import make_pdf
from statement_fetch import api
from statement_fetch.providers import paypal

_CSV = (
    "﻿\"Date\",\"Time\",\"TimeZone\",\"Name\",\"Type\",\"Status\",\"Currency\",\"Gross\",\"Fee\",\"Net\","
    "\"Transaction ID\",\"Balance\",\"Balance Impact\"\r\n"
    "\"03/10/2099\",\"10:00:00\",\"CET\",\"Example Shop\",\"Payment\",\"Completed\",\"EUR\",\"-12.34\",\"0.00\","
    "\"-12.34\",\"0AB12345CD678901E\",\"87.66\",\"Debit\"\r\n"
).encode()
_PDF = make_pdf("paypal synthetic statement", min_bytes=70_000)  # several read chunks


_UTC = ZoneInfo("UTC")


def _statement_report(
    win: paypal.MonthWindow,
    status: str = "Available",
    *,
    tz: ZoneInfo = _UTC,
) -> dict[str, Any]:
    start, end = win.statement_dates(tz)
    return {
        "status": status,
        "format": "PDF",
        "start": start[:19] + ".000Z",
        "end": end[:19] + ".000Z",
        "files": [f"s3://bucket/MSR/CUSTOM/{win.year}/stmt-{win.period}.PDF"] if status == "Available" else [],
        "id": f"doc-{win.period}",
    }


def _activity_report(win: paypal.MonthWindow, status: str = "AVAILABLE") -> dict[str, Any]:
    return {
        "status": status,
        "format": "CSV",
        "start": f"{win.first_day.isoformat()} 00:00:00",
        "end": f"{win.last_day.isoformat()} 23:59:59",
        "files": [f"s3://bucket/DLOG/ONCE/{win.year}/act-{win.period}.CSV"] if status == "AVAILABLE" else [],
        "id": f"gen-{win.period}",
    }


class _FakePaypalPage:
    """Answers the provider's in-page expressions the way PayPal's Reports endpoints do."""

    def __init__(
        self,
        *,
        ready_after_polls: int = 0,
        tz: str = "UTC",
        signed_in: bool = True,
        accept_creates: int | None = None,
        max_in_progress: int | None = None,
    ) -> None:
        self.accept_creates = accept_creates
        self.max_in_progress = max_in_progress
        self.refused = 0
        self.url_now = "https://www.paypal.com/myaccount/summary"
        self.signed_in = signed_in
        self.tz = tz
        self.statements: list[dict[str, Any]] = []
        self.activity: list[dict[str, Any]] = []
        self.downloads = 0
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.ready_after_polls = ready_after_polls
        self._polls_since_create: dict[str, int] = {}
        self.buffers: dict[str, str] = {}
        self.sleeps = 0
        self.max_eval_chars = 0

    async def url(self) -> str:
        return self.url_now

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> None:
        self.url_now = url if self.signed_in else "https://www.paypal.com/signin?returnUri=x"

    async def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        for key in list(self._polls_since_create):
            self._polls_since_create[key] += 1

    def _mature(self) -> None:
        for rep in self.statements + self.activity:
            key = rep["id"]
            if key in self._polls_since_create and self._polls_since_create[key] >= self.ready_after_polls:
                if rep["format"] == "PDF":
                    rep.update(status="Available", files=[f"s3://bucket/MSR/CUSTOM/x/{key}.PDF"])
                else:
                    rep.update(status="AVAILABLE", files=[f"s3://bucket/DLOG/ONCE/x/{key}.CSV"])
                del self._polls_since_create[key]

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        if expression == paypal._READ_CHUNK_EXPR:
            buf = self.buffers.get(arg["key"])
            if buf is None:
                return None
            part = buf[arg["start"] : arg["start"] + arg["len"]]
            self.max_eval_chars = max(self.max_eval_chars, len(part))
            if arg["start"] + arg["len"] >= len(buf):
                del self.buffers[arg["key"]]
            return part
        path, body = arg["path"], arg["body"]
        if expression == paypal._FETCH_FILE_EXPR:
            self.downloads += 1
            names = body.get("files") or body.get("reportNames") or []
            data = _PDF if path == paypal._API_DOWNLOAD_STATEMENT else _CSV
            assert names and all(paypal._REPORT_FILE_RE.fullmatch(n) for n in names)
            key = f"k{len(self.buffers)}-{names[0]}"
            self.buffers[key] = base64.b64encode(data).decode()
            return {"ok": True, "key": key, "totalLen": len(self.buffers[key])}
        assert expression == paypal._API_EXPR
        assert "/reports/" in self.url_now
        self._mature()
        if path == paypal._API_LIST_STATEMENTS:
            return {"ok": True, "reports": [dict(r) for r in self.statements], "hasMore": False}
        if path == paypal._API_DLOG:
            return {"ok": True, "reports": [dict(r) for r in self.activity], "tz": self.tz}
        if path in (paypal._API_CREATE_STATEMENT, paypal._API_COMMON):
            busy = sum(1 for r in self.statements + self.activity if not r["files"])
            if (self.accept_creates is not None and len(self.created) >= self.accept_creates) or (
                self.max_in_progress is not None and busy >= self.max_in_progress
            ):
                self.refused += 1
                return {"ok": False, "error": "no_report_id", "shape": "array[1]:name,message message=An internal server error has occurred."}
            self.created.append((path, body))
            doc_id = f"new-{len(self.created)}"
            if path == paypal._API_CREATE_STATEMENT:
                fd = body["formdata"]
                self.statements.append(
                    {"status": "InProgress", "format": "PDF", "start": fd["startDate"][:19] + ".000Z",
                     "end": fd["endDate"][:19] + ".000Z", "files": [], "id": doc_id}
                )
            else:
                fd = body["formdata"]
                start = datetime.strptime(fd["start_date"], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
                end = datetime.strptime(fd["end_date"], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
                tz_obj = ZoneInfo(self.tz)
                first, last = paypal.today_in_tz(tz_obj, start), paypal.today_in_tz(tz_obj, end)
                self.activity.append(
                    {"status": "SUBMITTED", "format": "CSV", "start": f"{first} 00:00:00",
                     "end": f"{last} 23:59:59", "files": [], "id": doc_id}
                )
            self._polls_since_create[doc_id] = 0
            return {"ok": True, "id": doc_id}
        raise AssertionError(f"unexpected call {path}")


def _run(
    tmp_path: Path, page: _FakePaypalPage, *, start: date, end: date, today: date, **req_kw: Any
) -> tuple[api.Stage, str, api.FetchRequest]:
    now = req_kw.pop("now", None)
    prov = paypal.PaypalProvider(
        today_fn=lambda: today,
        poll_interval_s=0.0,
        clock=lambda: float(page.sleeps),
        now_fn=(lambda: now) if now is not None else None,
    )
    stage = api.Stage("paypal", tmp_path / "stage", spec=prov.spec, skip_existing=req_kw.get("skip_existing", False))
    req_kw.setdefault("artifacts", prov.spec.default_artifact_ids())
    req = api.FetchRequest(period_start=start, period_end=end, **req_kw)
    asyncio.run(prov.fetch(page, req, stage))
    stage.write_manifest(period_start=start, period_end=end, requested_artifacts=req.artifacts)
    return stage, stage.finalize(req.artifacts, req.period_start, req.period_end), req


def test_month_windows_match_what_the_paypal_pages_send() -> None:
    utc = ZoneInfo("UTC")
    oct_ = paypal.MonthWindow(2026, 10)
    assert oct_.statement_dates(utc) == ("2026-10-01T00:00:00.000Z", "2026-10-31T23:59:59.999Z")
    assert oct_.activity_dates(utc) == ("20261001000000", "20261031235959")

    # Also verify a DST-observing IANA zone (daylight saving starts in March, ends in October).
    cet = ZoneInfo("Europe/Berlin")
    assert oct_.statement_dates(cet) == ("2026-09-30T22:00:00.000Z", "2026-10-31T22:59:59.999Z")
    assert oct_.activity_dates(cet) == ("20260930220000", "20261031225959")
    nov = paypal.MonthWindow(2026, 11)
    assert nov.statement_dates(cet) == ("2026-10-31T23:00:00.000Z", "2026-11-30T22:59:59.999Z")
    assert paypal.MonthWindow(2026, 3).activity_dates(cet) == ("20260228230000", "20260331215959")
    assert paypal.today_in_tz(cet, datetime(2026, 12, 9, 23, 30, tzinfo=UTC)) == date(2026, 12, 10)
    assert [w.period for w in paypal.complete_months(date(2026, 10, 15), date(2026, 12, 9), date(2026, 12, 9))] == [
        "2026-10",
        "2026-11",
    ]


def test_paypal_reuses_ready_reports_and_downloads_both_artifacts(tmp_path: Path) -> None:
    page = _FakePaypalPage()
    for m in (10, 11):
        win = paypal.MonthWindow(2099, m)
        page.statements.append(_statement_report(win))
        page.activity.append(_activity_report(win))
    stage, status, _ = _run(tmp_path, page, start=date(2099, 10, 1), end=date(2099, 12, 9), today=date(2099, 12, 9))
    assert status == "ok"
    assert sorted(a.name for a in stage.artifacts) == [
        "paypal--activity_2099-10.csv",
        "paypal--activity_2099-11.csv",
        "paypal--statement_2099-10.pdf",
        "paypal--statement_2099-11.pdf",
    ]
    assert page.created == []  # nothing re-requested
    assert page.max_eval_chars <= paypal._CHUNK_CHARS and not page.buffers
    assert stage.coverage["statement-pdf"]["covered_to"] == "2099-11-30"
    assert stage.coverage["activity-csv"]["exhausted"] is True


def test_paypal_creates_missing_months_and_waits_for_them(tmp_path: Path) -> None:
    page = _FakePaypalPage(ready_after_polls=2)
    stage, status, _ = _run(tmp_path, page, start=date(2099, 9, 1), end=date(2099, 9, 30), today=date(2099, 12, 9))
    assert status == "ok"
    assert len(stage.artifacts) == 2
    stmt_body = next(b for p, b in page.created if p == paypal._API_CREATE_STATEMENT)
    assert stmt_body["formdata"]["startDate"] == "2099-09-01T00:00:00.000Z"
    assert stmt_body["formdata"]["file_format"] == "PDF" and stmt_body["formdata"]["type"] == "REQUEST"
    act_body = next(b for p, b in page.created if p == paypal._API_COMMON)
    assert act_body["apiType"] == "reportCreate" and act_body["formdata"]["filters"] == "BALANCE_IMPACTING"
    assert act_body["formdata"]["start_date"] == "20990901000000"


def test_paypal_keeps_going_when_paypal_refuses_new_reports(tmp_path: Path) -> None:
    page = _FakePaypalPage(accept_creates=1)
    page.activity.append(_activity_report(paypal.MonthWindow(2097, 12)))
    stage, status, _ = _run(tmp_path, page, start=date(2097, 12, 1), end=date(2099, 2, 28), today=date(2099, 12, 9))
    assert status == "partial"
    # Newest window was requested first; the refusal did not stop the run or the other artifact.
    assert [b["formdata"]["startDate"] for _, b in page.created] == ["2099-01-01T00:00:00.000Z"]
    names = sorted(a.name for a in stage.artifacts)
    assert names == ["paypal--activity_2097-12.csv", "paypal--statement_2099-01-01_to_2099-02-28.pdf"]
    assert {(s["artifact"], s["reason"]) for s in stage.skipped} == {
        ("statement-pdf", "create_refused:2097-12"),
        ("statement-pdf", "create_refused:2098-01-01_to_2098-12-31"),
        ("activity-csv", "create_refused:2098-01-01_to_2098-12-31"),
        ("activity-csv", "create_refused:2099-01-01_to_2099-02-28"),
    }
    assert stage.coverage["statement-pdf"]["exhausted"] is False


def test_paypal_paces_requests_to_the_reports_paypal_runs_at_once(tmp_path: Path) -> None:
    # PayPal works on about two requested reports at a time and refuses a third until one is done.
    page = _FakePaypalPage(ready_after_polls=2, max_in_progress=2)
    stage, status, _ = _run(tmp_path, page, start=date(2096, 6, 1), end=date(2099, 3, 31), today=date(2099, 12, 9))
    assert status == "ok"
    assert len(stage.artifacts) == 8  # 2096, 2097, 2098, Jan-Mar 2099 for both artifacts
    assert page.refused > 0 and len(page.created) == 8
    stmt_starts = [b["formdata"]["startDate"][:7] for p, b in page.created if p == paypal._API_CREATE_STATEMENT]
    assert stmt_starts == sorted(stmt_starts, reverse=True)  # newest first
    assert stage.skipped == ()


def test_paypal_leaves_unrequested_months_when_time_runs_out(tmp_path: Path) -> None:
    page = _FakePaypalPage(ready_after_polls=10_000, max_in_progress=2)
    stage, status, _ = _run(
        tmp_path, page, start=date(2096, 6, 1), end=date(2099, 3, 31), today=date(2099, 12, 9),
        artifacts=("statement-pdf",), options={"report_wait_s": "5"},
    )
    assert status == "partial"
    assert {s["reason"] for s in stage.skipped} == {
        "pending:2099-01-01_to_2099-03-31", "pending:2098-01-01_to_2098-12-31",
        "create_refused:2097-01-01_to_2097-12-31", "create_refused:2096-06-01_to_2096-12-31",
    }
    assert page.refused == 1  # no hammering while the first two are still in progress


def test_paypal_backfills_one_report_per_calendar_year(tmp_path: Path) -> None:
    page = _FakePaypalPage()
    stage, status, _ = _run(tmp_path, page, start=date(2098, 2, 1), end=date(2099, 7, 31), today=date(2099, 12, 9))
    assert status == "ok"
    assert sorted(a.name for a in stage.artifacts) == [
        "paypal--activity_2098-02-01_to_2098-12-31.csv",
        "paypal--activity_2099-01-01_to_2099-07-31.csv",
        "paypal--statement_2098-02-01_to_2098-12-31.pdf",
        "paypal--statement_2099-01-01_to_2099-07-31.pdf",
    ]
    stmt = [b["formdata"] for p, b in page.created if p == paypal._API_CREATE_STATEMENT]
    assert [(f["startDate"], f["endDate"]) for f in stmt] == [
        ("2099-01-01T00:00:00.000Z", "2099-07-31T23:59:59.999Z"),
        ("2098-02-01T00:00:00.000Z", "2098-12-31T23:59:59.999Z"),
    ]
    act = [b["formdata"] for p, b in page.created if p == paypal._API_COMMON]
    assert [(f["start_date"], f["end_date"]) for f in act][0] == ("20990101000000", "20990731235959")


def test_paypal_reuses_reports_paypal_already_has_and_requests_only_the_gaps(tmp_path: Path) -> None:
    page = _FakePaypalPage()
    page.statements.append(_statement_report(paypal.MonthWindow(2099, 3)))  # ready monthly statement
    stuck = _statement_report(paypal.MonthWindow(2099, 5), status="InProgress")
    stuck["created"] = "Dec 8, 2099T1:19:35 AM"  # a dead row from an earlier internal error
    page.statements.append(stuck)
    stage, status, _ = _run(
        tmp_path, page, start=date(2099, 1, 1), end=date(2099, 5, 31), today=date(2099, 12, 9),
        artifacts=("statement-pdf",), now=datetime(2099, 12, 9, 6, 0, tzinfo=UTC),
    )
    assert status == "ok"
    assert sorted(a.name for a in stage.artifacts) == [
        "paypal--statement_2099-01-01_to_2099-02-28.pdf",
        "paypal--statement_2099-03.pdf",
        "paypal--statement_2099-04-01_to_2099-05-31.pdf",
    ]
    assert len(page.created) == 2


def test_paypal_counts_months_inside_held_year_files_as_held(tmp_path: Path) -> None:
    page = _FakePaypalPage()
    stage, status, _ = _run(
        tmp_path, page, start=date(2098, 1, 1), end=date(2099, 2, 28), today=date(2099, 12, 9),
        existing_keys=(
            "paypal--statement_2098-01-01_to_2098-12-31.pdf",
            "paypal--activity_2098-01-01_to_2098-12-31.csv",
            "paypal--statement_2099-01.pdf",
        ),
    )
    assert status == "ok"
    assert sorted(a.name for a in stage.artifacts) == [
        "paypal--activity_2099-01-01_to_2099-02-28.csv",
        "paypal--statement_2099-02.pdf",
    ]
    held = {s["reason"] for s in stage.skipped}
    assert "already_held:paypal--statement_2098-01-01_to_2098-12-31.pdf" in held


def test_report_windows_read_back_from_paypal_rows() -> None:
    win = paypal.ReportWindow(paypal.MonthWindow(2098, 4), paypal.MonthWindow(2098, 11))
    start, end = win.statement_dates()
    row = {"format": "PDF", "start": start[:19] + ".000Z", "end": end[:19] + ".000Z"}
    assert paypal._report_window(row, statement=True) == win
    assert paypal._report_window({"start": "2098-04-01 00:00:00", "end": "2098-11-30 23:59:59"}, statement=False) == win
    assert paypal._report_window({"start": "2098-04-02 00:00:00", "end": "2098-11-30 23:59:59"}, statement=False) is None
    assert paypal._report_created_utc({"created": "Dec 10, 2026T1:19:35 AM"}, tz=ZoneInfo("UTC")) == datetime(
        2026, 12, 10, 1, 19, 35, tzinfo=UTC
    )
    assert paypal._report_created_utc({"created": "Dec 10, 2026T1:19:35 AM"}, tz=ZoneInfo("Europe/Berlin")) == datetime(
        2026, 12, 10, 0, 19, 35, tzinfo=UTC
    )


def test_paypal_leaves_slow_reports_for_the_next_run(tmp_path: Path) -> None:
    page = _FakePaypalPage(ready_after_polls=10_000)
    stage, status, req = _run(
        tmp_path, page, start=date(2099, 9, 1), end=date(2099, 9, 30), today=date(2099, 12, 9),
        options={"report_wait_s": "3"},
    )
    assert status == "partial"
    assert {s["reason"] for s in stage.skipped} == {"pending:2099-09"}
    created = len(page.created)
    # Next run: the reports still exist, so nothing is created twice.
    page.ready_after_polls = 0
    stage2, status2, _ = _run(tmp_path / "again", page, start=date(2099, 9, 1), end=date(2099, 9, 30), today=date(2099, 12, 9))
    assert status2 == "ok" and len(stage2.artifacts) == 2
    assert len(page.created) == created


def test_paypal_skips_the_month_in_progress_and_months_already_held(tmp_path: Path) -> None:
    page = _FakePaypalPage()
    stage, status, _ = _run(tmp_path, page, start=date(2099, 12, 1), end=date(2099, 12, 9), today=date(2099, 12, 9))
    # Nothing was checked, so the month stays open instead of counting as complete.
    assert status == "partial" and page.created == []
    assert {s["reason"] for s in stage.skipped} == {"not-issued:current-month"}

    page2 = _FakePaypalPage()
    stage2, status2, _ = _run(
        tmp_path / "held", page2, start=date(2099, 11, 1), end=date(2099, 11, 30), today=date(2099, 12, 9),
        existing_keys=("paypal--statement_2099-11.pdf", "paypal--activity_2099-11.csv"),
    )
    assert page2.created == [] and stage2.artifacts == ()
    assert all(s["reason"].startswith("already_held:") for s in stage2.skipped)


def test_paypal_timezone_option_and_mismatch_handling(tmp_path: Path) -> None:
    # Configured timezone matches account timezone -> succeeds with DST-aware UTC bounds.
    page_ny = _FakePaypalPage(tz="America/New_York")
    stage_ny, status_ny, _ = _run(
        tmp_path / "ny", page_ny, start=date(2099, 9, 1), end=date(2099, 9, 30), today=date(2099, 12, 9),
        options={"timezone": "America/New_York"},
    )
    assert status_ny == "ok" and len(stage_ny.artifacts) == 2

    # Mismatched account timezone vs configured option raises an actionable error.
    page = _FakePaypalPage(tz="America/New_York")
    with pytest.raises(paypal.PaypalApiError, match="--opt timezone=America/New_York"):
        _run(tmp_path, page, start=date(2099, 9, 1), end=date(2099, 9, 30), today=date(2099, 12, 9),
             artifacts=("activity-csv",))

    # Invalid IANA timezone name raises ValueError.
    with pytest.raises(ValueError, match="Unknown IANA timezone"):
        _run(tmp_path / "badtz", _FakePaypalPage(), start=date(2099, 9, 1), end=date(2099, 9, 30),
             today=date(2099, 12, 9), options={"timezone": "Mars/Olympus_Mons"})

    with pytest.raises(api.SessionClosedError):
        _run(tmp_path / "out", _FakePaypalPage(signed_in=False), start=date(2099, 9, 1), end=date(2099, 9, 30),
             today=date(2099, 12, 9))


def test_paypal_login_detection_and_endpoint_allowlist() -> None:
    prov = paypal.PaypalProvider()
    assert prov.is_post_login_url("https://www.paypal.com/myaccount/summary")
    assert prov.is_post_login_url("https://www.paypal.com/reports/dlog")
    assert not prov.is_post_login_url("https://www.paypal.com/signin?returnUri=%2Fmyaccount")
    assert not prov.is_post_login_url("https://www.paypal.com.evil.example/myaccount/summary")
    with pytest.raises(paypal.PaypalApiError, match="refusing"):
        asyncio.run(prov._api(_FakePaypalPage(), "/myaccount/transfer/send", {}, pick="created"))


def test_paypal_stops_waiting_inside_the_runners_time_budget(tmp_path: Path) -> None:
    # The hosted window drops a run's files when its saving limit passes, so the provider must hand
    # over what it has before then, sharing the budget between statements and activity.
    page = _FakePaypalPage(ready_after_polls=10_000, max_in_progress=2)
    stage, status, _ = _run(
        tmp_path, page, start=date(2099, 8, 1), end=date(2099, 9, 30), today=date(2099, 12, 9), time_budget_s=8.0,
    )
    assert status == "partial"
    assert page.sleeps <= 8  # one clock tick per poll in the fake
    assert {s["artifact"] for s in stage.skipped} == {"statement-pdf", "activity-csv"}


_NOVEMBER = dict(start=date(2026, 11, 1), end=date(2026, 11, 30), today=date(2026, 12, 1))
_YEAR = dict(start=date(2025, 1, 1), end=date(2025, 12, 31), today=date(2026, 12, 1))


@pytest.mark.parametrize("artifacts", [("statement-pdf",), ("statement-pdf", "activity-csv"), ("activity-csv",)])
@pytest.mark.parametrize("zone", ["America/New_York", "", "invalid zone"])
def test_paypal_checks_zone_before_any_report(tmp_path: Path, artifacts: tuple[str, ...], zone: str) -> None:
    page = _FakePaypalPage(tz=zone)
    with pytest.raises(paypal.PaypalApiError, match="time zone"):
        _run(tmp_path, page, **_NOVEMBER, artifacts=artifacts)
    assert not page.created and not page.downloads
    assert not list((tmp_path / "stage").iterdir())


def test_paypal_november_dst_and_reuse_preflight(tmp_path: Path) -> None:
    zone = "America/New_York"
    page = _FakePaypalPage(tz=zone)
    stage, status, _ = _run(tmp_path, page, **_NOVEMBER, options={"timezone": zone})
    assert status == "ok"
    pdf, csv = [body["formdata"] for _, body in page.created]
    assert (pdf["startDate"], pdf["endDate"]) == ("2026-11-01T04:00:00.000Z", "2026-12-01T04:59:59.999Z")
    assert (csv["start_date"], csv["end_date"]) == ("20261101040000", "20261201045959")
    assert all(a.meta["timezone"] == zone for a in stage.artifacts)
    with pytest.raises(paypal.PaypalApiError, match="--opt timezone=America/New_York"):
        _run(tmp_path, page, **_NOVEMBER, artifacts=("statement-pdf",), skip_existing=True)
    assert page.downloads == 2


@pytest.mark.parametrize("dates", [_NOVEMBER, _YEAR, {**_YEAR, "end": date(2026, 2, 28)}])
def test_paypal_reuses_months_and_ranges_without_portal_history(tmp_path: Path, dates: dict[str, date]) -> None:
    first, _, _ = _run(tmp_path, _FakePaypalPage(), **dates)
    for _ in range(2):
        page = _FakePaypalPage()
        stage, status, _req = _run(tmp_path, page, **dates, skip_existing=True)
        assert status == "ok"
        assert {a.name: a for a in stage.artifacts} == {a.name: a for a in first.artifacts}
        assert not page.created and not page.downloads


@pytest.mark.parametrize("dates", [_NOVEMBER, _YEAR])
@pytest.mark.parametrize("case", ["missing", "malformed", "legacy", "zone", "changed", "invalid", "symlink"])
def test_paypal_refuses_unverified_local_files(tmp_path: Path, dates: dict[str, date], case: str) -> None:
    first, _, _ = _run(tmp_path, _FakePaypalPage(), **dates)
    (first.root / ".statement-fetch-receipts.json").unlink(missing_ok=True)
    receipt = first.root / "manifest.json"
    record = json.loads(receipt.read_text())
    path = first.artifacts[0].path
    if case == "missing":
        receipt.unlink()
    elif case == "malformed":
        receipt.write_text("{")
    elif case == "legacy":
        record["artifacts"][0].pop("meta", None)
        receipt.write_text(json.dumps(record))
    elif case == "changed":
        path.write_bytes(_PDF.replace(b"000", b"111"))
    elif case == "invalid":
        path.write_bytes(b"invalid")
        record["artifacts"][0]["sha256"] = api.sha256_file(path)
        receipt.write_text(json.dumps(record))
    elif case == "symlink":
        target = path.rename(tmp_path / "target.pdf")
        path.symlink_to(target)
    before = path.read_bytes()
    zone = "America/New_York" if case == "zone" else "UTC"
    page = _FakePaypalPage(tz=zone)
    with pytest.raises(paypal.PaypalApiError, match="fresh"):
        _run(tmp_path, page, **dates, skip_existing=True, options={"timezone": zone})
    assert path.read_bytes() == before
    assert not page.created and not page.downloads


def test_paypal_never_reuses_a_broader_report(tmp_path: Path) -> None:
    _run(tmp_path, _FakePaypalPage(), **_YEAR)
    page = _FakePaypalPage()
    stage, status, _ = _run(tmp_path, page, **{**_YEAR, "end": date(2025, 1, 31)}, skip_existing=True)
    assert status == "ok" and page.downloads == 2
    assert {a.period for a in stage.artifacts} == {"2025-01"}


def test_paypal_retry_keeps_split_ranges_and_fills_only_the_missing_file(tmp_path: Path) -> None:
    page = _FakePaypalPage()
    page.statements.append(_statement_report(paypal.MonthWindow(2025, 3)))
    first, _, _ = _run(tmp_path, page, **_YEAR)
    assert len(first.artifacts) == 4
    missing = next(a for a in first.artifacts if a.period == "2025-03")
    missing.path.unlink()
    retry = _FakePaypalPage()
    stage, status, _ = _run(tmp_path, retry, **_YEAR, skip_existing=True)
    assert status == "ok" and retry.downloads == len(retry.created) == 1
    assert {a.name for a in stage.artifacts} == {a.name for a in first.artifacts}
    assert retry.created[0][1]["formdata"]["startDate"] == "2025-03-01T00:00:00.000Z"


def test_paypal_refuses_file_appearing_during_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "stage" / "paypal--statement_2026-11.pdf"
    other = _PDF.replace(b"000", b"111")
    download = paypal.PaypalProvider._download

    async def racing_download(*args: Any, **kwargs: Any) -> bytes:
        data = await download(*args, **kwargs)
        path.write_bytes(other)
        return data

    monkeypatch.setattr(paypal.PaypalProvider, "_download", racing_download)
    with pytest.raises((FileExistsError, paypal.PaypalApiError)):
        _run(tmp_path, _FakePaypalPage(), **_NOVEMBER, skip_existing=True)
    assert path.read_bytes() == other


def test_paypal_verifies_calendar_before_skipping_current_month(tmp_path: Path) -> None:
    # Already December in Berlin, still November in UTC.
    now = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
    provider = paypal.PaypalProvider(now_fn=lambda: now)
    page = _FakePaypalPage(tz="Europe/Berlin")
    req = api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))
    stage = api.Stage("paypal", tmp_path, spec=provider.spec)
    with pytest.raises(paypal.PaypalApiError, match="--opt timezone=Europe/Berlin"):
        asyncio.run(provider.fetch(page, req, stage))
    assert not stage.skipped and not page.created


def test_paypal_history_requires_closed_utc_statement_and_matching_extension() -> None:
    month = paypal.MonthWindow(2026, 11)
    row = _statement_report(month)
    for bad in (dict(row, created="Nov 29, 2026T1:19:35 AM"), dict(row, end=row["end"][:-1] + "+01:00")):
        assert paypal._pick_report([bad], month, statement=True) is None
    assert paypal._pick_report([dict(row, created="Dec 1, 2026T12:00:00 AM")], month, statement=True)
    assert paypal.held_range_months(["paypal--statement_2025-01-01_to_2025-12-31.csv"], "statement") == {}


@pytest.mark.parametrize("case", ["duplicate", "wrong-path", "bad-csv", "receipt-link", "changed-csv"])
def test_paypal_runner_preserves_manifest_when_second_artifact_fails(tmp_path: Path, case: str) -> None:
    class Host:
        name = "fake"
        target_kind = "web"

        async def open(self, target: Any, *, timeout_s: float = 60.0) -> _FakePaypalPage:
            return page

        async def close(self) -> None:
            pass

    provider = paypal.PaypalProvider(today_fn=lambda: _YEAR["today"])
    req = api.FetchRequest(
        period_start=_YEAR["start"], period_end=_YEAR["end"],
        artifacts=provider.spec.default_artifact_ids(), explicit_range=True, skip_existing=True,
    )
    page = _FakePaypalPage()
    first = asyncio.run(api.run_async_fetch(provider, Host(), req, stage_dir=tmp_path))
    assert first.status == "ok" and first.manifest_path
    (tmp_path / ".statement-fetch-receipts.json").unlink(missing_ok=True)
    receipt = first.manifest_path
    csv = first.artifacts[1].path
    payload = json.loads(receipt.read_text())
    if case == "duplicate":
        payload["artifacts"].append(payload["artifacts"][1])
        receipt.write_text(json.dumps(payload))
    elif case == "wrong-path":
        payload["artifacts"][1]["path"] = "../other.csv"
        receipt.write_text(json.dumps(payload))
    elif case == "receipt-link":
        target = receipt.rename(tmp_path / "other.json")
        receipt.symlink_to(target)
    elif case == "bad-csv":
        csv.write_bytes(b"invalid")
    else:
        csv.write_bytes(_CSV + b"\n")
    before = receipt.read_bytes(), csv.read_bytes()
    page = _FakePaypalPage()
    retry = asyncio.run(api.run_async_fetch(provider, Host(), req, stage_dir=tmp_path))
    assert retry.status == "error" and "fresh" in str(retry.errors)
    assert not page.created and not page.downloads and not retry.artifacts
    assert (receipt.read_bytes(), csv.read_bytes()) == before


@pytest.mark.parametrize("contents", [b"broken", _PDF + b"\n"])
def test_expected_digest_prevents_reuse_or_removal_of_changed_file(tmp_path: Path, contents: bytes) -> None:
    stage = api.Stage("paypal", tmp_path, spec=paypal.PaypalProvider.spec, skip_existing=True)
    path = tmp_path / "paypal--statement_2026-11.pdf"
    path.write_bytes(_PDF)
    expected = api.sha256_file(path)
    path.write_bytes(contents)
    assert stage.reuse_existing(
        path.name, artifact_id="statement-pdf", kind="statement", period="2026-11", expected_sha256=expected,
    ) is None
    assert not stage.artifacts and path.read_bytes() == contents
