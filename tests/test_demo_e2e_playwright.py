"""Real Playwright/Chromium end-to-end tests against the bundled loopback demo portal and CDP host guard."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from statement_fetch import api, demo
from statement_fetch.providers.example_bank import ExampleBankProvider
from statement_fetch.sinks.directory import DirectorySink


def _browser_factories() -> list[tuple[str, Any]]:
    """Return available async_playwright factories in preference order (playwright, then patchright)."""
    found: list[tuple[str, Any]] = []
    try:
        from playwright.async_api import async_playwright as pw_factory

        found.append(("playwright", pw_factory))
    except ImportError:
        pass
    try:
        from patchright.async_api import async_playwright as pr_factory

        found.append(("patchright", pr_factory))
    except ImportError:
        pass
    return found


def _run_with_available_browser(coro_fn):
    require_browser = os.environ.get("SF_TEST_BROWSER", "").strip().lower() == "chromium"
    factories = _browser_factories()
    if not factories:
        if require_browser:
            pytest.fail("SF_TEST_BROWSER=chromium is set, but neither playwright nor patchright is installed")
        pytest.skip("neither playwright nor patchright is installed")
    last_missing: str | None = None
    for _name, factory in factories:
        try:
            return asyncio.run(coro_fn(factory))
        except Exception as exc:
            msg = str(exc)
            if any(m in msg for m in ("Executable doesn't exist", "browserType.launch", "BrowserType.launch")):
                last_missing = msg
                continue
            raise
    if require_browser:
        pytest.fail(f"SF_TEST_BROWSER=chromium is set, but Chromium binary is unavailable: {last_missing}")
    pytest.skip("Chromium binary unavailable in test environment")


def test_example_bank_real_playwright_against_demo_portal(tmp_path: Path):
    """Run ExampleBankProvider against the real loopback HTTP demo server."""
    with demo.run_demo_server() as base_url:
        provider = ExampleBankProvider(base_url=base_url)

        async def _auto_login_and_fetch(factory):
            host = api.PlaywrightHost(headless=True, playwright_factory=factory)
            orig_open = host.open

            async def _open_and_click_login(target: api.WebTarget):
                pg = await orig_open(target)
                await pg.locator('[data-testid="login-button"]').first().click(timeout_ms=5_000)
                await pg.wait_for_selector('[data-testid="dashboard-ready"]', timeout_ms=5_000)
                return pg

            host.open = _open_and_click_login  # type: ignore[method-assign]
            req = api.FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                artifacts=("csv", "pdf"),
                login_timeout_s=15.0,
            )
            res = await api.run_async_fetch(provider, host, req, stage_dir=tmp_path / "stage")
            if res.status == "error" and any(
                any(m in e for m in ("Executable doesn't exist", "browserType.launch", "BrowserType.launch"))
                for e in res.errors
            ):
                raise RuntimeError(res.errors[0])
            return res

        result = _run_with_available_browser(_auto_login_and_fetch)
        assert result.ok is True, f"Expected ok fetch, got {result.status}: {result.errors}"
        assert len(result.artifacts) == 2
        assert result.manifest_path is not None

        export_dir = tmp_path / "export"
        sres = DirectorySink().deliver(result.manifest_path, config={"dir": str(export_dir)})
        assert sres.ok is True
        assert len(sres.delivered) == 2
        assert Path(sres.details["manifest_path"]).is_file()


def test_playwright_cdp_host_guard_redirects_downloads_and_window_close():
    """Real Chromium test: CDP Fetch blocks single/multi-hop/POST 3xx to disallowed hosts, preserves goto & 302 downloads, detects close."""
    disallowed_hits: list[str] = []

    class _DisallowedHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/cors-doc.pdf":
                origin = self.headers.get("Origin") or ""
                self.send_response(HTTPStatus.OK)
                if origin:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Access-Control-Allow-Credentials", "true")
                    self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="cors-doc.pdf"')
                self.end_headers()
                self.wfile.write(demo.DEMO_PDF)
                return
            disallowed_hits.append(f"GET {self.path}")
            self.send_response(HTTPStatus.OK)
            self.end_headers()
            self.wfile.write(b"landed on disallowed")

        def do_POST(self):
            disallowed_hits.append(f"POST {self.path}")
            self.send_response(HTTPStatus.OK)
            self.end_headers()
            self.wfile.write(b"post landed on disallowed")

    evil_srv = ThreadingHTTPServer(("localhost", 0), _DisallowedHandler)
    evil_port = evil_srv.server_address[1]
    threading.Thread(target=evil_srv.serve_forever, daemon=True).start()

    class _AllowedHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/redir":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", f"http://localhost:{evil_port}/single-hop")
                self.end_headers()
                return
            if self.path == "/hop1":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/hop2")
                self.end_headers()
                return
            if self.path == "/hop2":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", f"http://localhost:{evil_port}/multi-hop")
                self.end_headers()
                return
            if self.path == "/hop307-1":
                self.send_response(HTTPStatus.TEMPORARY_REDIRECT)
                self.send_header("Location", "/hop307-2")
                self.end_headers()
                return
            if self.path == "/hop307-2":
                self.send_response(HTTPStatus.TEMPORARY_REDIRECT)
                self.send_header("Location", f"http://localhost:{evil_port}/multi-hop-307")
                self.end_headers()
                return
            if self.path == "/dl-redir":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/doc.pdf")
                self.end_headers()
                return
            if self.path == "/doc.pdf":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="doc.pdf"')
                self.end_headers()
                self.wfile.write(demo.DEMO_PDF)
                return
            if self.path == "/ok-redir":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/dashboard")
                self.end_headers()
                return
            if self.path == "/dashboard":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(
                    (
                        "<html><body><div id='dash'>ok</div>"
                        "<a id='dl-link' href='/dl-redir'>Download</a>"
                        "<a id='pop-dl' target='_blank' href='/doc.pdf'>PopDl</a>"
                        "<a id='pop-dl-redir' target='_blank' href='/dl-redir'>PopDlRedir</a>"
                        f"<a id='pop-evil' target='_blank' href='http://localhost:{evil_port}/popup-direct'>PopEvil</a>"
                        "<a id='pop-redir' target='_blank' href='/redir'>PopRedir</a>"
                        "<a id='pop-hop' target='_blank' rel='noopener' href='/hop1'>PopHop</a>"
                        "</body></html>"
                    ).encode("utf-8")
                )
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<html><body><form id='f' method='POST' action='/post-redir-evil'><button id='go' type='submit'>Go</button></form></body></html>"
            )

        def do_POST(self):
            if self.path == "/post-redir-evil":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", f"http://localhost:{evil_port}/post-landed")
                self.end_headers()
                return
            self.send_error(HTTPStatus.NOT_FOUND)

    good_srv = ThreadingHTTPServer(("127.0.0.1", 0), _AllowedHandler)
    good_port = good_srv.server_address[1]
    threading.Thread(target=good_srv.serve_forever, daemon=True).start()

    async def _run(factory):
        async with api.PlaywrightHost(headless=True, playwright_factory=factory) as host:
            pg = await host.open(api.WebTarget(login_url=f"http://127.0.0.1:{good_port}/", allowed_hosts=("127.0.0.1",)))
            # 1. Single-hop 302 -> disallowed
            with pytest.raises(Exception):  # noqa: B017 - Playwright raises driver-specific Error on aborted redirect
                await pg.goto(f"http://127.0.0.1:{good_port}/redir", timeout_ms=5_000)
            assert disallowed_hits == [], f"Single-hop 302 hit disallowed host: {disallowed_hits}"

            # 2. Multi-hop 302 (allowed -> allowed -> disallowed)
            with contextlib.suppress(Exception):
                await pg.goto(f"http://127.0.0.1:{good_port}/hop1", timeout_ms=5_000)
            await asyncio.sleep(0.3)
            assert disallowed_hits == [], f"Multi-hop 302 hit disallowed host: {disallowed_hits}"
            assert "localhost" not in await pg.url()

            # 2b. Multi-hop 307 (allowed -> allowed -> disallowed)
            with contextlib.suppress(Exception):
                await pg.goto(f"http://127.0.0.1:{good_port}/hop307-1", timeout_ms=5_000)
            await asyncio.sleep(0.3)
            assert disallowed_hits == [], f"Multi-hop 307 hit disallowed host: {disallowed_hits}"
            assert "localhost" not in await pg.url()

            # 3. POST -> 302 disallowed
            await pg.goto(f"http://127.0.0.1:{good_port}/", timeout_ms=5_000)
            await pg.locator("#go").first().click(timeout_ms=3_000)
            await asyncio.sleep(0.3)
            assert disallowed_hits == [], f"POST 302 hit disallowed host: {disallowed_hits}"
            assert "localhost" not in await pg.url()

            # 4. Allowed 302 -> /dashboard lands IMMEDIATELY without sleeping, and 302-to-download keeps dashboard alive!
            await pg.goto(f"http://127.0.0.1:{good_port}/ok-redir", timeout_ms=5_000)
            assert (await pg.url()).endswith("/dashboard")
            assert await pg.locator("#dash").count() == 1

            dl_path = await pg.download(api.Click("#dl-link"), suffixes=(".pdf",), timeout_s=10.0)
            assert dl_path.read_bytes() == demo.DEMO_PDF
            assert await pg.locator("#dash").count() == 1, "302-to-download must not destroy the dashboard page"

            # 4-pop-dl. target="_blank" direct & 302 attachment downloads keep dashboard alive
            pop_dl = await pg.download(api.Click("#pop-dl"), suffixes=(".pdf",), timeout_s=10.0)
            assert pop_dl.read_bytes() == demo.DEMO_PDF
            pop_dl_redir = await pg.download(api.Click("#pop-dl-redir"), suffixes=(".pdf",), timeout_s=10.0)
            assert pop_dl_redir.read_bytes() == demo.DEMO_PDF
            assert await pg.locator("#dash").count() == 1

            # 4a. target="_blank" popup: direct disallowed, single-hop 302 disallowed, AND multi-hop 302 disallowed
            await pg.locator("#pop-evil").first().click(timeout_ms=3_000)
            await pg.locator("#pop-redir").first().click(timeout_ms=3_000)
            await pg.locator("#pop-hop").first().click(timeout_ms=3_000)
            await asyncio.sleep(0.5)
            assert disallowed_hits == [], f"Popup hit disallowed host: {disallowed_hits}"

            # 4b. Page.fetch_bytes same-origin (absolute-path AND relative-path) vs redirect + streaming max_bytes cap + host-bound CORS
            raw_pdf, disp = await pg.fetch_bytes("/doc.pdf")
            assert raw_pdf == demo.DEMO_PDF and "doc.pdf" in disp
            raw_rel, _ = await pg.fetch_bytes("doc.pdf")
            assert raw_rel == demo.DEMO_PDF
            # Host was opened with allowed_hosts=("127.0.0.1",): cross-origin localhost is blocked even with same_origin_only=False
            with pytest.raises(ValueError):
                await pg.fetch_bytes(f"http://localhost:{evil_port}/cors-doc.pdf", same_origin_only=False)
            with pytest.raises(RuntimeError):
                await pg.fetch_bytes("/redir")
            with pytest.raises(RuntimeError):
                await pg.fetch_bytes("/doc.pdf", max_bytes=4)

            # 5. Closing the page raises WindowClosedError immediately on both Page and Locator
            await pg._page.close()
            with pytest.raises(api.WindowClosedError):
                await pg.url()
            with pytest.raises(api.WindowClosedError):
                await pg.locator("#dash").first().count()

        # 6. Host opened with ("127.0.0.1", "localhost") allows opt-in CORS fetch to localhost, while same_origin_only=True still blocks it
        async with api.PlaywrightHost(headless=True, playwright_factory=factory) as cors_host:
            pg2 = await cors_host.open(api.WebTarget(login_url=f"http://127.0.0.1:{good_port}/dashboard", allowed_hosts=("127.0.0.1", "localhost")))
            with pytest.raises(RuntimeError):
                await pg2.fetch_bytes(f"http://localhost:{evil_port}/cors-doc.pdf")
            cors_pdf, cors_disp = await pg2.fetch_bytes(
                f"http://localhost:{evil_port}/cors-doc.pdf",
                same_origin_only=False,
            )
            assert cors_pdf == demo.DEMO_PDF and "cors-doc.pdf" in cors_disp

    try:
        _run_with_available_browser(_run)
    finally:
        good_srv.shutdown()
        good_srv.server_close()
        evil_srv.shutdown()
        evil_srv.server_close()


def _find_installed_chromium_executable(pw: Any) -> str:
    import os

    exe = Path(pw.chromium.executable_path)
    if exe.is_file():
        return str(exe)
    cache_roots: list[Path] = []
    for env_key in ("PLAYWRIGHT_BROWSERS_PATH", "CI_BROWSER_CACHE"):
        raw = os.environ.get(env_key, "").strip()
        if raw and raw != "0":
            cache_roots.append(Path(raw))
    cache_roots.append(Path.home() / ".cache" / "ms-playwright")
    for cache_dir in cache_roots:
        if cache_dir.is_dir():
            candidates = sorted(cache_dir.glob("chromium-*/chrome-linux*/chrome"))
            if candidates:
                return str(candidates[-1])
    raise RuntimeError(f"Executable doesn't exist at {exe}")


def test_chrome_profile_host_and_cdp_attach_real_chromium_e2e(tmp_path: Path):
    """Real Chromium E2E for ChromeProfileHost (persistent 0o700 profile) and CdpChromeHost (DevToolsActivePort attach)."""
    import os
    import stat
    import subprocess

    from statement_fetch import _playwright

    with demo.run_demo_server() as base_url:
        provider = ExampleBankProvider(base_url=base_url)

        async def _run(factory):
            async with factory() as pw_probe:
                exe = _find_installed_chromium_executable(pw_probe)

            # 1. ChromeProfileHost with dedicated persistent 0o700 profile against demo portal
            profile_dir = tmp_path / "chrome-prof"
            prof_host = api.ChromeProfileHost(
                channel=None,
                executable_path=exe,
                profile_dir=profile_dir,
                headless=True,
                playwright_factory=factory,
            )
            orig_open = prof_host.open
            observed_webdriver: list[Any] = []

            async def _open_and_login(target: api.WebTarget):
                pg = await orig_open(target)
                observed_webdriver.append(await pg.evaluate("() => navigator.webdriver"))
                await pg.locator('[data-testid="login-button"]').first().click(timeout_ms=5_000)
                await pg.wait_for_selector('[data-testid="dashboard-ready"]', timeout_ms=5_000)
                return pg

            prof_host.open = _open_and_login  # type: ignore[method-assign]
            req = api.FetchRequest(
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                artifacts=("csv", "pdf"),
                login_timeout_s=15.0,
            )
            res = await api.run_async_fetch(provider, prof_host, req, stage_dir=tmp_path / "stage-chrome")
            assert res.ok is True, f"ChromeProfileHost fetch failed: {res.status}: {res.errors}"
            assert observed_webdriver == [False], f"Expected navigator.webdriver=False, got {observed_webdriver}"
            assert len(res.artifacts) == 2
            assert profile_dir.is_dir()
            if os.name != "nt":
                assert stat.S_IMODE(profile_dir.stat().st_mode) == 0o700

            # 2. CdpChromeHost attaching to an external Chromium via DevToolsActivePort
            ext_profile = tmp_path / "ext-chrome"
            ext_profile.mkdir()
            stderr_log = ext_profile / "chromium.stderr.log"
            stderr_fh = stderr_log.open("wb")
            proc = subprocess.Popen(
                [
                    exe,
                    f"--user-data-dir={ext_profile}",
                    "--remote-debugging-port=0",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--no-proxy-server",
                    "--password-store=basic",
                    "--use-mock-keychain",
                    "--headless=new",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=stderr_fh,
            )
            try:
                dap = ext_profile / "DevToolsActivePort"
                for _ in range(300):
                    if dap.is_file() and dap.stat().st_size > 0:
                        break
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.05)
                if not dap.is_file():
                    stderr_fh.flush()
                    tail = stderr_log.read_text(errors="replace")[-500:]
                    raise AssertionError(
                        f"External Chromium did not write DevToolsActivePort "
                        f"(rc={proc.poll()}): {tail}"
                    )
                ws_url = _playwright.parse_devtools_active_port(dap)

                cdp_host = api.CdpChromeHost(cdp_url=ws_url, playwright_factory=factory)
                orig_cdp_open = cdp_host.open

                async def _cdp_open_and_login(target: api.WebTarget):
                    pg = await orig_cdp_open(target)
                    await pg.show_tab()
                    await pg.locator('[data-testid="login-button"]').first().click(timeout_ms=5_000)
                    await pg.wait_for_selector('[data-testid="dashboard-ready"]', timeout_ms=5_000)
                    return pg

                cdp_host.open = _cdp_open_and_login  # type: ignore[method-assign]
                res2 = await api.run_async_fetch(provider, cdp_host, req, stage_dir=tmp_path / "stage-cdp")
                assert res2.ok is True, f"CdpChromeHost fetch failed: {res2.status}: {res2.errors}"
                assert len(res2.artifacts) == 2

                # External Chromium must still be running after CdpChromeHost.close()
                await asyncio.sleep(0.2)
                assert proc.poll() is None, "CdpChromeHost.close() terminated external Chrome!"
            finally:
                proc.terminate()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=3)
                if proc.poll() is None:
                    proc.kill()
                stderr_fh.close()

        _run_with_available_browser(_run)


def test_native_page_popup_interstitial_download_captured_and_popup_closed(tmp_path: Path):
    """Real Chromium E2E: target=_blank HTML wait page that triggers a PDF download is captured & popup closed."""

    class _InterstitialHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/wait.jsp":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(
                    b"<html><body>Generating PDF...<script>setTimeout(() => { location.href = '/report.pdf'; }, 100);</script></body></html>"
                )
                return
            if self.path == "/report.pdf":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="interstitial.pdf"')
                self.end_headers()
                self.wfile.write(demo.DEMO_PDF)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b'<html><body><a id="pop-wait" target="_blank" href="/wait.jsp">Export</a></body></html>')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _InterstitialHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    async def _run(factory):
        async with factory() as pw_probe:
            exe = _find_installed_chromium_executable(pw_probe)
        async with api.ChromeProfileHost(
            channel=None,
            executable_path=exe,
            profile_dir=tmp_path / "pop-prof",
            headless=True,
            playwright_factory=factory,
        ) as host:
            pg = await host.open(api.WebTarget(login_url=f"http://127.0.0.1:{port}/", allowed_hosts=("127.0.0.1",)))
            saved = await pg.download(api.Click("#pop-wait"), suffixes=(".pdf",), timeout_s=8.0)
            assert saved.is_file() and saved.read_bytes() == demo.DEMO_PDF
            assert host._ctx is not None
            assert len(host._ctx.pages) == 1, f"Expected download-only popup to close, left {len(host._ctx.pages)} pages"

    try:
        _run_with_available_browser(_run)
    finally:
        srv.shutdown()
        srv.server_close()


def test_native_page_flight_recorder_captures_loopback_http_and_console_errors(tmp_path: Path):
    """Real Chromium E2E: NativePage records redacted HTTP 403/500 + console.error into network-errors.json."""

    class _ErrHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path.startswith("/api/export"):
                self.send_response(HTTPStatus.FORBIDDEN)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", "sid=SUPERSECRETCOOKIE")
                self.end_headers()
                self.wfile.write(b'{"error":"denied"}')
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body><h1>Portal</h1></body></html>")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ErrHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    class _FailingProvider:
        spec = api.ProviderSpec(
            id="loopback-err",
            display_name="Loopback Err",
            target=api.WebTarget(
                login_url=f"http://127.0.0.1:{port}/",
                allowed_hosts=("127.0.0.1",),
            ),
            artifacts=(api.ArtifactSpec(id="pdf", default=True),),
        )

        async def is_logged_in(self, session: api.Page) -> bool:
            return True

        async def fetch(self, session: api.Page, req: api.FetchRequest, stage: api.Stage) -> None:
            await session.evaluate(
                "async () => { "
                "console.error('export failed token=SECRET_CONSOLE_VAL'); "
                "await fetch('/api/export?token=SECRET_QUERY_VAL').catch(() => {}); "
                "}"
            )
            await session.sleep(0.1)
            raise RuntimeError("simulated export failure")

        async def logoff(self, session: api.Page) -> None:
            return None

    async def _run(factory):
        debug_dir = tmp_path / "debug-bundle"
        host = api.PlaywrightHost(headless=True, playwright_factory=factory)
        req = api.FetchRequest(
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            artifacts=("pdf",),
            login_timeout_s=15.0,
        )
        res = await api.run_async_fetch(
            _FailingProvider(),
            host,
            req,
            stage_dir=tmp_path / "stage",
            debug_dir=debug_dir,
        )
        if res.status == "error" and any(
            any(m in e for m in ("Executable doesn't exist", "browserType.launch", "BrowserType.launch"))
            for e in res.errors
        ):
            raise RuntimeError(res.errors[0])
        assert res.status == "error"
        net_path = debug_dir / "network-errors.json"
        assert net_path.is_file()
        assert (net_path.stat().st_mode & 0o777) == 0o600
        raw = net_path.read_text(encoding="utf-8")
        assert "SECRET_QUERY_VAL" not in raw
        assert "SECRET_CONSOLE_VAL" not in raw
        assert "SUPERSECRETCOOKIE" not in raw
        events = json.loads(raw)["events"]
        assert any(e.get("kind") == "response" and e.get("status") == 403 and "?" not in e.get("url", "") for e in events)
        assert any(e.get("kind") == "console_error" for e in events)
        assert "network-errors.json" not in json.dumps(res.diagnostics)

    try:
        _run_with_available_browser(_run)
    finally:
        srv.shutdown()
        srv.server_close()
