"""Contract and regression tests for the public OSS core (`api`, `page`, `cli`, `DirectorySink`, `ExampleBankProvider`, `demo`)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import stat
import time
import urllib.request
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

import pytest
from pypdf import PdfReader

import statement_fetch
from statement_fetch import _playwright, _runner, _validators, api, cli, demo
from statement_fetch.providers.example_bank import ExampleBankProvider
from statement_fetch.sinks.directory import DirectorySink

SAMPLE_CSV = b"Date,Description,Amount,Currency,Balance\n2026-11-30,PAYROLL,1000.00,USD,2500.00\n"
HEADER_ONLY_CSV = b"Date,Description,Amount,Currency,Balance\n"
SAMPLE_PDF = demo.DEMO_PDF


class _FakeLocator:
    def __init__(self, fake_page: _FakePage, selector: str) -> None:
        self._page = fake_page
        self._selector = selector

    def first(self) -> _FakeLocator:
        return self

    def nth(self, index: int) -> _FakeLocator:
        return self

    async def count(self) -> int:
        if self._selector == '[data-testid="dashboard-ready"]':
            return 1 if self._page.logged_in else 0
        if self._selector == '[data-testid="logout-button"]':
            return 1
        return 0

    async def click(self, *, timeout_ms: int = 10_000, force: bool = False) -> None:
        self._page.clicks.append(self._selector)
        if self._selector == '[data-testid="logout-button"]':
            self._page.logged_off = True

    async def fill(self, value: str, *, timeout_ms: int = 10_000) -> None:
        pass

    async def select_option(self, value: str, *, timeout_ms: int = 10_000) -> None:
        pass

    async def press(self, key: str, *, timeout_ms: int = 5_000) -> None:
        pass

    async def inner_text(self, *, timeout_ms: int = 5_000) -> str:
        return ""

    async def get_attribute(self, name: str, *, timeout_ms: int = 5_000) -> str | None:
        return None


class _FakeKeyboard:
    async def press(self, key: str) -> None:
        pass

    async def type(self, text: str) -> None:
        pass


class _FakePage:
    def __init__(self, tmp_dir: Path, *, logged_in: bool = True, hang_download: bool = False) -> None:
        self._tmp_dir = tmp_dir
        self.logged_in = logged_in
        self.hang_download = hang_download
        self.logged_off = False
        self.clicks: list[str] = []
        self._kb = _FakeKeyboard()

    @property
    def keyboard(self):
        return self._kb

    async def url(self) -> str:
        return "https://demo.example-bank.invalid/dashboard" if self.logged_in else "https://demo.example-bank.invalid/login"

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> None:
        pass

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        return None

    def locator(self, selector: str):
        return _FakeLocator(self, selector)

    def frame_locator(self, selector: str):
        return self

    async def wait_for_selector(self, selector: str, *, timeout_ms: int = 15_000) -> None:
        pass

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(0)

    async def download(self, trigger, *, suffixes=(), timeout_s=30.0) -> Path:
        if self.hang_download:
            await asyncio.sleep(60)
        if ".csv" in suffixes:
            p = self._tmp_dir / "raw-txns.csv"
            p.write_bytes(SAMPLE_CSV)
            return p
        p = self._tmp_dir / "raw-stmt.pdf"
        p.write_bytes(SAMPLE_PDF)
        return p

    async def fetch_bytes(self, url: str, *, same_origin_only: bool = True, timeout_s=45.0, max_bytes=32 * 1024 * 1024):
        return await _runner.fetch_same_origin_bytes(
            self,
            url,
            allowed_hosts=("demo.example-bank.invalid",),
            same_origin_only=same_origin_only,
            timeout_s=timeout_s,
            max_bytes=max_bytes,
        )


class _FakeHost:
    name = "fake"
    target_kind = "web"

    def __init__(self, fake_page: _FakePage, *, live_view_url: str = "") -> None:
        self.fake_page = fake_page
        self.live_view_url = live_view_url
        self.closed = False
        self.opened_url = ""
        self.opened_hosts: tuple[str, ...] = ()

    async def open(self, target: api.WebTarget):
        self.opened_url = target.login_url
        self.opened_hosts = target.allowed_hosts
        return self.fake_page

    async def close(self) -> None:
        self.closed = True


def test_example_bank_end_to_end_portable_manifest_and_directory_sink(tmp_path: Path):
    dl_tmp = tmp_path / "dl"
    dl_tmp.mkdir()
    fake_page = _FakePage(dl_tmp)
    host = _FakeHost(fake_page, live_view_url="https://lv.example.test/view")
    provider = ExampleBankProvider()
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("csv", "pdf"),
    )
    stages: list[str] = []
    live_views: list[str] = []
    stage_dir = tmp_path / "stage"
    result = asyncio.run(
        api.run_async_fetch(
            provider,
            host,
            req,
            stage_dir=stage_dir,
            on_stage=stages.append,
            on_live_view=live_views.append,
        )
    )
    assert result.ok is True
    assert result.status == "ok"
    assert len(result.artifacts) == 2
    assert fake_page.logged_off is True
    assert host.closed is True
    assert stages == ["opening", "login_waiting", "downloading", "validating", "logoff"]
    assert live_views == ["https://lv.example.test/view"]
    assert result.manifest_path is not None and result.manifest_path.is_file()

    # Files are created with 0o600 permissions
    for art in result.artifacts:
        assert stat.S_IMODE(art.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(result.manifest_path.stat().st_mode) == 0o600

    # Manifest uses portable relative paths (no absolute local paths leaked)
    m_path, manifest = api.load_manifest(result.manifest_path)
    assert "stage_dir" not in manifest
    assert all(not Path(a["path"]).is_absolute() for a in manifest["artifacts"])

    # Re-running with skip_existing=True against the same stage_dir reuses existing files and keeps manifest complete
    req_skip = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        artifacts=("csv", "pdf"),
        skip_existing=True,
    )
    res_skip = asyncio.run(api.run_async_fetch(provider, _FakeHost(_FakePage(dl_tmp)), req_skip, stage_dir=stage_dir))
    assert res_skip.ok is True and res_skip.status == "ok" and len(res_skip.artifacts) == 2

    # DirectorySink verifies SHA-256, creates 0o600 files, and writes a verifiable immutable receipt
    export_dir = tmp_path / "exported"
    sink = DirectorySink()
    sres = sink.deliver(m_path, config={"dir": str(export_dir)}, dry_run=False)
    assert sres.ok is True
    assert len(sres.delivered) == 2
    written_m = Path(sres.details["manifest_path"])
    assert written_m.is_file() and written_m.parent == export_dir and written_m.name.startswith("manifest-")
    assert stat.S_IMODE(written_m.stat().st_mode) == 0o600
    for name in sres.delivered:
        assert stat.S_IMODE((export_dir / name).stat().st_mode) == 0o600

    # Delivered receipt round-trips through verify_manifest_artifacts and `upload --local-only`
    v_receipt = api.verify_manifest_artifacts(written_m)
    assert v_receipt["ok"] is True and v_receipt["verified"] == 2
    assert cli.main(["upload", str(written_m), "--local-only", "--json"]) == 0

    # Re-delivering identical files skips cleanly (idempotent)
    sres2 = sink.deliver(m_path, config={"dir": str(export_dir)}, dry_run=False)
    assert sres2.ok is True
    assert len(sres2.skipped) == 2


def test_post_login_timeout_preserves_partial_artifacts_and_timings(tmp_path: Path):
    """P1 regression: asyncio.TimeoutError inside provider.fetch() must NOT be misclassified as login_timeout."""

    class _PartialTimeoutProvider:
        spec = api.ProviderSpec(
            id="partial-to",
            display_name="Partial Timeout",
            target=api.WebTarget(
                login_url="https://sample.invalid/login",
                allowed_hosts=("sample.invalid",),
            ),
            artifacts=(
                api.ArtifactSpec(id="csv", validator=api.validate_csv),
                api.ArtifactSpec(id="pdf", validator=api.validate_pdf),
            ),
        )

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            stage.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="first.csv")
            raise asyncio.TimeoutError("second artifact timed out")

        async def logoff(self, pg: api.Page) -> None:
            pass

    res = asyncio.run(
        api.run_async_fetch(
            _PartialTimeoutProvider(),
            _FakeHost(_FakePage(tmp_path)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)),
            stage_dir=tmp_path / "stage",
        )
    )
    assert res.status == "partial"
    assert res.manifest_path is not None and res.manifest_path.is_file()
    assert len(res.artifacts) == 1 and res.artifacts[0].name == "first.csv"
    assert "open" in res.timings_s and "login" in res.timings_s and "total" in res.timings_s

    # Genuine login timeout STILL returns login_timeout and preserves open/login timings
    res_lt = asyncio.run(
        api.run_async_fetch(
            ExampleBankProvider(),
            _FakeHost(_FakePage(tmp_path, logged_in=False)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), login_timeout_s=0.5),
            poll_interval=0.05,
        )
    )
    assert res_lt.status == "login_timeout"
    assert res_lt.stage_dir is None
    assert "open" in res_lt.timings_s and "login" in res_lt.timings_s


def test_concurrent_directory_sink_deliveries_preserve_all_manifests(tmp_path: Path):
    """P1 regression: concurrent DirectorySink deliveries never drop manifest records."""
    dest = tmp_path / "archive"
    manifests: list[Path] = []
    for idx in range(4):
        st = api.Stage("example-bank", stage_dir=tmp_path / f"st-{idx}", spec=ExampleBankProvider().spec)
        st.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period=f"2026-0{idx + 1}", filename=f"stmt-0{idx + 1}.csv")
        manifests.append(st.write_manifest())

    sink = DirectorySink()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda mp: sink.deliver(mp, config={"dir": str(dest)}), manifests))

    assert all(r.ok for r in results)
    written = list(dest.glob("manifest-*.json"))
    assert len(written) == 4
    recorded_names = {
        a["name"]
        for mf in written
        for a in json.loads(mf.read_text(encoding="utf-8"))["artifacts"]
    }
    assert recorded_names == {"stmt-01.csv", "stmt-02.csv", "stmt-03.csv", "stmt-04.csv"}
    assert all(api.verify_manifest_artifacts(mf)["ok"] for mf in written)

    # Provider named "manifest" must not fail with Reserved staged filename
    st_m = api.Stage("manifest", stage_dir=tmp_path / "st-manifest")
    st_m.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="m.csv")
    mp_m = st_m.write_manifest()
    assert sink.deliver(mp_m, config={"dir": str(tmp_path / "archive-m")}).ok is True


def test_cancel_during_download_and_exception_handling(tmp_path: Path):
    dl_tmp = tmp_path / "dl"
    dl_tmp.mkdir()
    fake_page = _FakePage(dl_tmp, hang_download=True)
    host = _FakeHost(fake_page)
    provider = ExampleBankProvider()
    req = api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))

    async def _run_and_cancel():
        task = asyncio.create_task(api.run_async_fetch(provider, host, req, stage_dir=tmp_path / "stage"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run_and_cancel())
    assert fake_page.logged_off is True
    assert host.closed is True

    # Cancellation during logoff MUST still call host.close()
    logoff_started = asyncio.Event()

    class _SlowLogoffProvider(ExampleBankProvider):
        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            return None

        async def logoff(self, pg: api.Page) -> None:
            logoff_started.set()
            await asyncio.sleep(60)

    host_lo = _FakeHost(_FakePage(dl_tmp))

    async def _cancel_during_logoff():
        t = asyncio.create_task(api.run_async_fetch(_SlowLogoffProvider(), host_lo, req, stage_dir=tmp_path / "st-lo"))
        await logoff_started.wait()
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(_cancel_during_logoff())
    assert host_lo.closed is True

    # Unwritable stage_dir (file blocking directory) returns structured error instead of raw traceback
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    res_unwritable = asyncio.run(api.run_async_fetch(provider, _FakeHost(_FakePage(dl_tmp)), req, stage_dir=blocker))
    assert res_unwritable.status == "error" and res_unwritable.ok is False

    # Host open failure returns structured FetchResult(status="error") and cleans empty auto stage
    class _FailingHost:
        name = "failing"
        target_kind = "web"
        closed = False

        async def open(self, target: api.WebTarget):
            raise RuntimeError("browser launch failed")

        async def close(self) -> None:
            self.closed = True

    fh = _FailingHost()
    res = asyncio.run(api.run_async_fetch(provider, fh, req))
    assert res.status == "error"
    assert res.ok is False
    assert res.stage_dir is None
    assert "browser launch failed" in res.errors[0]
    assert fh.closed is True


def test_registry_instantiates_classes_and_rejects_duplicates():
    reg = api.PluginRegistry()
    reg.discover_entry_points()
    sink = reg.get_sink("dir")
    assert isinstance(sink, DirectorySink)
    prov = reg.get_provider("example-bank")
    assert isinstance(prov, ExampleBankProvider)

    with pytest.raises(api.DuplicatePluginError):
        reg.register_provider(ExampleBankProvider())
    with pytest.raises(api.DuplicatePluginError):
        reg.register_sink(DirectorySink())


def test_stage_hygiene_validators_and_filename_sanitizer(tmp_path: Path):
    old_umask = os.umask(0o022)
    try:
        safe = api.sanitize_filename("明細.pdf")
        assert safe.endswith(".pdf") and safe != "pdf"
        with pytest.raises(ValueError):
            api.sanitize_filename("manifest.json")

        # Header-only CSV is valid (0 rows)
        csv_p = tmp_path / "quiet.csv"
        csv_p.write_bytes(HEADER_ONLY_CSV)
        vres = api.validate_csv(csv_p)
        assert vres.valid is True and vres.rows == 0

        # Stage.add_bytes + rename_artifact + meta_updates + ArtifactSpec.aliases
        spec = api.ProviderSpec(
            id="sample",
            display_name="Sample",
            target=api.WebTarget(
                login_url="https://sample.invalid/login",
                allowed_hosts=("sample.invalid",),
            ),
            artifacts=(
                api.ArtifactSpec(id="nav-csv", default=True, aliases=("csv", "nav"), validator=api.validate_csv),
                api.ArtifactSpec(id="monthly", default=False, aliases=("pdf",), validator=api.validate_pdf),
            ),
        )
        assert spec.resolve_artifacts(("csv",)) == ("nav-csv",)
        assert spec.resolve_artifacts(("all",)) == ("nav-csv", "monthly")

        st = api.Stage("sample", stage_dir=tmp_path / "bytes-stage", spec=spec)
        art = st.add_bytes(SAMPLE_CSV, artifact_id="nav-csv", kind="nav", period="2026-11-30", filename="raw.csv")
        assert art.valid is True and art.path.is_file()
        assert stat.S_IMODE(art.path.stat().st_mode) == 0o600
        renamed = st.rename_artifact("raw.csv", "sample-123456-nav_2026-11-30.csv", meta_updates={"account": "123456"})
        assert renamed is not None and renamed.meta["account"] == "123456" and renamed.path.is_file()
        assert not (tmp_path / "bytes-stage" / "raw.csv").exists()
    finally:
        os.umask(old_umask)


def test_cli_validation_doctor_inspect_and_upload_envelopes(tmp_path: Path, monkeypatch, capsys):
    # 1) Unknown sink / missing --sink-dir / unknown artifact all return structured usage_error JSON
    for argv in (
        ["fetch", "example-bank", "--upload", "--sink", "nonexistent", "--json"],
        ["fetch", "example-bank", "--upload", "--sink", "dir", "--json"],
        ["fetch", "example-bank", "--artifacts", "bogus", "--dry-run", "--json"],
    ):
        rc = cli.main(argv)
        assert rc == 2
        assert json.loads(capsys.readouterr().out)["status"] == "usage_error"

    # 2) inspect uses the exact same strict validators as Stage (HTML-as-CSV & truncated PDF fail!)
    html_csv = tmp_path / "bad.csv"
    html_csv.write_text("<html><body>error</body></html>", encoding="utf-8")
    trunc_pdf = tmp_path / "trunc.pdf"
    trunc_pdf.write_bytes(b"%PDF-1.4\n" + b"x" * 200)
    assert cli.main(["inspect", str(html_csv), str(trunc_pdf), "--json"]) == 1
    insp_out = json.loads(capsys.readouterr().out)
    assert insp_out["ok"] is False
    assert all(not f["valid"] for f in insp_out["files"])

    # 3) upload rejects nonexistent path instead of silently skipping, and wraps corrupt manifest in JSON envelope
    stage = api.Stage("example-bank", stage_dir=tmp_path / "st", spec=ExampleBankProvider().spec)
    stage.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="transactions", period="2026-11", filename="ex.csv")
    stage.write_manifest()
    assert cli.main(["upload", str(stage.root), str(tmp_path / "missing"), "--local-only", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"

    # --local-only catches tampered/missing artifact SHA-256 and valid:false artifacts
    assert cli.main(["upload", str(stage.root), "--local-only", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    (stage.root / "ex.csv").write_bytes(b"tampered,data\n1,2\n")
    assert cli.main(["upload", str(stage.root), "--local-only", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    bad_stage = api.Stage("example-bank", stage_dir=tmp_path / "invalid-st", spec=ExampleBankProvider().spec)
    bad_stage.add_bytes(b"<html>not csv</html>", artifact_id="csv", kind="transactions", period="2026-11", filename="bad.csv")
    bad_stage.write_manifest()
    assert cli.main(["upload", str(bad_stage.root), "--local-only", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # Corrupt manifest JSON returns structured JSON error (not raw traceback)
    bad_dir = tmp_path / "corrupt"
    bad_dir.mkdir()
    (bad_dir / "manifest.json").write_text("{not-json", encoding="utf-8")
    assert cli.main(["upload", str(bad_dir), "--sink", "dir", "--sink-dir", str(tmp_path / "out"), "--json"]) == 1
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False and err_out["results"][0]["status"] == "error"

    # 4) doctor never leaks STATEMENT_FETCH_UPLOAD_URL and doesn't require ~/Downloads
    monkeypatch.setenv("STATEMENT_FETCH_UPLOAD_URL", "https://" + "u" + ":" + "tok" + "@sink.example.invalid/upload")
    monkeypatch.setattr(cli, "check_playwright_available", lambda: {"ok": True, "package": "playwright", "executable": "/bin/chromium"})
    assert cli.main(["doctor", "--json"]) == 0
    doc_raw = capsys.readouterr().out
    assert "tok" not in doc_raw and "sink.example.invalid" not in doc_raw
    assert json.loads(doc_raw)["ok"] is True

    # 5) Live CLI fetch + dir sink end-to-end
    dl_tmp = tmp_path / "cli-dl"
    dl_tmp.mkdir()
    monkeypatch.setattr(api, "PlaywrightHost", lambda **kw: _FakeHost(_FakePage(dl_tmp)))
    export_dir = tmp_path / "cli-export"
    assert cli.main([
        "fetch", "example-bank",
        "--output-dir", str(tmp_path / "cli-stage"),
        "--upload", "--sink", "dir", "--sink-dir", str(export_dir),
        "--json",
    ]) == 0
    res_ok = json.loads(capsys.readouterr().out)
    assert res_ok["ok"] is True and len(res_ok["files"]) == 2 and res_ok["sink"]["ok"] is True
    assert list(export_dir.glob("manifest-*.json"))


def test_demo_server_serves_login_dashboard_and_downloads():
    with demo.run_demo_server() as base_url:
        with urllib.request.urlopen(f"{base_url}/login", timeout=5) as resp:
            assert resp.status == 200 and b"Example Bank" in resp.read()
        with urllib.request.urlopen(f"{base_url}/download/checking.csv", timeout=5) as resp:
            assert resp.read() == demo.DEMO_CSV
        with urllib.request.urlopen(f"{base_url}/download/checking.pdf", timeout=5) as resp:
            raw = resp.read()
            assert raw == demo.DEMO_PDF
            statement = PdfReader(BytesIO(raw), strict=True)
            assert len(statement.pages) == 1
            text = statement.pages[0].extract_text()
            assert "Example Bank" in text
            assert "November 2026" in text
            assert "2,500.00" in text


def test_fetch_same_origin_bytes_guards_hosts_and_protocol_relative(tmp_path: Path):
    for bad in (
        "https://evil.example/steal.pdf",
        "//evil.example/steal.pdf",
        "/\\evil.example/steal.pdf",
        "https://evil.example\\.example-bank.test/steal.pdf",
        "/path\r\nEvil: 1",
    ):
        with pytest.raises(ValueError):
            asyncio.run(
                _runner.fetch_same_origin_bytes(
                    _FakePage(tmp_path),
                    bad,
                    allowed_hosts=("example-bank.test",),
                )
            )


def test_v1_public_exports_accounts_and_meta_round_trip(tmp_path: Path):
    assert statement_fetch.PlaywrightHost is api.PlaywrightHost
    assert statement_fetch.run_async_fetch is api.run_async_fetch
    assert statement_fetch.run_async_accounts is api.run_async_accounts
    assert statement_fetch.AccountsProvider is api.AccountsProvider
    assert statement_fetch.LoginTimeoutError is api.LoginTimeoutError

    events: list[str] = []

    class _AcctProvider:
        spec = api.ProviderSpec(
            id="acct-demo",
            display_name="Acct Demo",
            target=api.WebTarget(
                login_url="https://demo.example-bank.invalid/login",
                allowed_hosts=("demo.example-bank.invalid",),
            ),
            artifacts=(api.ArtifactSpec(id="csv", validator=api.validate_csv),),
            options=(
                api.OptionSpec(name="base_url", type="str", default=""),
                api.OptionSpec(name="include_closed", type="bool", default=False),
            ),
            supports_accounts=True,
        )

        def resolve_target(self, req: api.FetchRequest | api.AccountsRequest) -> api.WebTarget:
            custom = str(req.options.get("base_url") or "")
            if custom:
                return api.WebTarget(login_url=f"{custom}/login", allowed_hosts=("127.0.0.1",))
            assert isinstance(self.spec.target, api.WebTarget)
            return self.spec.target

        async def is_logged_in(self, pg: api.Page) -> bool:
            events.append("is_logged_in")
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            return None

        async def accounts(self, pg: api.Page, req: api.AccountsRequest) -> list[api.AccountInfo]:
            events.append(f"accounts:{req.options.get('include_closed')}")
            return [api.AccountInfo(id="acct-1", label="Checking", currency="USD")]

        async def logoff(self, pg: api.Page) -> None:
            events.append("logoff")

    prov = _AcctProvider()
    assert isinstance(prov, api.AccountsProvider)
    assert isinstance(prov, api.TargetResolvingProvider)
    host = _FakeHost(_FakePage(tmp_path))
    accts = asyncio.run(
        api.run_async_accounts(
            prov,
            host,
            api.AccountsRequest(options={"base_url": "http://127.0.0.1:9999", "include_closed": True}),
        )
    )
    assert len(accts) == 1 and accts[0].id == "acct-1"
    assert host.opened_url == "http://127.0.0.1:9999/login" and host.opened_hosts == ("127.0.0.1",)
    assert events == ["is_logged_in", "accounts:True", "logoff"]


def test_validate_fetch_request_enforces_option_choices_and_example_bank_rejects_bad_base_url():
    prov = ExampleBankProvider()
    bad_opt_req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        options={"account": "not-a-valid-choice"},
    )
    with pytest.raises(ValueError, match="Invalid option 'account'"):
        api.validate_fetch_request(prov, bad_opt_req)

    creds_url = "https://" + "u" + ":" + "p" + "@demo.example-bank.invalid"
    for bad_url in (
        "not-a-url",
        "http://evil.example",
        "https://evil.example",
        creds_url,
        "https://@demo.example-bank.invalid",
        "https://demo.example-bank.invalid/?x=1",
        "ftp://demo.example-bank.invalid",
    ):
        bad_url_req = api.FetchRequest(
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            options={"base_url": bad_url},
        )
        with pytest.raises(ValueError):
            prov.resolve_target(bad_url_req)


def test_provider_spec_to_dict_and_cli_providers_json(capsys):
    spec = ExampleBankProvider().spec
    data = spec.to_dict()
    assert data["id"] == "example-bank"
    assert data["display_name"] == spec.display_name
    assert data["runner"] == "browser"
    assert data["allowed_hosts"] == list(spec.allowed_hosts)
    assert isinstance(data["artifacts"], list) and len(data["artifacts"]) == len(spec.artifacts)
    assert all("validator" not in a for a in data["artifacts"])
    by_aid = {a["id"]: a for a in data["artifacts"]}
    assert by_aid["csv"]["category"] == "data_export"
    assert by_aid["csv"]["format"] == "csv"
    assert by_aid["csv"]["gate"] == ""
    assert by_aid["pdf"]["category"] == "statement"
    assert by_aid["pdf"]["format"] == "pdf"
    assert by_aid["pdf"]["gate"] == ""
    assert isinstance(data["options"], list)
    assert isinstance(data["supports_accounts"], bool)

    rc = cli.main(["providers", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    ex = next(p for p in payload["providers"] if p["id"] == "example-bank")
    assert ex == data


def test_artifact_spec_catalog_fields_defaults_and_validation():
    default_art = api.ArtifactSpec(id="custom")
    assert default_art.category == "other"
    assert default_art.format == ""
    assert default_art.gate == ""

    # Pre-existing 11-field positional construction stays backward-compatible
    pos_art = api.ArtifactSpec(
        "x",
        True,
        "desc",
        None,
        ("alias1",),
        "range",
        "monthly",
        180,
        90,
        False,
        True,
    )
    assert pos_art.id == "x"
    assert pos_art.max_lookback_days == 180
    assert pos_art.max_span_days == 90
    assert pos_art.content_addressed is False
    assert pos_art.archive is True
    assert pos_art.category == "other"
    assert pos_art.format == ""
    assert pos_art.gate == ""

    # Category and gate closed sets are exported from statement_fetch.api
    assert "statement" in api.VALID_ARTIFACT_CATEGORIES
    assert "confirmation" in api.VALID_ARTIFACT_GATES

    # Open format token shape accepts standard and third-party formats (e.g. OFX, MT940)
    for fmt in ("", "pdf", "csv", "xlsx", "xls", "json", "xml", "html", "zip", "ofx", "mt940", "xls_html"):
        assert api.ArtifactSpec(id="ok", format=fmt).format == fmt

    for bad_fmt in ("PDF", "pdf/a", "a-b", "_pdf", "a" * 17, "csv "):
        with pytest.raises(ValueError, match="Invalid artifact format"):
            api.ArtifactSpec(id="bad-fmt", format=bad_fmt)
    with pytest.raises(ValueError, match="Invalid artifact category"):
        api.ArtifactSpec(id="bad-cat", category="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid artifact gate"):
        api.ArtifactSpec(id="bad-gate", gate="sms")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid artifact period_mode"):
        api.ArtifactSpec(id="bad-pm", period_mode="weekly")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid artifact cadence"):
        api.ArtifactSpec(id="bad-cad", cadence="weekly")  # type: ignore[arg-type]


def test_validate_zip_bounds_traversal_and_inspect(tmp_path: Path):
    import stat
    import zipfile

    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr("stmt.pdf", b"%PDF-1.4 ok\n%%EOF\n")
        zf.writestr("txns.csv", b"date,amount\n2026-11-01,10.00\n")
    res = api.validate_zip(good)
    assert res.valid is True and res.kind == "zip" and res.rows == 2
    insp = _validators.inspect_generic_file(good)
    assert insp.valid is True and insp.kind == "zip" and insp.rows == 2

    # Not a zip
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    assert api.validate_zip(bad).valid is False
    assert _validators.inspect_generic_file(bad).valid is False

    # Empty zip
    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w"):
        pass
    assert api.validate_zip(empty).valid is False

    # Traversal member
    trav = tmp_path / "trav.zip"
    with zipfile.ZipFile(trav, "w") as zf:
        zf.writestr("../escape.pdf", b"%PDF-1.4")
    vres = api.validate_zip(trav)
    assert vres.valid is False and "unsafe" in vres.error

    # Symlink member rejected
    sym = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym, "w") as zf:
        zi = zipfile.ZipInfo("link.pdf")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    sres = api.validate_zip(sym)
    assert sres.valid is False and "symlink" in sres.error

    # Absolute / Windows drive member
    win_trav = tmp_path / "win.zip"
    with zipfile.ZipFile(win_trav, "w") as zf:
        zf.writestr("C:/evil.pdf", b"%PDF-1.4")
    assert api.validate_zip(win_trav).valid is False

    # Max entries cap
    many = tmp_path / "many.zip"
    with zipfile.ZipFile(many, "w") as zf:
        for i in range(5):
            zf.writestr(f"f{i}.txt", b"x")
    assert api.validate_zip(many, max_entries=3).valid is False

    # Max uncompressed size cap
    big = tmp_path / "big.zip"
    with zipfile.ZipFile(big, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.txt", b"A" * 4096)
    assert api.validate_zip(big, max_uncompressed_bytes=1024).valid is False


def test_fetch_bytes_same_origin_false_requires_allowed_hosts():
    class _DummyPage:
        async def evaluate(self, expression, arg=None, *, timeout_s=60.0):
            raise AssertionError("should fail closed before evaluate")

    with pytest.raises(ValueError, match="allowed_hosts"):
        asyncio.run(_runner.fetch_same_origin_bytes(_DummyPage(), "https://api.example.invalid/doc", same_origin_only=False))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="disallowed"):
        asyncio.run(
            _runner.fetch_same_origin_bytes(
                _DummyPage(),  # type: ignore[arg-type]
                "https://evil.example.invalid/doc",
                allowed_hosts=("api.example.invalid",),
                same_origin_only=False,
            )
        )


def test_pre_public_v1_audit_regressions(tmp_path: Path, monkeypatch, capsys):
    # 1. All-invalid fetch returns status="error" (not "partial") and DirectorySink fails invalid manifests cleanly
    class _BadOnlyProvider:
        spec = api.ProviderSpec(
            id="bad-only",
            display_name="Bad Only",
            target=api.WebTarget(
                login_url="https://sample.invalid/login",
                allowed_hosts=("sample.invalid",),
            ),
            artifacts=(api.ArtifactSpec(id="csv", validator=api.validate_csv),),
        )

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            stage.add_bytes(b"<html>error</html>", artifact_id="csv", kind="txns", period="2026-11", filename="bad.csv")

        async def logoff(self, pg: api.Page) -> None:
            pass

    st_bad = tmp_path / "bad-only-stage"
    res_bad = asyncio.run(
        api.run_async_fetch(
            _BadOnlyProvider(),
            _FakeHost(_FakePage(tmp_path)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)),
            stage_dir=st_bad,
        )
    )
    assert res_bad.status == "error" and res_bad.manifest_path is not None
    dest_bad = tmp_path / "dest-bad"
    sres_bad = DirectorySink().deliver(res_bad.manifest_path, config={"dir": str(dest_bad)})
    assert sres_bad.ok is False and sres_bad.failed and not list(dest_bad.glob("manifest-*.json"))

    # 2. Mixed valid+invalid manifest pre-validates and publishes ZERO files to dest_dir (no unreceipted partial output)
    st_mix = api.Stage("example-bank", stage_dir=tmp_path / "mix-stage", spec=ExampleBankProvider().spec)
    st_mix.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="ok.csv")
    # Model a legacy manifest containing a rejected item. New stages omit it.
    st_mix.add_bytes(SAMPLE_PDF, artifact_id="pdf", kind="stmt", period="2026-11", filename="bad.pdf")
    mp_mix = st_mix.write_manifest()
    legacy = json.loads(mp_mix.read_text())
    legacy["artifacts"][1]["valid"] = False
    mp_mix.write_text(json.dumps(legacy))
    dest_mix = tmp_path / "dest-mix"
    sres_mix = DirectorySink().deliver(mp_mix, config={"dir": str(dest_mix)})
    assert sres_mix.ok is False and not dest_mix.exists()

    # 3. DirectorySink rejects colliding directory in dest_dir without crashing
    st_ok = api.Stage("example-bank", stage_dir=tmp_path / "ok-stage", spec=ExampleBankProvider().spec)
    st_ok.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="a.csv")
    mp_ok = st_ok.write_manifest()
    dest_dir_col = tmp_path / "dest-col"
    (dest_dir_col / "a.csv").mkdir(parents=True)
    sres_col = DirectorySink().deliver(mp_ok, config={"dir": str(dest_dir_col)})
    assert sres_col.ok is False and sres_col.failed[0]["name"] == "a.csv"

    # 4. Stage.reuse_existing rejects in-stage symlinks and preserves invalid prior files
    st_re = api.Stage("example-bank", stage_dir=tmp_path / "re-stage", spec=ExampleBankProvider().spec)
    real_csv = st_re.root / "real.csv"
    real_csv.write_bytes(SAMPLE_CSV)
    (st_re.root / "link.csv").symlink_to(real_csv)
    assert st_re.reuse_existing("link.csv", artifact_id="csv", kind="txns", period="2026-11") is None
    bad_prior = st_re.root / "retry.csv"
    bad_prior.write_bytes(b"<html>stale error</html>")
    assert st_re.reuse_existing("retry.csv", artifact_id="csv", kind="txns", period="2026-11") is None
    with pytest.raises(FileExistsError):
        st_re.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="retry.csv")
    assert bad_prior.read_bytes() == b"<html>stale error</html>"

    # 5. Stage.add preserves file extension on temp path passed to custom validator
    seen_suffixes: list[str] = []

    def _suffix_validator(p: Path) -> api.ValidationResult:
        seen_suffixes.append(p.suffix)
        return api.ValidationResult(valid=p.suffix == ".csv", kind="csv")

    st_sfx = api.Stage("example-bank", stage_dir=tmp_path / "sfx-stage")
    art_sfx = st_sfx.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="x.csv", validator=_suffix_validator)
    assert art_sfx.valid is True and seen_suffixes == [".csv"]

    # 6. ProviderSpec & WebTarget reject uppercase artifact IDs, scheme-ful hosts, off-allowlist login_url, duplicates
    with pytest.raises(ValueError, match="artifact id"):
        api.ProviderSpec(
            id="p",
            display_name="P",
            target=api.WebTarget(login_url="https://sample.invalid/", allowed_hosts=("sample.invalid",)),
            artifacts=(api.ArtifactSpec(id="CSV"),),
        )
    with pytest.raises(ValueError, match="allowed_host"):
        api.WebTarget(login_url="https://sample.invalid/", allowed_hosts=("https://sample.invalid/",))
    with pytest.raises(ValueError, match="login_url"):
        api.WebTarget(login_url="https://other.example/", allowed_hosts=("sample.invalid",))

    # 7. CLI catches bad base_url, --skip-existing without --output-dir, unknown opt on options=(), and invalid bool
    assert cli.main(["fetch", "example-bank", "--opt", "base_url=http://evil.example", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"
    assert cli.main(["fetch", "example-bank", "--skip-existing", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"

    no_opt_spec = api.ProviderSpec(
        id="no-opt",
        display_name="No Opt",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(api.ArtifactSpec(id="csv"),),
    )
    with pytest.raises(ValueError, match="Unknown option"):
        api.parse_provider_options(["typo=1"], no_opt_spec)
    bool_spec = api.ProviderSpec(
        id="bool-opt",
        display_name="Bool Opt",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(api.ArtifactSpec(id="csv"),),
        options=(api.OptionSpec(name="flag", type="bool", default=False),),
    )
    with pytest.raises(ValueError, match="Invalid bool"):
        api.parse_provider_options(["flag=ture"], bool_spec)

    # 7b. Multi-artifact manifest where second artifact fails SHA-256 publishes ZERO files to dest_dir
    st_sha = api.Stage("example-bank", stage_dir=tmp_path / "sha-stage", spec=ExampleBankProvider().spec)
    st_sha.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="first.csv")
    st_sha.add_bytes(SAMPLE_PDF, artifact_id="pdf", kind="stmt", period="2026-11", filename="second.pdf")
    mp_sha = st_sha.write_manifest()
    (st_sha.root / "second.pdf").write_bytes(b"%PDF-1.4\ntampered\n%%EOF\n")
    dest_sha = tmp_path / "dest-sha"
    sres_sha = DirectorySink().deliver(mp_sha, config={"dir": str(dest_sha)})
    assert sres_sha.ok is False and not (dest_sha / "first.csv").exists() and not list(dest_sha.glob("manifest-*.json"))

    # 8. allowed_document rejects empty userinfo and malformed IPv6 without raising
    assert _runner.allowed_document("https://@example.invalid/", hosts=("example.invalid",)) is False
    assert _runner.allowed_document("https://[bad/", hosts=("example.invalid",)) is False

    # 9. LoginTimeoutError surfaces last is_logged_in exception
    class _BrokenLoginProvider(ExampleBankProvider):
        async def is_logged_in(self, pg: api.Page) -> bool:
            raise AttributeError("selector_typo")

    res_broken = asyncio.run(
        api.run_async_fetch(
            _BrokenLoginProvider(),
            _FakeHost(_FakePage(tmp_path)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), login_timeout_s=0.5),
            poll_interval=0.05,
        )
    )
    assert res_broken.status == "login_timeout" and "selector_typo" in res_broken.errors[0]

    # 10. PlaywrightHost rejects double-open and cleans up dl_dir even if close() is cancelled mid-teardown
    ph = _playwright.PlaywrightHost()
    ph._browser = object()
    with pytest.raises(RuntimeError, match="already open"):
        asyncio.run(ph.open(api.WebTarget(login_url="https://example.invalid/", allowed_hosts=("example.invalid",))))

    dl_leak_dir = tmp_path / "pw-dl-leak"
    dl_leak_dir.mkdir()
    (dl_leak_dir / "001-stmt.pdf").write_bytes(SAMPLE_PDF)

    class _HangingCtx:
        async def close(self) -> None:
            await asyncio.sleep(60)

    monkeypatch.setitem(_playwright._run_shielded_cleanup.__kwdefaults__, "timeout_s", 0.3)
    ph2 = _playwright.PlaywrightHost()
    ph2._ctx = _HangingCtx()
    ph2._dl_dir = dl_leak_dir

    async def _timed_close() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ph2.close(), timeout=0.05)

    asyncio.run(_timed_close())
    assert not dl_leak_dir.exists()
    assert ph2._ctx is None and ph2._dl_dir is None

    # 11. CLI rejects --sink-dir / --sink-opt without --upload, and prints sink outcome/errors in human (non-JSON) mode
    for bad_sink_argv in (
        ["fetch", "example-bank", "--sink-dir", str(tmp_path / "unused"), "--dry-run", "--json"],
        ["fetch", "example-bank", "--sink-opt", "dir=/tmp/x", "--dry-run", "--json"],
    ):
        assert cli.main(bad_sink_argv) == 2
        assert json.loads(capsys.readouterr().out)["status"] == "usage_error"

    dl_human = tmp_path / "human-dl"
    dl_human.mkdir()
    monkeypatch.setattr(api, "PlaywrightHost", lambda **kw: _FakeHost(_FakePage(dl_human)))
    export_human = tmp_path / "human-export"
    rc_ok = cli.main([
        "fetch", "example-bank",
        "--output-dir", str(tmp_path / "human-stage-1"),
        "--upload", "--sink", "dir", "--sink-dir", str(export_human),
    ])
    cap_ok = capsys.readouterr()
    assert rc_ok == 0 and "[dir] ok=True delivered=2" in cap_ok.out and str(export_human.resolve()) in cap_ok.out

    # Corrupt existing file in export_human so sink fails and prints reason to stderr in human mode
    existing_csv = next(export_human.glob("*.csv"))
    existing_csv.write_bytes(b"different,content\n1,2\n")
    rc_fail = cli.main([
        "fetch", "example-bank",
        "--output-dir", str(tmp_path / "human-stage-2"),
        "--upload", "--sink", "dir", "--sink-dir", str(export_human),
    ])
    cap_fail = capsys.readouterr()
    assert rc_fail == 1 and "[dir] ok=False" in cap_fail.out and "SINK ERROR" in cap_fail.err


def test_host_plugin_registry_cdp_validation_and_public_cli_hosts(tmp_path: Path, capsys, monkeypatch):
    # 1. Built-in host plugins are registered and conform to HostPlugin
    reg = api.PluginRegistry()
    reg.register_host(api.PlaywrightHostPlugin())
    reg.register_host(api.ChromeHostPlugin())
    reg.register_host(api.CdpChromeHostPlugin())
    assert {"playwright", "chrome", "chrome-attach"}.issubset(set(reg.list_host_ids()))
    with pytest.raises(api.DuplicatePluginError):
        reg.register_host(api.ChromeHostPlugin())

    # 2. Custom HostPlugin registration + entry-point discovery
    class _CustomHostPlugin:
        id = "custom-host"
        target_kind = "web"

        def validate_config(self, config=None) -> None:
            if config and "bad" in config:
                raise ValueError("bad option")

        def create(self, config=None):
            return _FakeHost(_FakePage(tmp_path))

        def check_health(self, config=None) -> dict[str, Any]:
            return {"ok": True, "detail": "ready"}

    reg.register_host(_CustomHostPlugin())
    assert isinstance(reg.get_host("custom-host"), api.HostPlugin)
    assert reg.get_host("custom-host").check_health()["ok"] is True

    # 3. CDP URL validation: allows loopback http/ws and tls wss/https, rejects non-loopback plaintext & userinfo
    assert _playwright.validate_cdp_url("ws://127.0.0.1:9222/devtools/browser/abc") == "ws://127.0.0.1:9222/devtools/browser/abc"
    assert _playwright.validate_cdp_url("http://localhost:9222") == "http://localhost:9222"
    assert _playwright.validate_cdp_url("wss://chrome.example.test/devtools/browser/abc").startswith("wss://")
    for bad_url in (
        "",
        "ws://192.0.2.10:9222/devtools/browser/abc",
        "http://evil.example:9222",
        "ws://" + "u" + ":" + "p" + "@127.0.0.1:9222/devtools/browser/abc",
        "http://127.0.0.1:99999",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            _playwright.validate_cdp_url(bad_url)

    # 4. DevToolsActivePort parsing & stale-vs-live discovery preference
    dap = tmp_path / "DevToolsActivePort"
    dap.write_text("9333\n/devtools/browser/test-guid\n", encoding="utf-8")
    assert _playwright.parse_devtools_active_port(dap) == "ws://127.0.0.1:9333/devtools/browser/test-guid"
    found = _playwright.discover_chrome_cdp_url(search_paths=[tmp_path / "missing", dap], include_wsl_windows=False, probe_reachable=False)
    assert found == ("ws://127.0.0.1:9333/devtools/browser/test-guid", dap)

    stale_dap = tmp_path / "StaleDevToolsActivePort"
    stale_dap.write_text("49991\n/devtools/browser/stale\n", encoding="utf-8")
    live_dap = tmp_path / "LiveDevToolsActivePort"
    live_dap.write_text("49992\n/devtools/browser/live\n", encoding="utf-8")
    monkeypatch.setattr(_playwright, "_check_cdp_tcp_reachable", lambda u, **kw: ":49992/" in u)
    assert _playwright.discover_chrome_cdp_url(
        search_paths=[stale_dap, live_dap], include_wsl_windows=False, probe_reachable=True
    ) == ("ws://127.0.0.1:49992/devtools/browser/live", live_dap)

    bad_dap = tmp_path / "BadDevToolsActivePort"
    bad_dap.write_text("not-a-port\n/devtools/browser/x\n", encoding="utf-8")
    with pytest.raises(ValueError):
        _playwright.parse_devtools_active_port(bad_dap)

    # 5. Public CLI --host and --host-opt validation + --dry-run
    assert cli.main(["fetch", "example-bank", "--host", "chrome", "--host-opt", f"profile={tmp_path / 'prof'}", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["host"] == "chrome" and plan["status"] == "dry_run"

    for bad_host_argv in (
        ["fetch", "example-bank", "--host", "chrome-attach", "--host-opt", "cdp_url=http://evil.example:9222", "--dry-run", "--json"],
        ["fetch", "example-bank", "--host", "chrome-attach", "--host-opt", "cdp_url=", "--dry-run", "--json"],
        ["fetch", "example-bank", "--host", "chrome", "--host-opt", "ephemeral=true", "--host-opt", f"profile={tmp_path / 'p'}", "--dry-run", "--json"],
        ["fetch", "example-bank", "--host", "no-such-host", "--dry-run", "--json"],
        ["fetch", "example-bank", "--host", "chrome", "--host-opt", "unknown_key=1", "--dry-run", "--json"],
    ):
        assert cli.main(bad_host_argv) == 2
        assert json.loads(capsys.readouterr().out)["status"] == "usage_error"

    # 6. Host-aware doctor: chrome-attach passes when CDP is reachable even without bundled Chromium
    monkeypatch.setattr(_playwright, "_check_playwright_package", lambda: {"ok": True, "package": "playwright"})
    monkeypatch.setattr(_playwright, "_check_cdp_tcp_reachable", lambda _u, **kw: True)
    monkeypatch.setattr(_playwright, "discover_chrome_cdp_url", lambda **kw: ("ws://127.0.0.1:9333/devtools/browser/x", dap))
    assert cli.main(["doctor", "--host", "chrome-attach", "--json"]) == 0
    doc_ok = json.loads(capsys.readouterr().out)
    assert doc_ok["ok"] is True and doc_ok["host"] == "chrome-attach"
    assert "chrome-attach" in doc_ok["checks"]["plugins"]["hosts"]
    assert doc_ok["checks"]["chrome-attach"]["cdp_url"] == "ws://127.0.0.1:9333/devtools/browser/x"

    # When no DevToolsActivePort exists, doctor fails with actionable chrome://inspect/#remote-debugging hint
    monkeypatch.setattr(_playwright, "discover_chrome_cdp_url", lambda **kw: None)
    assert cli.main(["doctor", "--host", "chrome-attach", "--json"]) == 1
    doc_fail = json.loads(capsys.readouterr().out)
    assert doc_fail["ok"] is False
    assert "chrome://inspect/#remote-debugging" in doc_fail["checks"]["chrome-attach"]["error"]

    # 7. host-setup validates options cleanly
    assert cli.main(["host-setup", "chrome", "--host-opt", "bad_key=1", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"
    assert cli.main(["host-setup", "chrome", "--host-opt", "ephemeral=true", "--json"]) == 1
    assert "ephemeral" in json.loads(capsys.readouterr().out)["error"].lower()


# ---------------------------------------------------------------------------
# API v2: Open Target protocol, session_type, --host auto, LoginWaiter, HostBusyError
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CustomAppTarget:
    """Third-party custom Target implementation (e.g. iOS/mobile) outside core."""

    bundle_id: str
    kind: Literal["ios"] = "ios"

    @property
    def display_label(self) -> str:
        return self.bundle_id

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "bundle_id": self.bundle_id}


class _FakeCustomSession:
    def __init__(self, tmp_dir: Path, *, logged_in: bool = True, use_wait_for_login: bool = False, login_succeeds: bool = True) -> None:
        self._tmp_dir = tmp_dir
        self.logged_in = logged_in
        self.login_succeeds = login_succeeds
        self.taps: list[str] = []
        self.logged_off = False
        self.wait_for_login_called = False
        self.last_display_name = ""
        if use_wait_for_login:
            self.wait_for_login = self._wait_for_login

    async def _wait_for_login(
        self,
        check_logged_in: Any,
        *,
        display_name: str,
        timeout_s: float,
        poll_interval: float,
        on_waiting: Any,
        is_post_login_url: Any = None,
    ) -> bool:
        self.wait_for_login_called = True
        self.last_display_name = display_name
        on_waiting()
        assert await check_logged_in() is False
        if not self.login_succeeds:
            return False
        self.logged_in = True
        assert await check_logged_in() is True
        return True

    async def snapshot(self) -> str:
        return "Dashboard: Balance 1000.00" if self.logged_in else "Enter PIN"

    async def tap(self, selector: str) -> None:
        self.taps.append(selector)
        if selector == "Logout":
            self.logged_off = True

    async def export_pdf(self) -> Path:
        await self.tap("Export PDF")
        dest = self._tmp_dir / "custom-statement.pdf"
        dest.write_bytes(SAMPLE_PDF)
        return dest


class _FakeCustomHost:
    name = "fake-ios"
    target_kind = "ios"

    def __init__(self, session: _FakeCustomSession) -> None:
        self.session = session
        self.opened_target: _CustomAppTarget | None = None
        self.closed = False

    async def open(self, target: _CustomAppTarget) -> _FakeCustomSession:
        self.opened_target = target
        return self.session

    async def close(self) -> None:
        self.closed = True


class _FakeCustomHostPlugin:
    id = "fake-ios"
    target_kind = "iOS"  # intentionally mixed-case to verify normalization

    def __init__(self, tmp_dir: Path) -> None:
        self._tmp_dir = tmp_dir

    def validate_config(self, config=None) -> None:
        pass

    def create(self, config=None) -> _FakeCustomHost:
        return _FakeCustomHost(_FakeCustomSession(self._tmp_dir))

    def check_health(self, config=None) -> dict[str, Any]:
        return {"ok": True, "serial": "IOS-SIM-1", "awake": True}


class _ExampleCustomProvider:
    spec = api.ProviderSpec(
        id="example-ios",
        display_name="Example iOS Bank",
        target=_CustomAppTarget(bundle_id="com.example.bank"),
        artifacts=(
            api.ArtifactSpec(id="pdf", default=True, description="Monthly statement PDF", validator=api.validate_pdf),
        ),
        session_type=_FakeCustomSession,
    )

    async def is_logged_in(self, session: _FakeCustomSession) -> bool:
        return "Dashboard" in (await session.snapshot())

    async def fetch(self, session: _FakeCustomSession, req: api.FetchRequest, stage: api.Stage) -> None:
        dl = await session.export_pdf()
        stage.add(
            dl,
            artifact_id="pdf",
            kind="statement",
            period=f"{req.period_end:%Y-%m}",
            filename=f"example-ios--statement_{req.period_end:%Y-%m}.pdf",
        )

    async def logoff(self, session: _FakeCustomSession) -> None:
        await session.tap("Logout")


def test_open_target_protocol_validation_auto_resolution_login_waiter_and_host_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert api.API_VERSION == 2
    assert api.MANIFEST_SCHEMA_VERSION == 1
    assert issubclass(api.WindowClosedError, api.SessionClosedError)

    # 1. Open Target protocol strict validation
    ct = _CustomAppTarget(bundle_id="com.example.bank")
    assert isinstance(ct, api.Target)
    assert ct.kind == "ios"
    assert ct.display_label == "com.example.bank"

    class _SpoofWebTarget:
        kind = "web"
        display_label = "https://evil.example"

        def to_dict(self) -> dict[str, Any]:
            return {"kind": "web"}

    class _NonJsonTarget:
        kind = "custom"
        display_label = "custom-app"

        def to_dict(self) -> dict[str, Any]:
            return {"kind": "custom", "path": Path("/tmp")}

    class _BadKindTarget:
        kind = "INVALID KIND!"
        display_label = "x"

        def to_dict(self) -> dict[str, Any]:
            return {"kind": "INVALID KIND!"}

    class _MismatchedKindTarget:
        kind = "ios"
        display_label = "x"

        def to_dict(self) -> dict[str, Any]:
            return {"kind": "other"}

    for bad_target in (_SpoofWebTarget(), _NonJsonTarget(), _BadKindTarget(), _MismatchedKindTarget()):
        with pytest.raises(ValueError):
            api.ProviderSpec(
                id="bad-prov",
                display_name="Bad",
                target=bad_target,  # type: ignore[arg-type]
                artifacts=(api.ArtifactSpec(id="pdf"),),
            )

    custom_prov = _ExampleCustomProvider()
    assert isinstance(custom_prov, api.Provider)
    assert custom_prov.spec.target_kind == "ios"
    assert custom_prov.spec.login_url == ""
    assert custom_prov.spec.allowed_hosts == ()
    spec_dict = custom_prov.spec.to_dict()
    assert spec_dict["target_kind"] == "ios"
    assert spec_dict["runner"] == "ios"
    assert spec_dict["display_label"] == "com.example.bank"
    assert spec_dict["target"] == {"kind": "ios", "bundle_id": "com.example.bank"}
    assert "login_url" not in spec_dict and "allowed_hosts" not in spec_dict

    web_dict = ExampleBankProvider().spec.to_dict()
    assert web_dict["target_kind"] == "web"
    assert web_dict["runner"] == "browser"
    assert web_dict["display_label"] == web_dict["login_url"]
    assert web_dict["target"]["login_url"] == web_dict["login_url"]
    assert web_dict["target"]["allowed_hosts"] == web_dict["allowed_hosts"]

    # 2. host.target_kind != target.kind fails fast with ValueError
    req = api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), artifacts=("pdf",))
    web_host = _FakeHost(_FakePage(tmp_path))
    with pytest.raises(ValueError, match="cannot open 'ios' target"):
        asyncio.run(api.run_async_fetch(custom_prov, web_host, req, stage_dir=tmp_path / "mismatch-stage"))
    assert not (tmp_path / "mismatch-stage").exists()

    custom_host_mismatch = _FakeCustomHost(_FakeCustomSession(tmp_path))
    with pytest.raises(ValueError, match="cannot open 'web' target"):
        asyncio.run(api.run_async_fetch(ExampleBankProvider(), custom_host_mismatch, req))

    # 3. session_type mismatch fails fast right after host.open()
    class _WrongSessionHost:
        name = "wrong-ios"
        target_kind = "ios"

        async def open(self, target: _CustomAppTarget) -> object:
            return object()

        async def close(self) -> None:
            return None

    wrong_res = asyncio.run(api.run_async_fetch(custom_prov, _WrongSessionHost(), req))
    assert wrong_res.status == "error"
    assert any("incompatible session" in e for e in wrong_res.errors)

    # 4. --host auto resolution via registry.default_host_for() (case normalization + ambiguity)
    reg = api.PluginRegistry()
    reg.register_provider(ExampleBankProvider())
    reg.register_provider(custom_prov)
    reg.register_host(api.PlaywrightHostPlugin())
    reg.register_host(api.ChromeHostPlugin())
    assert reg.default_host_for("web") == "playwright"
    with pytest.raises(ValueError, match="No host registered for target kind 'ios'"):
        reg.default_host_for("ios")

    reg.register_host(_FakeCustomHostPlugin(tmp_path))
    assert reg.default_host_for("ios") == "fake-ios"

    monkeypatch.setattr(cli, "get_plugin_registry", lambda: reg)
    assert cli.main(["fetch", "example-ios", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["host"] == "fake-ios"
    assert plan["target_kind"] == "ios"
    assert plan["target"]["bundle_id"] == "com.example.bank"

    assert cli.main(["fetch", "example-ios", "--dry-run"]) == 0
    assert "com.example.bank" in capsys.readouterr().out

    assert cli.main(["fetch", "example-ios", "--host", "playwright", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"

    # 5. LoginWaiter protocol (success + False -> LoginTimeoutError) and Manifest v1 staging
    dl_tmp = tmp_path / "ios-dl"
    dl_tmp.mkdir()
    sess = _FakeCustomSession(dl_tmp, logged_in=False, use_wait_for_login=True)
    assert isinstance(sess, api.LoginWaiter)
    chost = _FakeCustomHost(sess)
    stages: list[str] = []
    stage_dir = tmp_path / "ios-stage"
    res = asyncio.run(
        api.run_async_fetch(
            custom_prov,
            chost,
            req,
            stage_dir=stage_dir,
            on_stage=stages.append,
        )
    )
    assert res.ok is True
    assert res.status == "ok"
    assert sess.wait_for_login_called is True
    assert sess.last_display_name == "Example iOS Bank"
    assert sess.taps == ["Export PDF", "Logout"]
    assert sess.logged_off is True
    assert chost.closed is True
    assert chost.opened_target == custom_prov.spec.target
    assert stages == ["opening", "login_waiting", "downloading", "validating", "logoff"]
    assert res.manifest_path is not None
    _, manifest = api.load_manifest(res.manifest_path)
    assert manifest["schema_version"] == 1
    assert manifest["api_version"] == 2
    assert len(manifest["artifacts"]) == 1
    assert manifest["artifacts"][0]["name"] == "example-ios--statement_2026-11.pdf"

    # LoginWaiter returning False MUST fail with login_timeout (never proceed to fetch)
    fail_sess = _FakeCustomSession(dl_tmp, logged_in=False, use_wait_for_login=True, login_succeeds=False)
    fail_res = asyncio.run(api.run_async_fetch(custom_prov, _FakeCustomHost(fail_sess), req))
    assert fail_res.status == "login_timeout"
    assert fail_sess.taps == []

    # 6. HostBusyError maps cleanly to FetchResult(status="host_busy") and CLI EXIT_ERROR;
    # registering a second 'ios' host makes --host auto fail closed with ambiguity error.
    class _BusyCustomHost:
        name = "busy-ios"
        target_kind = "ios"

        async def open(self, target: _CustomAppTarget) -> _FakeCustomSession:
            raise api.HostBusyError("Device 'SER-1' is already locked by another session.")

        async def close(self) -> None:
            return None

    class _BusyCustomHostPlugin:
        id = "busy-ios"
        target_kind = "ios"

        def validate_config(self, config=None) -> None:
            pass

        def create(self, config=None) -> _BusyCustomHost:
            return _BusyCustomHost()

        def check_health(self, config=None) -> dict[str, Any]:
            return {"ok": False, "error": "busy"}

    busy_res = asyncio.run(api.run_async_fetch(custom_prov, _BusyCustomHost(), req))
    assert busy_res.ok is False
    assert busy_res.status == "host_busy"
    assert busy_res.manifest_path is None
    assert busy_res.stage_dir is None
    assert any("already locked" in e for e in busy_res.errors)

    reg.register_host(_BusyCustomHostPlugin())
    with pytest.raises(ValueError, match="Multiple hosts registered for target kind 'ios'"):
        reg.default_host_for("ios")

    rc_busy = cli.main(["fetch", "example-ios", "--host", "busy-ios", "--json"])
    assert rc_busy == api.EXIT_ERROR
    busy_json = json.loads(capsys.readouterr().out)
    assert busy_json["status"] == "host_busy"
    assert busy_json["ok"] is False
    assert busy_json["exit_code"] == api.EXIT_ERROR

    # 7. session_type=api.Page is runtime-checkable; non-runtime-checkable Protocol is rejected up front
    from typing import Protocol as _Proto

    class _NonRuntimeProto(_Proto):
        async def ping(self) -> None: ...

    page_spec = api.ProviderSpec(
        id="web-typed",
        display_name="Web Typed",
        target=api.WebTarget(login_url="https://example-bank.test/login", allowed_hosts=("example-bank.test",)),
        artifacts=(api.ArtifactSpec(id="pdf"),),
        session_type=api.Page,
    )
    assert page_spec.session_type is api.Page
    with pytest.raises(ValueError, match="without @runtime_checkable"):
        api.ProviderSpec(
            id="bad-proto",
            display_name="Bad Proto",
            target=_CustomAppTarget(bundle_id="com.example.bank"),
            artifacts=(api.ArtifactSpec(id="pdf"),),
            session_type=_NonRuntimeProto,
        )

    # 8. host-setup accepts any registered host plugin dynamically (not hardcoded to chrome)
    class _SetupHost:
        name = "custom-setup"
        target_kind = "custom"

        async def open(self, target: Any) -> Any:
            return None

        async def close(self) -> None:
            return None

        async def launch_setup(self, *, url: str = "") -> Path:
            return tmp_path / "custom-profile"

    class _SetupHostPlugin:
        id = "custom-setup"
        target_kind = "custom"

        def validate_config(self, config=None) -> None:
            pass

        def create(self, config=None) -> _SetupHost:
            return _SetupHost()

        def check_health(self, config=None) -> dict[str, Any]:
            return {"ok": True}

    reg.register_host(_SetupHostPlugin())
    assert cli.main(["host-setup", "custom-setup", "--json"]) == 0
    setup_json = json.loads(capsys.readouterr().out)
    assert setup_json["ok"] is True
    assert setup_json["host"] == "custom-setup"


def test_stage_finalize_monotonic_error_poisoning_idempotency_and_manifest_status(tmp_path: Path) -> None:
    spec = api.ProviderSpec(
        id="cov-demo",
        display_name="Coverage Demo",
        target=api.WebTarget(login_url="https://cov.example.invalid/login", allowed_hosts=("cov.example.invalid",)),
        artifacts=(
            api.ArtifactSpec(id="csv", validator=api.validate_csv),
            api.ArtifactSpec(id="pdf", validator=api.validate_pdf),
        ),
    )

    # 1. Monotonic error poisoning: trailing record_coverage(exhausted=True) cannot clear artifact error
    st_err = api.Stage("cov-demo", stage_dir=tmp_path / "st-poison", spec=spec)
    st_err.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="ok.csv")
    st_err.error("transient pdf error", artifact_id="pdf")
    st_err.record_coverage("pdf", covered_from="2026-11-01", covered_to="2026-11-30", exhausted=True)
    status1 = st_err.finalize(("csv", "pdf"), date(2026, 11, 1), date(2026, 11, 30))
    status2 = st_err.finalize(("csv", "pdf"), date(2026, 11, 1), date(2026, 11, 30))
    assert status1 == "partial" and status2 == "partial"
    assert len(st_err.errors) == 1
    assert st_err.coverage["csv"]["exhausted"] is True
    assert st_err.coverage["pdf"]["exhausted"] is False
    assert st_err.coverage["pdf"]["truncated_reason"] == "provider_error"
    mp_err = st_err.write_manifest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), requested_artifacts=("csv", "pdf"))
    assert json.loads(mp_err.read_text(encoding="utf-8"))["status"] == "partial"

    # 2. Global stage.error() poisons ALL coverage entries even if provider recorded exhausted=True
    st_glob = api.Stage("cov-demo", stage_dir=tmp_path / "st-glob", spec=spec)
    st_glob.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="ok.csv")
    st_glob.skip("pdf", "empty")
    st_glob.record_coverage("csv", covered_from="2026-11-01", covered_to="2026-11-30", exhausted=True)
    st_glob.record_coverage("pdf", covered_from="2026-11-01", covered_to="2026-11-30", exhausted=True)
    st_glob.error("session expired mid-run")
    assert st_glob.finalize(("csv", "pdf"), date(2026, 11, 1), date(2026, 11, 30)) == "partial"
    assert st_glob.coverage["csv"]["exhausted"] is False
    assert st_glob.coverage["pdf"]["exhausted"] is False

    # 3. Unaccounted requested artifact records error once across repeated finalize() calls
    st_unacc = api.Stage("cov-demo", stage_dir=tmp_path / "st-unacc", spec=spec)
    assert st_unacc.finalize(("csv",), date(2026, 11, 1), date(2026, 11, 30)) == "error"
    assert st_unacc.finalize(("csv",), date(2026, 11, 1), date(2026, 11, 30)) == "error"
    assert len(st_unacc.errors) == 1
    assert st_unacc.coverage["csv"]["exhausted"] is False

    # 4. Unexhausted skip in run_async_fetch -> status="partial", manifest["status"]=="partial", FetchResult.coverage populated
    class _UnexhaustedSkipProvider:
        spec = api.ProviderSpec(
            id="unex-skip",
            display_name="Unexhausted Skip",
            target=api.WebTarget(login_url="https://cov.example.invalid/login", allowed_hosts=("cov.example.invalid",)),
            artifacts=(api.ArtifactSpec(id="csv", validator=api.validate_csv),),
        )

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            stage.skip("csv", "download_timeout")

        async def logoff(self, pg: api.Page) -> None:
            return None

    res_unex = asyncio.run(
        api.run_async_fetch(
            _UnexhaustedSkipProvider(),
            _FakeHost(_FakePage(tmp_path)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), artifacts=("csv",)),
            stage_dir=tmp_path / "st-unex",
        )
    )
    assert res_unex.status == "partial"
    assert res_unex.coverage["csv"]["exhausted"] is False
    assert res_unex.coverage["csv"]["truncated_reason"] == "download_timeout"
    assert res_unex.manifest_path is not None
    assert json.loads(res_unex.manifest_path.read_text(encoding="utf-8"))["status"] == "partial"


def test_iter_verified_manifest_artifacts_code_invalid_and_directory_sink_symlinks(tmp_path: Path) -> None:
    st_inv = api.Stage("example-bank", stage_dir=tmp_path / "st-inv", spec=ExampleBankProvider().spec)
    st_inv.add_bytes(b"<html>not csv</html>", artifact_id="csv", kind="txns", period="2026-11", filename="bad.csv")
    mp_inv = st_inv.write_manifest()
    _rmp, _mdata, verified, errors = api.iter_verified_manifest_artifacts(mp_inv)
    assert verified == []
    assert len(errors) == 1
    assert errors[0]["name"] == "bad.csv"
    assert errors[0]["code"] == "invalid"

    # DirectorySink rejects symlink dest_dir in validate_config() and deliver()
    real_dest = tmp_path / "real-dest"
    real_dest.mkdir()
    sym_dest = tmp_path / "sym-dest"
    sym_dest.symlink_to(real_dest)

    st_ok = api.Stage("example-bank", stage_dir=tmp_path / "st-ok", spec=ExampleBankProvider().spec)
    st_ok.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="ok.csv")
    mp_ok = st_ok.write_manifest()

    sink = DirectorySink()
    with pytest.raises(ValueError, match="symlink"):
        sink.validate_config({"dir": str(sym_dest)})
    with pytest.raises(ValueError, match="symlink"):
        sink.deliver(mp_ok, config={"dir": str(sym_dest)})

    # Dangling symlink at target in dest_dir is rejected (both Phase 1 and Phase 2a)
    dangling_dest = tmp_path / "dangling-dest"
    dangling_dest.mkdir()
    (dangling_dest / "ok.csv").symlink_to(tmp_path / "does-not-exist.csv")
    sres = sink.deliver(mp_ok, config={"dir": str(dangling_dest)})
    assert sres.ok is False and any("symlink" in f["error"].lower() for f in sres.failed)


def test_native_page_download_closes_popup_on_timeout(tmp_path: Path) -> None:
    class _FakePopup:
        def __init__(self) -> None:
            self.closed = False
            self._handlers: dict[str, list[Any]] = {}

        def on(self, event: str, handler: Any) -> None:
            self._handlers.setdefault(event, []).append(handler)

        def is_closed(self) -> bool:
            return self.closed

        async def close(self) -> None:
            self.closed = True

    class _FakePwPage:
        url = "https://example.invalid/statements"

        def __init__(self, popup: _FakePopup) -> None:
            self._popup = popup
            self._handlers: dict[str, list[Any]] = {}
            self.context = None

        def is_closed(self) -> bool:
            return False

        def on(self, event: str, handler: Any) -> None:
            self._handlers.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler: Any) -> None:
            if event in self._handlers and handler in self._handlers[event]:
                self._handlers[event].remove(handler)

        async def evaluate(self, expression: str, *args: Any, **kwargs: Any) -> Any:
            for h in list(self._handlers.get("popup", ())):
                h(self._popup)
            return None

    popup = _FakePopup()
    native = _playwright.NativePage(_FakePwPage(popup), tmp_path / "dl")
    with pytest.raises(api.DownloadTimeoutError):
        asyncio.run(native.download(api.Evaluate("() => null"), timeout_s=0.05))
    assert popup.closed is True


@pytest.mark.parametrize("with_file", [True, False])
def test_cli_fetch_deliver_on_empty_stage_uploading_and_json_fields(
    with_file: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    delivered: list[Path] = []

    class _EmptyAwareSink:
        id = "empty-aware"
        deliver_on_empty = True

        def validate_config(self, config=None) -> None:
            return None

        def deliver(self, manifest_path: Path, *, config=None, dry_run: bool = False) -> api.SinkResult:
            assert not list(manifest_path.parent.glob(".statement-fetch-receipts*"))
            delivered.append(manifest_path)
            return api.SinkResult(sink_id=self.id, ok=True, status="uploaded")

    class _EmptyProvider:
        spec = api.ProviderSpec(
            id="empty-prov",
            display_name="Empty Prov",
            target=api.WebTarget(login_url="https://empty.example.invalid/login", allowed_hosts=("empty.example.invalid",)),
            artifacts=(api.ArtifactSpec(id="csv", validator=api.validate_csv),),
        )

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            if not with_file:
                stage.skip("csv", "empty")
                return
            stage.add_bytes(b"date,amount\n2026-11-01,1\n", artifact_id="csv", kind="csv", period="2026-11", filename="one.csv")

        async def logoff(self, pg: api.Page) -> None:
            return None

    class _FakeHostPlugin:
        id = "fake-web"
        target_kind = "web"

        def validate_config(self, config=None) -> None:
            return None

        def create(self, config=None) -> _FakeHost:
            return _FakeHost(_FakePage(tmp_path))

        def check_health(self, config=None) -> dict[str, Any]:
            return {"ok": True}

    reg = api.PluginRegistry()
    reg.register_provider(_EmptyProvider())
    reg.register_sink(_EmptyAwareSink())
    reg.register_host(_FakeHostPlugin())

    args = cli.build_subcommand_parser().parse_args([
        "fetch", "empty-prov",
        "--host", "fake-web",
        "--month", "2026-11",
        "--upload", "--sink", "empty-aware",
        "--json",
    ])
    rc = cli._run_fetch(args, registry=reg)
    cap = capsys.readouterr()
    assert rc == 0, (cap.out, cap.err)
    assert len(delivered) == 1
    assert "[empty-prov] stage=uploading" in cap.err
    payload = json.loads(cap.out)
    assert payload["status"] == ("ok" if with_file else "empty")
    assert payload["period_start"] == "2026-11-01"
    assert payload["period_end"] == "2026-11-30"
    assert payload["coverage"]["csv"]["exhausted"] is True
    assert payload["stage_dir_cleaned"] is True
    assert payload["stage_dir"] is None
    assert payload["sink"]["ok"] is True

    # run_providers accepts explicit registry
    assert cli.run_providers(json_output=True, registry=reg) == 0
    prov_out = json.loads(capsys.readouterr().out)
    assert "empty-prov" in [p["id"] for p in prov_out["providers"]]


def test_version_reporting_surfaces(tmp_path: Path, monkeypatch, capsys):
    import importlib
    import importlib.metadata

    import statement_fetch

    assert isinstance(statement_fetch.__version__, str)
    assert statement_fetch.__version__
    assert "__version__" in statement_fetch.__all__

    # Fallback when distribution metadata is unavailable
    def _missing_pkg(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", _missing_pkg)
    reloaded = importlib.reload(statement_fetch)
    try:
        assert reloaded.__version__ == "0.0.0+dev"
    finally:
        monkeypatch.undo()
        importlib.reload(statement_fetch)

    expected_version = statement_fetch.__version__

    # Root CLI --version flag
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--version"])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"statement-fetch {expected_version}"

    # doctor --json
    reg = api.PluginRegistry()
    reg.register_provider(ExampleBankProvider())
    reg.register_sink(DirectorySink())

    class _OkHostPlugin:
        id = "fake-ok"
        target_kind = "web"

        def validate_config(self, config=None) -> None:
            return None

        def create(self, config=None) -> _FakeHost:
            return _FakeHost(_FakePage(tmp_path))

        def check_health(self, config=None) -> dict[str, Any]:
            return {"ok": True}

    reg.register_host(_OkHostPlugin())

    assert cli.run_doctor(host_id="fake-ok", json_output=True, registry=reg) == 0
    doctor_out = json.loads(capsys.readouterr().out)
    assert doctor_out["version"] == expected_version

    # fetch --dry-run --json
    dry_args = cli.build_subcommand_parser().parse_args([
        "fetch", "example-bank", "--host", "fake-ok", "--dry-run", "--json",
    ])
    assert cli._run_fetch(dry_args, registry=reg) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["version"] == expected_version

    # fetch --json (actual execution)
    class _MiniProvider:
        spec = api.ProviderSpec(
            id="mini-prov",
            display_name="Mini Provider",
            target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
            artifacts=(api.ArtifactSpec(id="csv"),),
        )

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            stage.skip("csv", "empty")

        async def logoff(self, pg: api.Page) -> None:
            return None

    reg.register_provider(_MiniProvider())
    fetch_args = cli.build_subcommand_parser().parse_args([
        "fetch", "mini-prov", "--host", "fake-ok", "--month", "2026-11", "--json",
    ])
    assert cli._run_fetch(fetch_args, registry=reg) == 0
    fetch_out = json.loads(capsys.readouterr().out)
    assert fetch_out["version"] == expected_version

    # fetch --json error path also carries version
    err_args = cli.build_subcommand_parser().parse_args([
        "fetch", "no-such-provider", "--json",
    ])
    assert cli._run_fetch(err_args, registry=reg) == api.EXIT_USAGE
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["version"] == expected_version


# ---------------------------------------------------------------------------
# Mid-run confirmation hand-back tests (public core contracts & runner)
# ---------------------------------------------------------------------------


class _ConfirmFakeKeyboard:
    def __init__(self, page: _ConfirmFakePage) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        self._page._record_input("keyboard.press", key)

    async def type(self, text: str) -> None:
        self._page._record_input("keyboard.type", text)


class _ConfirmFakeLocator:
    def __init__(self, page: _ConfirmFakePage, selector: str) -> None:
        self._page = page
        self._selector = selector

    def first(self) -> _ConfirmFakeLocator:
        return self

    def nth(self, index: int) -> _ConfirmFakeLocator:
        return self

    async def count(self) -> int:
        return 1

    async def click(self, *, timeout_ms: int = 10_000, force: bool = False) -> None:
        self._page._record_input("locator.click", self._selector)

    async def fill(self, value: str, *, timeout_ms: int = 10_000) -> None:
        self._page._record_input("locator.fill", self._selector)

    async def select_option(self, value: str, *, timeout_ms: int = 10_000) -> None:
        self._page._record_input("locator.select_option", self._selector)

    async def press(self, key: str, *, timeout_ms: int = 5_000) -> None:
        self._page._record_input("locator.press", self._selector)

    async def inner_text(self, *, timeout_ms: int = 5_000) -> str:
        return ""

    async def get_attribute(self, name: str, *, timeout_ms: int = 5_000) -> str | None:
        return None


class _ConfirmFakePage:
    """Fake session implementing `Page`, `LoginWaiter`, and `ConfirmationWaiter` with input guard."""

    def __init__(self, *, support_confirmation: bool = True) -> None:
        self._url = "https://example-bank.test/dashboard"
        self.handback_active = False
        self.input_events: list[tuple[str, str]] = []
        self.input_events_during_wait: list[tuple[str, str]] = []
        self.wait_calls: list[dict[str, Any]] = []
        self.logged_off = False
        self._support_confirmation = support_confirmation
        self._keyboard = _ConfirmFakeKeyboard(self)

    def _record_input(self, op: str, detail: str = "") -> None:
        if self.handback_active:
            self.input_events_during_wait.append((op, detail))
            raise api.ConfirmationInputBlockedError(f"Refused {op} while confirmation hand-back is active.")
        self.input_events.append((op, detail))

    @property
    def keyboard(self) -> _ConfirmFakeKeyboard:
        return self._keyboard

    async def url(self) -> str:
        return self._url

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> None:
        self._record_input("goto", url)
        self._url = url

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        return None

    def locator(self, selector: str) -> _ConfirmFakeLocator:
        return _ConfirmFakeLocator(self, selector)

    def frame_locator(self, selector: str) -> Any:
        return self

    async def wait_for_selector(self, selector: str, *, timeout_ms: int = 15_000) -> None:
        return None

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(0)

    async def download(self, trigger: Any, *, suffixes: tuple[str, ...] = (), timeout_s: float = 30.0) -> Path:
        self._record_input("download", repr(trigger))
        raise NotImplementedError

    async def fetch_bytes(
        self,
        url: str,
        *,
        same_origin_only: bool = True,
        timeout_s: float = 45.0,
        max_bytes: int = 32 * 1024 * 1024,
    ) -> tuple[bytes, str]:
        return b"", ""

    async def wait_for_login(
        self,
        check_logged_in: Any,
        *,
        display_name: str,
        timeout_s: float,
        poll_interval: float,
        on_waiting: Any,
        is_post_login_url: Any = None,
    ) -> bool:
        return True

    async def wait_for_confirmation(
        self,
        check_cleared: Any,
        *,
        artifact_id: str,
        reason: str,
        display_name: str,
        timeout_s: float,
        poll_interval: float,
        on_waiting: Any,
    ) -> bool:
        self.wait_calls.append(
            {
                "artifact_id": artifact_id,
                "reason": reason,
                "display_name": display_name,
                "timeout_s": timeout_s,
            }
        )
        on_waiting()
        self.handback_active = True
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        try:
            while True:
                if await check_cleared():
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                await asyncio.sleep(min(poll_interval, max(0.005, rem)))
        finally:
            self.handback_active = False


class _UnsupportedConfirmPage(_ConfirmFakePage):
    """Fake session without `ConfirmationWaiter`."""

    wait_for_confirmation = None  # type: ignore[assignment]


class _ConfirmFakeHost:
    name = "fake-confirm"
    target_kind = "web"

    def __init__(self, page: Any) -> None:
        self._page = page
        self.closed = False

    async def open(self, target: Any) -> Any:
        return self._page

    async def close(self) -> None:
        self.closed = True


def _make_confirm_spec() -> api.ProviderSpec:
    return api.ProviderSpec(
        id="confirm-bank",
        display_name="Confirm Bank",
        target=api.WebTarget(
            login_url="https://example-bank.test/login",
            allowed_hosts=("example-bank.test",),
        ),
        artifacts=(
            api.ArtifactSpec(id="doc_a", default=True, description="Document A"),
            api.ArtifactSpec(id="doc_b", default=True, description="Document B"),
        ),
    )


def test_confirmation_handback_off_by_default_records_not_requested(tmp_path: Path):
    page = _ConfirmFakePage()
    host = _ConfirmFakeHost(page)

    class _Provider:
        spec = _make_confirm_spec()

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            async def _cleared() -> bool:
                return True

            outcome = await stage.wait_for_confirmation("doc_a", "sms-confirmation-required", _cleared)
            assert outcome == "not_requested"
            stage.skip("doc_a", "sms-confirmation-required", exhausted=False)
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_b", kind="doc_b", period="2026-10", filename="doc-b.pdf")

        async def logoff(self, session: Any) -> None:
            session.logged_off = True

    req = api.FetchRequest(period_start=date(2026, 10, 1), period_end=date(2026, 10, 31))
    assert req.confirmation_handback is False
    res = asyncio.run(api.run_async_fetch(_Provider(), host, req, stage_dir=tmp_path / "stage"))

    assert res.status == "partial"
    assert page.wait_calls == []
    assert page.logged_off is True
    _, manifest = api.load_manifest(res.manifest_path)
    assert manifest["observed"]["confirmations"] == [
        {
            "artifact": "doc_a",
            "reason": "sms-confirmation-required",
            "outcome": "not_requested",
            "waited_s": 0.0,
        }
    ]


def test_confirmation_handback_cleared_stages_doc_records_manifest_and_keeps_hands_off(tmp_path: Path):
    assert api.DEFAULT_LOGIN_TIMEOUT_S == 600.0
    assert isinstance(_ConfirmFakePage(), api.ConfirmationWaiter)
    assert not isinstance(_UnsupportedConfirmPage(), api.ConfirmationWaiter)

    page = _ConfirmFakePage()
    host = _ConfirmFakeHost(page)
    stages: list[str] = []
    polls = {"n": 0}
    blocked_input_during_wait = {"raised": False}

    class _Provider:
        spec = _make_confirm_spec()

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            async def _cleared() -> bool:
                polls["n"] += 1
                if polls["n"] == 1:
                    assert await session.url() == "https://example-bank.test/dashboard"
                    try:
                        await session.locator("#send-code").click()
                    except api.ConfirmationInputBlockedError:
                        blocked_input_during_wait["raised"] = True
                    return False
                return True

            outcome = await stage.wait_for_confirmation("doc_a", "sms-code-required", _cleared)
            assert outcome == "cleared"
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_a", kind="doc_a", period="2026-10", filename="doc-a.pdf")
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_b", kind="doc_b", period="2026-10", filename="doc-b.pdf")

        async def logoff(self, session: Any) -> None:
            session.logged_off = True

    req = api.FetchRequest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        confirmation_handback=True,
        confirmation_timeout_s=5.0,
    )
    res = asyncio.run(
        api.run_async_fetch(
            _Provider(),
            host,
            req,
            stage_dir=tmp_path / "stage",
            on_stage=stages.append,
            poll_interval=0.01,
        )
    )

    assert res.status == "ok"
    assert sorted(a.artifact_id for a in res.artifacts) == ["doc_a", "doc_b"]
    assert "confirmation_waiting" in stages
    assert blocked_input_during_wait["raised"] is True
    assert page.input_events == []
    assert page.logged_off is True
    assert host.closed is True

    _, manifest = api.load_manifest(res.manifest_path)
    assert manifest["schema_version"] == 1
    assert manifest["api_version"] == 2
    assert "observed" in manifest
    confs = manifest["observed"]["confirmations"]
    assert len(confs) == 1
    assert confs[0]["artifact"] == "doc_a"
    assert confs[0]["reason"] == "sms-code-required"
    assert confs[0]["outcome"] == "cleared"
    assert isinstance(confs[0]["waited_s"], (int, float))
    assert confs[0]["waited_s"] >= 0


def test_confirmation_handback_absent_from_manifest_when_unused(tmp_path: Path):
    page = _ConfirmFakePage()
    host = _ConfirmFakeHost(page)

    class _Provider:
        spec = _make_confirm_spec()

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_a", kind="doc_a", period="2026-10", filename="doc-a.pdf")
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_b", kind="doc_b", period="2026-10", filename="doc-b.pdf")

        async def logoff(self, session: Any) -> None:
            session.logged_off = True

    req = api.FetchRequest(period_start=date(2026, 10, 1), period_end=date(2026, 10, 31))
    res = asyncio.run(api.run_async_fetch(_Provider(), host, req, stage_dir=tmp_path / "stage"))
    assert res.status == "ok"
    _, manifest = api.load_manifest(res.manifest_path)
    assert "observed" not in manifest


def test_confirmation_handback_timeout_preserves_other_artifacts_and_runs_logoff(tmp_path: Path):
    page = _ConfirmFakePage()
    host = _ConfirmFakeHost(page)

    class _Provider:
        spec = _make_confirm_spec()

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            async def _never_cleared() -> bool:
                return False

            outcome = await stage.wait_for_confirmation("doc_a", "sms-confirmation-required", _never_cleared)
            assert outcome == "timed_out"
            stage.skip("doc_a", "sms-confirmation-required", exhausted=False)
            stage.record_coverage(
                "doc_a",
                covered_from="",
                covered_to="",
                exhausted=False,
                truncated_reason="sms-confirmation-required",
            )
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_b", kind="doc_b", period="2026-10", filename="doc-b.pdf")

        async def logoff(self, session: Any) -> None:
            session.logged_off = True

    req = api.FetchRequest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        confirmation_handback=True,
        confirmation_timeout_s=0.05,
    )
    res = asyncio.run(
        api.run_async_fetch(_Provider(), host, req, stage_dir=tmp_path / "stage", poll_interval=0.01)
    )

    assert res.status == "partial"
    assert [a.artifact_id for a in res.artifacts] == ["doc_b"]
    assert {"artifact": "doc_a", "reason": "sms-confirmation-required"} in res.skipped
    assert res.coverage["doc_a"]["exhausted"] is False
    assert res.coverage["doc_a"]["truncated_reason"] == "sms-confirmation-required"
    assert res.coverage["doc_b"]["exhausted"] is True
    assert page.logged_off is True
    assert host.closed is True

    _, manifest = api.load_manifest(res.manifest_path)
    assert manifest["observed"]["confirmations"][0]["outcome"] == "timed_out"
    assert manifest["observed"]["confirmations"][0]["waited_s"] >= 0.03


def test_confirmation_handback_unsupported_session_returns_unsupported(tmp_path: Path):
    page = _UnsupportedConfirmPage()
    host = _ConfirmFakeHost(page)

    class _Provider:
        spec = _make_confirm_spec()

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            async def _cleared() -> bool:
                return True

            outcome = await stage.wait_for_confirmation("doc_a", "sms-confirmation-required", _cleared)
            assert outcome == "unsupported"
            stage.skip("doc_a", "sms-confirmation-required", exhausted=False)
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_b", kind="doc_b", period="2026-10", filename="doc-b.pdf")

        async def logoff(self, session: Any) -> None:
            session.logged_off = True

    req = api.FetchRequest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        confirmation_handback=True,
    )
    res = asyncio.run(api.run_async_fetch(_Provider(), host, req, stage_dir=tmp_path / "stage"))

    assert res.status == "partial"
    assert page.logged_off is True
    _, manifest = api.load_manifest(res.manifest_path)
    assert manifest["observed"]["confirmations"] == [
        {
            "artifact": "doc_a",
            "reason": "sms-confirmation-required",
            "outcome": "unsupported",
            "waited_s": 0.0,
        }
    ]


def test_confirmation_handback_shared_budget_across_two_prompts(tmp_path: Path):
    page = _ConfirmFakePage()
    host = _ConfirmFakeHost(page)

    class _Provider:
        spec = _make_confirm_spec()

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            t0 = time.monotonic()

            async def _clear_after_delay() -> bool:
                return (time.monotonic() - t0) >= 0.08

            first = await stage.wait_for_confirmation("doc_a", "sms-code", _clear_after_delay, key="acct-1")
            assert first == "cleared"

            async def _never() -> bool:
                return False

            second = await stage.wait_for_confirmation("doc_a", "sms-code", _never, key="acct-2")
            assert second == "timed_out"
            stage.skip("doc_a", "sms-code", exhausted=False)
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_b", kind="doc_b", period="2026-10", filename="doc-b.pdf")

        async def logoff(self, session: Any) -> None:
            session.logged_off = True

    req = api.FetchRequest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        confirmation_handback=True,
        confirmation_timeout_s=0.14,
    )
    res = asyncio.run(
        api.run_async_fetch(_Provider(), host, req, stage_dir=tmp_path / "stage", poll_interval=0.01)
    )

    assert len(page.wait_calls) == 2
    assert page.wait_calls[1]["timeout_s"] < page.wait_calls[0]["timeout_s"]
    assert page.wait_calls[1]["timeout_s"] <= 0.08
    _, manifest = api.load_manifest(res.manifest_path)
    confs = manifest["observed"]["confirmations"]
    assert [c["outcome"] for c in confs] == ["cleared", "timed_out"]


def test_confirmation_handback_reappearing_prompt_not_waited_in_loop(tmp_path: Path):
    page = _ConfirmFakePage()
    host = _ConfirmFakeHost(page)

    class _Provider:
        spec = _make_confirm_spec()

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            async def _cleared() -> bool:
                return True

            first = await stage.wait_for_confirmation("doc_a", "sms-code", _cleared, key="step-1")
            assert first == "cleared"
            # Same prompt reappears after being cleared -> must NOT wait again.
            second = await stage.wait_for_confirmation("doc_a", "sms-code", _cleared, key="step-1")
            assert second == "timed_out"
            stage.skip("doc_a", "sms-code", exhausted=False)
            stage.add_bytes(SAMPLE_PDF, artifact_id="doc_b", kind="doc_b", period="2026-10", filename="doc-b.pdf")

        async def logoff(self, session: Any) -> None:
            session.logged_off = True

    req = api.FetchRequest(
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        confirmation_handback=True,
        confirmation_timeout_s=5.0,
    )
    res = asyncio.run(api.run_async_fetch(_Provider(), host, req, stage_dir=tmp_path / "stage"))

    assert len(page.wait_calls) == 1
    _, manifest = api.load_manifest(res.manifest_path)
    confs = manifest["observed"]["confirmations"]
    assert [c["outcome"] for c in confs] == ["cleared", "timed_out"]
    assert confs[1]["waited_s"] == 0.0
def test_facts_contract_example_provider_and_missing_facts(tmp_path: Path):
    """Manifest entries carry title, doc_type, scope, account_ref/product, and record facts_missing + warning."""
    # 1. ArtifactSpec does not carry static placement
    prov = ExampleBankProvider()
    spec_dict = prov.spec.to_dict()
    for a in spec_dict["artifacts"]:
        assert "placement" not in a

    # 2. Full example-bank fetch produces manifest entries with title, doc_type, scope, and account_ref
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        options={"account": "checking"},
    )
    res = asyncio.run(
        api.run_async_fetch(
            prov,
            _FakeHost(_FakePage(tmp_path)),
            req,
            stage_dir=tmp_path / "stage_example",
        )
    )
    assert res.status == "ok"
    assert res.manifest_path is not None
    manifest = json.loads(res.manifest_path.read_text(encoding="utf-8"))
    by_id = {e["artifact_id"]: e for e in manifest["artifacts"]}
    assert set(by_id) == {"csv", "pdf"}
    for aid, expected_doc_type in (("csv", "data_export"), ("pdf", "statement")):
        entry = by_id[aid]
        assert entry["doc_type"] == expected_doc_type
        assert entry["scope"] == "one"
        assert entry["account_ref"] == "checking"
        assert entry["title"]
        assert entry["title"] != entry["name"]
        assert "facts_missing" not in entry
    assert by_id["csv"]["currency"] == "USD"

    # 3. Generic meta mappings: provider-supplied title, account_number -> account_ref, hub -> product
    custom_spec = api.ProviderSpec(
        id="sample-facts",
        display_name="Sample Facts",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(
            api.ArtifactSpec(
                id="notice",
                description="Notice PDF",
                category="advice",
                format="pdf",
            ),
            api.ArtifactSpec(
                id="summary",
                description="Annual summary PDF",
                category="tax",
                format="pdf",
            ),
        ),
    )
    from statement_fetch._diagnostics import DiagnosticRecorder

    rec = DiagnosticRecorder()
    stage = api.Stage("sample-facts", tmp_path / "stage_custom", spec=custom_spec)
    stage.attach_diagnostics(rec)

    a_mapped = stage.add_bytes(
        SAMPLE_PDF,
        artifact_id="notice",
        kind="notice",
        period="2026-11-15",
        filename="sample-notice-1.pdf",
        scope="one",
        meta={"title": "Wire transfer confirmation", "account_number": "0011223344", "hub": "current"},
    )
    d_mapped = a_mapped.to_manifest_dict()
    assert d_mapped["title"] == "Wire transfer confirmation"
    assert d_mapped["doc_type"] == "advice"
    assert d_mapped["scope"] == "one"
    assert d_mapped["account_ref"] == "0011223344"
    assert d_mapped["product"] == "current"
    assert "facts_missing" not in d_mapped

    # Account-scoped artifact does not require account_ref
    a_acct = stage.add_bytes(
        SAMPLE_PDF,
        artifact_id="summary",
        kind="summary",
        period="2026",
        filename="sample-summary.pdf",
        scope="account",
    )
    d_acct = a_acct.to_manifest_dict()
    assert d_acct["doc_type"] == "tax"
    assert d_acct["scope"] == "account"
    assert "account_ref" not in d_acct
    assert "facts_missing" not in d_acct

    # 4. Missing account_ref/mask/product on a scope='one' artifact records facts_missing + diagnostic warning, still delivers
    a_missing = stage.add_bytes(
        SAMPLE_PDF,
        artifact_id="notice",
        kind="notice",
        period="2026-11-16",
        filename="sample-notice-2.pdf",
        scope="one",
    )
    d_missing = a_missing.to_manifest_dict()
    assert a_missing.valid is True
    assert d_missing["scope"] == "one"
    assert d_missing["facts_missing"] == ["account_ref"]
    assert "account_ref" not in d_missing

    # A product (e.g. a portal hub) places a per-product document without an account number.
    a_product = stage.add_bytes(
        SAMPLE_PDF,
        artifact_id="notice",
        kind="notice",
        period="2026-11-17",
        filename="sample-notice-3.pdf",
        scope="one",
        meta={"hub": "savings"},
    )
    d_product = a_product.to_manifest_dict()
    assert d_product["product"] == "savings"
    assert "facts_missing" not in d_product

    payload = stage.to_manifest_payload(diagnostics=rec.to_dict(include_steps=False))
    assert payload["status"] == "ok"
    warnings = payload.get("diagnostics", {}).get("warnings") or []
    assert any("account_ref" in w and "notice" in w for w in warnings), warnings
    assert any(m["action"] == "facts_missing" for m in rec.to_dict(include_steps=True).get("milestones", []))


def test_facts_doc_type_preserves_provider_meta_and_emits_category(tmp_path: Path):
    """Top-level doc_type must not shadow meta['doc_type']; catalog category is emitted under 'category'."""
    spec = api.ProviderSpec(
        id="sample-doctype",
        display_name="Sample DocType",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(
            api.ArtifactSpec(
                id="estatement",
                category="statement",
                format="pdf",
            ),
        ),
    )
    stage = api.Stage("sample-doctype", tmp_path / "stage", spec=spec)
    pdf = SAMPLE_PDF

    # Provider sets meta['doc_type']: top-level doc_type preserves it, category holds catalog category
    a_card = stage.add_bytes(
        pdf,
        artifact_id="estatement",
        kind="estatement",
        period="2026-11",
        filename="card-stmt.pdf",
        meta={"doc_type": "statement-credit-card", "account_ref": "card-001"},
    )
    d_card = a_card.to_manifest_dict()
    assert d_card["doc_type"] == "statement-credit-card"
    assert d_card["category"] == "statement"

    # Provider omits meta['doc_type']: top-level doc_type falls back to catalog category
    a_plain = stage.add_bytes(
        pdf,
        artifact_id="estatement",
        kind="estatement",
        period="2026-11",
        filename="plain-stmt.pdf",
        meta={"account_ref": "acct-001"},
    )
    d_plain = a_plain.to_manifest_dict()
    assert d_plain["doc_type"] == "statement"
    assert d_plain["category"] == "statement"


def test_facts_fallback_title_never_uses_description_and_uses_spec_title_or_category(tmp_path: Path):
    """Fallback titles use ArtifactSpec.title or generic category label, never developer description."""
    spec = api.ProviderSpec(
        id="sample-titles",
        display_name="Sample Titles",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(
            api.ArtifactSpec(
                id="current-pdf",
                description="Monthly PDF (operator note: requires manual 2FA click)",
                category="statement",
                format="pdf",
            ),
            api.ArtifactSpec(
                id="custom-stmt",
                title="Monthly statement",
                description="Internal note (never surface in UI)",
                category="statement",
                format="pdf",
            ),
            api.ArtifactSpec(id="exp", description="Raw export (dev note)", category="data_export", format="csv"),
            api.ArtifactSpec(id="tx", description="Tax form (dev note)", category="tax", format="pdf"),
            api.ArtifactSpec(id="hld", description="Positions (dev note)", category="holdings", format="pdf"),
            api.ArtifactSpec(id="adv", description="Notice (dev note)", category="advice", format="pdf"),
            api.ArtifactSpec(id="oth", description="Misc (dev note)", category="other", format="pdf"),
        ),
    )
    stage = api.Stage("sample-titles", tmp_path / "stage", spec=spec)
    pdf = SAMPLE_PDF

    a_desc = stage.add_bytes(pdf, artifact_id="current-pdf", kind="current-pdf", period="2026-11", filename="c.pdf")
    assert a_desc.title == "Statement (2026-11)"
    assert "operator note" not in a_desc.title
    assert "2FA" not in a_desc.title

    a_titled = stage.add_bytes(pdf, artifact_id="custom-stmt", kind="custom-stmt", period="2026-11", filename="m.pdf")
    assert a_titled.title == "Monthly statement (2026-11)"
    assert "Internal note" not in a_titled.title

    expected_by_id = {
        "exp": "Transactions export (2026-11)",
        "tx": "Tax document (2026-11)",
        "hld": "Holdings (2026-11)",
        "adv": "Advice (2026-11)",
        "oth": "Document (2026-11)",
    }
    for idx, (aid, expected_title) in enumerate(expected_by_id.items()):
        art = stage.add_bytes(
            b"synthetic",
            artifact_id=aid,
            kind=aid,
            period="2026-11",
            filename=f"cat-{idx}.dat",
            validator=lambda _: api.ValidationResult(valid=True),
        )
        assert art.title == expected_title
        assert "dev note" not in art.title


def test_facts_product_slug_normalization_and_invalid_leaves_missing(tmp_path: Path):
    """meta['hub'] -> product is normalized to ^[a-z][a-z0-9-]{0,31}$; invalid values stay empty."""
    spec = api.ProviderSpec(
        id="sample-hub",
        display_name="Sample Hub",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(
            api.ArtifactSpec(
                id="invest-pdf",
                category="statement",
                format="pdf",
            ),
        ),
    )
    stage = api.Stage("sample-hub", tmp_path / "stage", spec=spec)
    pdf = SAMPLE_PDF

    a_ok = stage.add_bytes(
        pdf,
        artifact_id="invest-pdf",
        kind="invest-pdf",
        period="2026-11",
        filename="inv-1.pdf",
        scope="one",
        meta={"hub": "General Investment"},
    )
    d_ok = a_ok.to_manifest_dict()
    assert d_ok["product"] == "general-investment"
    assert "facts_missing" not in d_ok

    a_under = stage.add_bytes(
        pdf,
        artifact_id="invest-pdf",
        kind="invest-pdf",
        period="2026-11",
        filename="inv-2.pdf",
        scope="one",
        meta={"hub": "Savings_Account (UK)!"},
    )
    assert a_under.to_manifest_dict()["product"] == "savings-account-uk"

    for idx, bad_hub in enumerate(("12345", "!!!", "a" * 33)):
        a_bad = stage.add_bytes(
            pdf,
            artifact_id="invest-pdf",
            kind="invest-pdf",
            period="2026-11",
            filename=f"inv-bad-{idx}.pdf",
            scope="one",
            meta={"hub": bad_hub},
        )
        d_bad = a_bad.to_manifest_dict()
        assert "product" not in d_bad
        assert d_bad["facts_missing"] == ["account_ref"]


def test_facts_rename_artifact_recomputes_facts_and_clears_resolved_warning(tmp_path: Path):
    """rename_artifact recomputes facts from updated meta without stale fallbacks and updates warnings."""
    spec = api.ProviderSpec(
        id="sample-rename",
        display_name="Sample Rename",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(
            api.ArtifactSpec(
                id="notice",
                description="Notice PDF",
                category="advice",
                format="pdf",
            ),
        ),
    )
    stage = api.Stage("sample-rename", tmp_path / "stage", spec=spec)
    pdf = SAMPLE_PDF

    a1 = stage.add_bytes(pdf, artifact_id="notice", kind="notice", period="2026-11", filename="n1.pdf", scope="one")
    assert a1.facts_missing == ("account_ref",)
    assert "facts_missing:notice:account_ref" in stage.warnings

    # Resolving account_ref via rename_artifact clears facts_missing and removes the stage warning
    r1 = stage.rename_artifact("n1.pdf", "n1-acct.pdf", meta_updates={"account_ref": "acct-42"})
    assert r1 is not None
    assert r1.account_ref == "acct-42"
    assert r1.facts_missing == ()
    assert "facts_missing" not in r1.to_manifest_dict()
    assert "facts_missing:notice:account_ref" not in stage.warnings

    # Clearing account_ref via rename_artifact must NOT keep stale account_ref and must re-record warning
    r2 = stage.rename_artifact("n1-acct.pdf", "n1-cleared.pdf", meta_updates={"account_ref": ""})
    assert r2 is not None
    assert r2.account_ref == ""
    assert "account_ref" not in r2.to_manifest_dict()
    assert r2.facts_missing == ("account_ref",)
    assert "facts_missing:notice:account_ref" in stage.warnings

    # With two artifacts missing account_ref, resolving only one keeps the warning until both are resolved
    stage.add_bytes(pdf, artifact_id="notice", kind="notice", period="2026-11", filename="n2.pdf", scope="one")
    stage.rename_artifact("n1-cleared.pdf", "n1-fixed.pdf", meta_updates={"account_ref": "acct-42"})
    assert "facts_missing:notice:account_ref" in stage.warnings
    stage.rename_artifact("n2.pdf", "n2-fixed.pdf", meta_updates={"account_ref": "acct-43"})
    assert "facts_missing:notice:account_ref" not in stage.warnings


def test_facts_runtime_scope_preserves_account_ref_and_mask(tmp_path: Path):
    """Per-file runtime facts: account_ref is always preserved regardless of scope, mask satisfies scope='one', multi clears currency."""
    spec = api.ProviderSpec(
        id="sample-runtime-facts",
        display_name="Sample Runtime Facts",
        target=api.WebTarget(login_url="https://sample.invalid/login", allowed_hosts=("sample.invalid",)),
        artifacts=(
            api.ArtifactSpec(id="stmt", category="statement", format="pdf"),
            api.ArtifactSpec(id="notice", category="advice", format="pdf"),
        ),
    )
    assert not hasattr(spec.artifacts[0], "placement")
    assert "placement" not in spec.to_dict()["artifacts"][0]

    stage = api.Stage("sample-runtime-facts", tmp_path / "stage", spec=spec)
    pdf = SAMPLE_PDF

    # 1. scope="account" MUST still preserve account_ref and mask when present in meta
    a_acct = stage.add_bytes(
        pdf,
        artifact_id="stmt",
        kind="stmt",
        period="2026-11",
        filename="acct.pdf",
        currency="eur",
        meta={"scope": "account", "account_number": "000100200300", "mask": "123456"},
    )
    d_acct = a_acct.to_manifest_dict()
    assert d_acct["scope"] == "account"
    assert d_acct["account_ref"] == "000100200300"
    assert d_acct["mask"] == "123456"
    assert d_acct["currency"] == "EUR"
    assert "facts_missing" not in d_acct

    # 2. scope="multi" preserves a single ISO-4217 currency (e.g. same-currency multi-pocket) and strips "ALL"
    a_multi = stage.add_bytes(
        pdf,
        artifact_id="stmt",
        kind="stmt",
        period="2026-11",
        filename="multi.pdf",
        currency="ALL",
        meta={"scope": "multi", "product": "current"},
    )
    d_multi = a_multi.to_manifest_dict()
    assert d_multi["scope"] == "multi"
    assert "currency" not in d_multi
    assert a_multi.currency == ""
    assert d_multi["product"] == "current"
    assert "facts_missing" not in d_multi

    a_multi_ccy = stage.add_bytes(
        pdf,
        artifact_id="stmt",
        kind="stmt",
        period="2026-11",
        filename="multi-gbp.pdf",
        currency="gbp",
        meta={"scope": "multi", "product": "savings"},
    )
    d_multi_ccy = a_multi_ccy.to_manifest_dict()
    assert d_multi_ccy["scope"] == "multi"
    assert d_multi_ccy["currency"] == "GBP"
    assert "facts_missing" not in d_multi_ccy

    # 3. scope="one" with mask satisfies identification (no facts_missing)
    a_mask = stage.add_bytes(
        pdf,
        artifact_id="notice",
        kind="notice",
        period="2026-11",
        filename="mask.pdf",
        meta={"scope": "one", "mask": "123456"},
    )
    d_mask = a_mask.to_manifest_dict()
    assert d_mask["scope"] == "one"
    assert d_mask["mask"] == "123456"
    assert "facts_missing" not in d_mask

    # 4. scope="one" missing account_ref, mask, and product flags facts_missing; rename with mask clears it
    a_one_missing = stage.add_bytes(
        pdf,
        artifact_id="notice",
        kind="notice",
        period="2026-11",
        filename="missing.pdf",
        meta={"scope": "one"},
    )
    assert a_one_missing.facts_missing == ("account_ref",)
    assert "facts_missing:notice:account_ref" in stage.warnings

    r_fixed = stage.rename_artifact("missing.pdf", "fixed.pdf", meta_updates={"mask": "654321"})
    assert r_fixed is not None
    assert r_fixed.mask == "654321"
    assert r_fixed.facts_missing == ()
    assert "facts_missing:notice:account_ref" not in stage.warnings


def test_delivery_cleans_temp_on_destination_read_error(tmp_path, monkeypatch):
    stage = api.Stage("example-bank", stage_dir=tmp_path / "stage")
    stage.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="current", period="2026-11", filename="sample.csv")
    manifest = stage.write_manifest()
    dest = tmp_path / "dest"
    dest.mkdir()
    target = dest / "sample.csv"
    target.write_bytes(b"original")
    original_open = Path.open

    def fail_read(path, *args, **kwargs):
        if path == target:
            raise OSError("destination read failed")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_read)
        with pytest.raises(OSError, match="destination read failed"):
            DirectorySink().deliver(manifest, config={"dir": str(dest)})
    assert list(dest.iterdir()) == [target]
    assert target.read_bytes() == b"original"


def test_run_async_fetch_preserves_all_fetch_request_fields_including_time_budget(tmp_path: Path):
    seen_reqs: list[api.FetchRequest] = []

    class _InspectReqProvider:
        spec = api.ProviderSpec(
            id="inspect-req",
            display_name="Inspect Req",
            target=api.WebTarget(
                login_url="https://sample.invalid/login",
                allowed_hosts=("sample.invalid",),
            ),
            artifacts=(api.ArtifactSpec(id="csv", validator=api.validate_csv),),
            options=(api.OptionSpec(name="mode", type="str", default="standard"),),
        )

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            seen_reqs.append(req)
            stage.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="out.csv")

        async def logoff(self, pg: api.Page) -> None:
            return None

    prov = _InspectReqProvider()
    req = api.FetchRequest(
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        explicit_range=True,
        artifacts=("all",),
        accounts=(),
        options={},
        login_timeout_s=123.0,
        confirmation_timeout_s=45.0,
        confirmation_handback=True,
        include_gated_history=True,
        skip_existing=True,
        existing_keys=("prior.csv",),
        time_budget_s=17.5,
    )
    res = asyncio.run(api.run_async_fetch(prov, _FakeHost(_FakePage(tmp_path)), req, stage_dir=tmp_path / "stage"))
    assert res.status == "ok"
    assert len(seen_reqs) == 1
    got = seen_reqs[0]
    assert got.artifacts == ("csv",)
    assert got.options == {"mode": "standard"}
    assert got.explicit_range is True
    assert got.login_timeout_s == 123.0
    assert got.confirmation_timeout_s == 45.0
    assert got.confirmation_handback is True
    assert got.include_gated_history is True
    assert got.skip_existing is True
    assert got.existing_keys == ("prior.csv",)
    assert got.time_budget_s == 17.5

    for bad_budget in (0.0, -5.0, float("nan"), float("inf"), True):
        bad_req = api.FetchRequest(
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            time_budget_s=bad_budget,  # type: ignore[arg-type]
        )
        with pytest.raises(ValueError, match="time_budget_s"):
            api.validate_fetch_request(prov, bad_req)


def test_run_async_fetch_preserves_warnings_and_download_timing_on_error_outcomes(tmp_path: Path):
    class _WarnThenFailProvider:
        spec = api.ProviderSpec(
            id="warn-fail",
            display_name="Warn Fail",
            target=api.WebTarget(
                login_url="https://sample.invalid/login",
                allowed_hosts=("sample.invalid",),
            ),
            artifacts=(
                api.ArtifactSpec(id="notice", category="advice", validator=api.validate_pdf),
                api.ArtifactSpec(id="csv", category="data_export", validator=api.validate_csv),
            ),
        )

        def __init__(self, *, stage_valid: bool) -> None:
            self._stage_valid = stage_valid

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            if self._stage_valid:
                stage.add_bytes(
                    SAMPLE_PDF,
                    artifact_id="notice",
                    kind="notice",
                    period="2026-11",
                    filename="notice.pdf",
                    meta={"scope": "one"},
                )
            stage.add_timing("dl.notice", 0.12)
            raise RuntimeError("boom after warning")

        async def logoff(self, pg: api.Page) -> None:
            return None

    # 1. Partial outcome: valid artifact with facts_missing warning + post-login exception
    res_partial = asyncio.run(
        api.run_async_fetch(
            _WarnThenFailProvider(stage_valid=True),
            _FakeHost(_FakePage(tmp_path)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)),
            stage_dir=tmp_path / "stage-partial",
        )
    )
    assert res_partial.status == "partial"
    assert res_partial.diagnostics.get("warnings") == ["facts_missing:notice:account_ref"]
    assert "download" in res_partial.timings_s
    assert res_partial.timings_s.get("dl.notice") == 0.12
    assert res_partial.manifest_path is not None
    _, manifest_partial = api.load_manifest(res_partial.manifest_path)
    assert res_partial.coverage == manifest_partial["coverage"]
    assert list(res_partial.errors) == manifest_partial["errors"]
    assert manifest_partial["diagnostics"]["warnings"] == res_partial.diagnostics["warnings"]

    # 2. Pure error outcome: no valid artifacts + post-login exception still preserves download timing
    res_err = asyncio.run(
        api.run_async_fetch(
            _WarnThenFailProvider(stage_valid=False),
            _FakeHost(_FakePage(tmp_path)),
            api.FetchRequest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)),
            stage_dir=tmp_path / "stage-err",
        )
    )
    assert res_err.status == "error"
    assert "download" in res_err.timings_s
    assert res_err.timings_s.get("dl.notice") == 0.12
    assert any("boom after warning" in e for e in res_err.errors)


def test_cli_include_gated_history_explicit_opt_in(tmp_path: Path, monkeypatch, capsys):
    seen_flags: list[bool] = []

    class _GatedHistoryProvider:
        spec = api.ProviderSpec(
            id="gated-bank",
            display_name="Gated Bank",
            target=api.WebTarget(
                login_url="https://sample.invalid/login",
                allowed_hosts=("sample.invalid",),
            ),
            artifacts=(api.ArtifactSpec(id="csv", validator=api.validate_csv),),
        )

        async def is_logged_in(self, pg: api.Page) -> bool:
            return True

        async def fetch(self, pg: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            seen_flags.append(req.include_gated_history)
            stage.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="out.csv")

        async def logoff(self, pg: api.Page) -> None:
            return None

    class _DummyHostPlugin:
        id = "dummy"
        target_kind = "web"

        def validate_config(self, cfg=None) -> None:
            return None

        def create(self, cfg=None):
            return _FakeHost(_FakePage(tmp_path))

        def check_health(self, cfg=None) -> dict[str, Any]:
            return {"ok": True}

    reg = api.PluginRegistry()
    reg.register_provider(_GatedHistoryProvider())
    reg.register_host(_DummyHostPlugin())
    monkeypatch.setattr(cli, "get_plugin_registry", lambda: reg)

    rc_default = cli.main(["fetch", "gated-bank", "--host", "dummy", "--month", "2026-11", "--json", "--quiet"])
    assert rc_default == 0
    _ = capsys.readouterr()

    rc_opt_in = cli.main(
        ["fetch", "gated-bank", "--host", "dummy", "--month", "2026-11", "--include-gated-history", "--json", "--quiet"]
    )
    assert rc_opt_in == 0
    _ = capsys.readouterr()

    assert seen_flags == [False, True]


@pytest.mark.parametrize("failure", ["error", "unresolved_row"])
def test_delivering_one_row_cannot_establish_scan_bounds(tmp_path: Path, failure: str) -> None:
    stage = api.Stage("example-bank", stage_dir=tmp_path)
    stage.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="statement", period="2026-11", filename="latest.csv")
    if failure == "error":
        stage.error("download failed", artifact_id="csv")
    else:
        stage.skip("csv", failure, exhausted=False)
    manifest = stage.to_manifest_payload(
        requested_artifacts=("csv",), period_start=date(2026, 3, 1), period_end=date(2026, 11, 30),
    )
    assert manifest["status"] == "partial"
    assert len(manifest["artifacts"]) == 1
    evidence = manifest["coverage"]["csv"]
    assert not evidence["exhausted"]
    assert evidence["covered_from"] == evidence["covered_to"] == ""


def test_listing_evidence_scopes_uncertainty_and_retains_real_scan_limit(tmp_path: Path) -> None:
    stage = api.Stage("example-bank", stage_dir=tmp_path)
    stage.record_listing_coverage(
        "pdf", date(2026, 1, 1), date(2026, 11, 30), account_refs=["111111", "222222"],
        unresolved={"111111": "unresolved_row"}, truncated_reason="page_cap", oldest=date(2026, 8, 31),
    )
    coverage = stage.coverage["pdf"]
    assert coverage["covered_from"] == "" and not coverage["exhausted"]
    rows = {row["account_ref"]: row for row in coverage["by_account"]}
    assert rows["111111"]["truncated_reason"] == "unresolved_row"
    assert not rows["111111"]["covered_from"] and not rows["111111"]["covered_to"]
    assert rows["222222"]["truncated_reason"] == "page_cap"
    assert rows["222222"]["covered_from"] == "2026-08-31"
    assert rows["222222"]["covered_to"] == "2026-11-30"
    stage.record_listing_coverage(
        "notice", date(2026, 1, 1), date(2026, 11, 30), account_refs=["111111", "222222"],
        unresolved={"": "unresolved_row"},
    )
    assert stage.coverage["notice"] == {
        "exhausted": False, "covered_from": "", "covered_to": "", "truncated_reason": "unresolved_row",
    }
