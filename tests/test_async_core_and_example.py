"""Contract and regression tests for the public OSS core (`api`, `page`, `cli`, `DirectorySink`, `ExampleBankProvider`, `demo`)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import stat
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import statement_fetch
from statement_fetch import _playwright, _runner, _validators, api, cli, demo
from statement_fetch.providers.example_bank import ExampleBankProvider
from statement_fetch.sinks.directory import DirectorySink

SAMPLE_CSV = b"Date,Description,Amount,Currency,Balance\n2026-11-30,PAYROLL,1000.00,USD,2500.00\n"
HEADER_ONLY_CSV = b"Date,Description,Amount,Currency,Balance\n"
SAMPLE_PDF = b"%PDF-1.4\n% synthetic statement fixture\n%%EOF\n"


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

    def __init__(self, fake_page: _FakePage, *, live_view_url: str = "") -> None:
        self.fake_page = fake_page
        self.live_view_url = live_view_url
        self.closed = False
        self.opened_url = ""
        self.opened_hosts: tuple[str, ...] = ()

    async def open(self, url: str, *, allowed_hosts: tuple[str, ...]):
        self.opened_url = url
        self.opened_hosts = allowed_hosts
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
            login_url="https://sample.invalid/login",
            allowed_hosts=("sample.invalid",),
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
        closed = False

        async def open(self, url: str, *, allowed_hosts: tuple[str, ...]):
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
            login_url="https://sample.invalid/login",
            allowed_hosts=("sample.invalid",),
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
            assert resp.read() == demo.DEMO_PDF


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
            login_url="https://demo.example-bank.invalid/login",
            allowed_hosts=("demo.example-bank.invalid",),
            artifacts=(api.ArtifactSpec(id="csv", validator=api.validate_csv),),
            options=(
                api.OptionSpec(name="base_url", type="str", default=""),
                api.OptionSpec(name="include_closed", type="bool", default=False),
            ),
            supports_accounts=True,
        )

        def resolve_target(self, req: api.FetchRequest | api.AccountsRequest) -> tuple[str, tuple[str, ...]]:
            custom = str(req.options.get("base_url") or "")
            if custom:
                return f"{custom}/login", ("127.0.0.1",)
            return self.spec.login_url, self.spec.allowed_hosts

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
    assert data["allowed_hosts"] == list(spec.allowed_hosts)
    assert isinstance(data["artifacts"], list) and len(data["artifacts"]) == len(spec.artifacts)
    assert all("validator" not in a for a in data["artifacts"])
    assert isinstance(data["options"], list)
    assert isinstance(data["supports_accounts"], bool)

    rc = cli.main(["providers", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    ex = next(p for p in payload["providers"] if p["id"] == "example-bank")
    assert ex == data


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
            login_url="https://sample.invalid/login",
            allowed_hosts=("sample.invalid",),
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
    st_mix.add_bytes(b"not-a-pdf", artifact_id="pdf", kind="stmt", period="2026-11", filename="bad.pdf")
    mp_mix = st_mix.write_manifest()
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

    # 4. Stage.reuse_existing rejects in-stage symlinks and unlinks invalid prior files so re-download succeeds
    st_re = api.Stage("example-bank", stage_dir=tmp_path / "re-stage", spec=ExampleBankProvider().spec)
    real_csv = st_re.root / "real.csv"
    real_csv.write_bytes(SAMPLE_CSV)
    (st_re.root / "link.csv").symlink_to(real_csv)
    assert st_re.reuse_existing("link.csv", artifact_id="csv", kind="txns", period="2026-11") is None
    bad_prior = st_re.root / "retry.csv"
    bad_prior.write_bytes(b"<html>stale error</html>")
    assert st_re.reuse_existing("retry.csv", artifact_id="csv", kind="txns", period="2026-11") is None
    assert not bad_prior.exists()
    st_re.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="retry.csv")
    assert (st_re.root / "retry.csv").is_file()

    # 5. Stage.add preserves file extension on temp path passed to custom validator
    seen_suffixes: list[str] = []

    def _suffix_validator(p: Path) -> api.ValidationResult:
        seen_suffixes.append(p.suffix)
        return api.ValidationResult(valid=p.suffix == ".csv", kind="csv")

    st_sfx = api.Stage("example-bank", stage_dir=tmp_path / "sfx-stage")
    art_sfx = st_sfx.add_bytes(SAMPLE_CSV, artifact_id="csv", kind="txns", period="2026-11", filename="x.csv", validator=_suffix_validator)
    assert art_sfx.valid is True and seen_suffixes == [".csv"]

    # 6. ProviderSpec rejects uppercase artifact IDs, scheme-ful hosts, off-allowlist login_url, duplicates
    with pytest.raises(ValueError, match="artifact id"):
        api.ProviderSpec(id="p", display_name="P", login_url="https://sample.invalid/", allowed_hosts=("sample.invalid",), artifacts=(api.ArtifactSpec(id="CSV"),))
    with pytest.raises(ValueError, match="allowed_host"):
        api.ProviderSpec(id="p", display_name="P", login_url="https://sample.invalid/", allowed_hosts=("https://sample.invalid/",), artifacts=(api.ArtifactSpec(id="csv"),))
    with pytest.raises(ValueError, match="login_url"):
        api.ProviderSpec(id="p", display_name="P", login_url="https://other.example/", allowed_hosts=("sample.invalid",), artifacts=(api.ArtifactSpec(id="csv"),))

    # 7. CLI catches bad base_url, --skip-existing without --output-dir, unknown opt on options=(), and invalid bool
    assert cli.main(["fetch", "example-bank", "--opt", "base_url=http://evil.example", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"
    assert cli.main(["fetch", "example-bank", "--skip-existing", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"

    no_opt_spec = api.ProviderSpec(
        id="no-opt",
        display_name="No Opt",
        login_url="https://sample.invalid/login",
        allowed_hosts=("sample.invalid",),
        artifacts=(api.ArtifactSpec(id="csv"),),
    )
    with pytest.raises(ValueError, match="Unknown option"):
        api.parse_provider_options(["typo=1"], no_opt_spec)
    bool_spec = api.ProviderSpec(
        id="bool-opt",
        display_name="Bool Opt",
        login_url="https://sample.invalid/login",
        allowed_hosts=("sample.invalid",),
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
        asyncio.run(ph.open("https://example.invalid/", allowed_hosts=("example.invalid",)))

    dl_leak_dir = tmp_path / "pw-dl-leak"
    dl_leak_dir.mkdir()
    (dl_leak_dir / "001-stmt.pdf").write_bytes(SAMPLE_PDF)

    class _HangingCtx:
        async def close(self) -> None:
            await asyncio.sleep(60)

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
