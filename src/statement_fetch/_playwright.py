"""Local Playwright/Chromium host (`PlaywrightHost`), `NativePage`, and CDP `Fetch` host confinement."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import shutil
import tempfile
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from ._contracts import (
    Click,
    DownloadMismatchError,
    DownloadTimeoutError,
    DownloadTrigger,
    Evaluate,
    FrameLocator,
    Keyboard,
    Locator,
    Page,
    WindowClosedError,
)
from ._runner import allowed_document, fetch_same_origin_bytes
from ._staging import sanitize_filename

log = logging.getLogger("statement-fetch.playwright")


class _NativeLocator:
    def __init__(self, loc: Any, check_state: Callable[[], None] | None = None) -> None:
        self._loc = loc
        self._check_state = check_state

    def _check(self) -> None:
        if self._check_state is not None:
            self._check_state()

    def first(self) -> _NativeLocator:
        return _NativeLocator(self._loc.first, self._check_state)

    def nth(self, index: int) -> _NativeLocator:
        return _NativeLocator(self._loc.nth(int(index)), self._check_state)

    async def count(self) -> int:
        self._check()
        return int(await self._loc.count())

    async def click(self, *, timeout_ms: int = 10_000, force: bool = False) -> None:
        self._check()
        kwargs: dict[str, Any] = {"timeout": timeout_ms}
        if force:
            kwargs["force"] = True
        await self._loc.click(**kwargs)

    async def fill(self, value: str, *, timeout_ms: int = 10_000) -> None:
        self._check()
        await self._loc.fill(value, timeout=timeout_ms)

    async def select_option(self, value: str, *, timeout_ms: int = 10_000) -> None:
        self._check()
        await self._loc.select_option(value, timeout=timeout_ms)

    async def press(self, key: str, *, timeout_ms: int = 5_000) -> None:
        self._check()
        await self._loc.press(key, timeout=timeout_ms)

    async def inner_text(self, *, timeout_ms: int = 5_000) -> str:
        self._check()
        return str(await self._loc.inner_text(timeout=timeout_ms) or "")

    async def get_attribute(self, name: str, *, timeout_ms: int = 5_000) -> str | None:
        self._check()
        val = await self._loc.get_attribute(name, timeout=timeout_ms)
        return None if val is None else str(val)


class _NativeFrameLocator:
    def __init__(self, fl: Any, check_state: Callable[[], None] | None = None) -> None:
        self._fl = fl
        self._check_state = check_state

    def locator(self, selector: str) -> _NativeLocator:
        return _NativeLocator(self._fl.locator(selector), self._check_state)

    def frame_locator(self, selector: str) -> _NativeFrameLocator:
        return _NativeFrameLocator(self._fl.frame_locator(selector), self._check_state)


class _NativeKeyboard:
    def __init__(self, kb: Any) -> None:
        self._kb = kb

    async def press(self, key: str) -> None:
        await self._kb.press(key)

    async def type(self, text: str) -> None:
        await self._kb.type(text)


def _supports_isolated_context(page: Any) -> bool:
    eval_fn = getattr(page, "evaluate", None)
    if eval_fn is None:
        return False
    try:
        return "isolated_context" in inspect.signature(eval_fn).parameters
    except (TypeError, ValueError):
        return False


class NativePage:
    """Async `Page` directly wrapping a Playwright or Patchright async Page."""

    def __init__(self, page: Any, download_dir: Path, *, allowed_hosts: tuple[str, ...] = ()) -> None:
        self._page = page
        self._download_dir = Path(download_dir)
        self._download_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._allowed_hosts = tuple(allowed_hosts)
        self._has_isolated_ctx = _supports_isolated_context(page)
        self._dl_seq = 0

    def bind_page(self, page: Any) -> None:
        self._page = page
        self._has_isolated_ctx = _supports_isolated_context(page)

    def _check_state(self) -> None:
        if self._page.is_closed():
            raise WindowClosedError("Browser window was closed")

    @property
    def keyboard(self) -> Keyboard:
        self._check_state()
        return _NativeKeyboard(self._page.keyboard)

    async def url(self) -> str:
        self._check_state()
        return str(self._page.url or "")

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> None:
        self._check_state()
        await self._page.goto(url, wait_until=wait_until, timeout=timeout_ms)

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        self._check_state()
        kwargs: dict[str, Any] = {"isolated_context": False} if self._has_isolated_ctx else {}
        coro = (
            self._page.evaluate(expression, **kwargs)
            if arg is None
            else self._page.evaluate(expression, arg, **kwargs)
        )
        return await asyncio.wait_for(coro, timeout=timeout_s)

    def locator(self, selector: str) -> Locator:
        return _NativeLocator(self._page.locator(selector), self._check_state)

    def frame_locator(self, selector: str) -> FrameLocator:
        return _NativeFrameLocator(self._page.frame_locator(selector), self._check_state)

    async def wait_for_selector(self, selector: str, *, timeout_ms: int = 15_000) -> None:
        self._check_state()
        await self._page.wait_for_selector(selector, timeout=timeout_ms)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, float(seconds)))

    async def download(
        self,
        trigger: DownloadTrigger,
        *,
        suffixes: tuple[str, ...] = (),
        timeout_s: float = 30.0,
    ) -> Path:
        self._check_state()
        self._dl_seq += 1
        seq = self._dl_seq
        trigger_done = False
        try:
            async with self._page.expect_download(timeout=int(max(1.0, timeout_s) * 1000)) as dl_info:
                if isinstance(trigger, Click):
                    target: Any = self._page
                    for frame_sel in trigger.frames:
                        target = target.frame_locator(frame_sel)
                    click_kwargs: dict[str, Any] = {"timeout": trigger.timeout_ms}
                    if trigger.force:
                        click_kwargs["force"] = True
                    loc = target.locator(trigger.selector)
                    chosen = loc.first if trigger.nth == 0 else loc.nth(trigger.nth)
                    await chosen.click(**click_kwargs)
                elif isinstance(trigger, Evaluate):
                    await self.evaluate(trigger.expression, trigger.arg, timeout_s=timeout_s)
                else:
                    raise TypeError(f"Unsupported download trigger: {trigger!r}")
                trigger_done = True
            dl = await asyncio.wait_for(dl_info.value, timeout=timeout_s)
        except Exception as exc:
            if trigger_done and (isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or type(exc).__name__ == "TimeoutError"):
                raise DownloadTimeoutError(f"Timed out waiting for download ({suffixes or 'any'}) after {timeout_s}s") from exc
            raise
        raw_suggested = str(getattr(dl, "suggested_filename", "") or f"download-{seq}.bin")
        try:
            suggested = sanitize_filename(raw_suggested)
        except ValueError:
            suggested = f"download-{seq}.bin"
        if suffixes and not any(suggested.lower().endswith(s.lower()) for s in suffixes):
            if hasattr(dl, "delete"):
                with contextlib.suppress(Exception):
                    await dl.delete()
            raise DownloadMismatchError(f"Downloaded file {suggested!r} did not match expected suffixes {suffixes!r}")
        dest = self._download_dir / f"{seq:03d}-{suggested}"
        await asyncio.wait_for(dl.save_as(str(dest)), timeout=timeout_s)
        return dest

    async def fetch_bytes(
        self,
        url: str,
        *,
        same_origin_only: bool = True,
        timeout_s: float = 45.0,
        max_bytes: int = 32 * 1024 * 1024,
    ) -> tuple[bytes, str]:
        return await fetch_same_origin_bytes(
            self,
            url,
            allowed_hosts=self._allowed_hosts,
            same_origin_only=same_origin_only,
            timeout_s=timeout_s,
            max_bytes=max_bytes,
        )


def _spawn_task(tasks: set[asyncio.Task[Any]], coro: Any) -> None:
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _attach_cdp_host_guard(
    ctx: Any,
    page: Any,
    allowed_hosts: tuple[str, ...],
    *,
    tasks: set[asyncio.Task[Any]] | None = None,
) -> bool:
    """Enforce top-level Document host confinement via native Chromium CDP `Fetch.enable`.

    Intercepts every top-level navigation AND every HTTP 3xx redirect hop (GET/HEAD/POST/multi-hop)
    before Chromium contacts a disallowed host, while preserving Chromium's native TLS stack,
    `page.goto()` redirect semantics, and streaming 302-to-attachment downloads. Subframes are left
    unblocked so 3rd-party CAPTCHA/2FA iframes continue to work.
    """
    if not hasattr(ctx, "new_cdp_session"):
        return False
    task_bag = tasks if tasks is not None else set()
    try:
        cdp = await ctx.new_cdp_session(page)
        if not hasattr(cdp, "on"):
            return False
        tree = await cdp.send("Page.getFrameTree")
        main_frame_id = str(((tree or {}).get("frameTree") or {}).get("frame", {}).get("id") or "")
        await cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})
    except Exception as exc:
        log.debug("CDP Fetch guard unavailable, falling back to route guard: %s", exc)
        return False

    async def _on_paused(params: dict[str, Any]) -> None:
        req_id = params.get("requestId")
        if not req_id:
            return
        url = str((params.get("request") or {}).get("url") or "")
        frame_id = str(params.get("frameId") or "")
        is_top = (not main_frame_id) or (not frame_id) or (frame_id == main_frame_id)
        try:
            if is_top and not allowed_document(url, hosts=allowed_hosts):
                await cdp.send("Fetch.failRequest", {"requestId": req_id, "errorReason": "BlockedByClient"})
            else:
                await cdp.send("Fetch.continueRequest", {"requestId": req_id})
        except Exception:
            pass

    cdp.on("Fetch.requestPaused", lambda p: _spawn_task(task_bag, _on_paused(p)))
    return True


async def _safe_goto(page: Any, url: str) -> None:
    with contextlib.suppress(Exception):
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)


async def _install_host_guard(
    ctx: Any,
    page: Any,
    allowed_hosts: tuple[str, ...],
    *,
    tasks: set[asyncio.Task[Any]] | None = None,
) -> None:
    """Install combined context-level route guard + race-free per-page CDP `Fetch.enable` guard.

    Context-level `ctx.route` blocks disallowed direct navigations even on newly opened popups
    (`target="_blank"` / `window.open`) before any network egress. For any popup whose first
    navigation starts before CDP `Fetch.enable` is active, it attaches CDP and resolves any
    redirect chain hop-by-hop (up to 10 hops) so multi-hop popup redirects cannot escape confinement.
    """
    task_bag = tasks if tasks is not None else set()
    cdp_supported = await _attach_cdp_host_guard(ctx, page, allowed_hosts, tasks=task_bag)
    guarded_pages: weakref.WeakSet[Any] = weakref.WeakSet()
    if cdp_supported:
        guarded_pages.add(page)
    page_locks: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()

    async def _guard(route: Any) -> None:
        req = route.request
        is_top = False
        req_page: Any = None
        if req.is_navigation_request():
            try:
                frame = req.frame
                is_top = frame is None or getattr(frame, "parent_frame", None) is None
                if is_top and frame is not None:
                    req_page = getattr(frame, "page", None)
            except Exception:
                is_top = True
        if is_top and not allowed_document(req.url, hosts=allowed_hosts):
            await route.abort()
            return
        if is_top and (not cdp_supported or req_page is None or req_page not in guarded_pages):
            if cdp_supported and req_page is not None and req_page not in guarded_pages:
                lock = page_locks.get(req_page)
                if lock is None:
                    lock = asyncio.Lock()
                    page_locks[req_page] = lock
                async with lock:
                    if req_page not in guarded_pages:
                        if await _attach_cdp_host_guard(ctx, req_page, allowed_hosts, tasks=task_bag):
                            guarded_pages.add(req_page)
            # Popup's first navigation (or non-CDP fallback) is not covered by CDP Fetch.enable yet;
            # resolve any 3xx redirect chain hop-by-hop before continuing.
            if hasattr(route, "fetch"):
                cur_url = req.url
                cur_method = str(getattr(req, "method", "GET") or "GET").upper()
                try:
                    resp = await route.fetch(max_redirects=0)
                except Exception:
                    await route.abort()
                    return
                for _hop in range(10):
                    if not (300 <= resp.status < 400):
                        break
                    loc = resp.headers.get("location") or resp.headers.get("Location") or ""
                    if not loc:
                        break
                    dest = urljoin(cur_url, loc.strip())
                    if not allowed_document(dest, hosts=allowed_hosts):
                        await route.abort()
                        return
                    if req_page is not None and req_page in guarded_pages:
                        await route.abort()
                        _spawn_task(task_bag, _safe_goto(req_page, dest))
                        return
                    cur_url = dest
                    if resp.status in (307, 308):
                        next_method = cur_method
                        if next_method not in ("GET", "HEAD"):
                            await route.abort()
                            return
                    else:
                        next_method = "GET"
                    cur_method = next_method
                    try:
                        resp = await route.fetch(url=dest, method=next_method, max_redirects=0)
                    except Exception:
                        await route.abort()
                        return
                else:
                    # Exceeded redirect hop limit -> fail closed.
                    await route.abort()
                    return
                await route.fulfill(response=resp)
                return
        await route.continue_()

    await ctx.route("**/*", _guard)


def check_playwright_available() -> dict[str, Any]:
    """Check whether Playwright (or Patchright) and a Chromium executable are available."""
    pkg = ""
    factory: Any = None
    for mod_name in ("playwright.async_api", "patchright.async_api"):
        try:
            mod = __import__(mod_name, fromlist=["async_playwright"])
            factory = getattr(mod, "async_playwright", None)
            if factory is not None:
                pkg = mod_name.split(".", 1)[0]
                break
        except ImportError:
            continue
    if factory is None:
        return {
            "ok": False,
            "error": "playwright not installed (install with: pip install playwright && playwright install chromium)",
        }
    try:
        sync_mod = __import__(f"{pkg}.sync_api", fromlist=["sync_playwright"])
        sync_playwright = sync_mod.sync_playwright

        with sync_playwright() as pw:
            exe = Path(pw.chromium.executable_path)
            if exe.is_file():
                return {"ok": True, "package": pkg, "executable": str(exe)}
            return {
                "ok": False,
                "package": pkg,
                "error": f"Chromium executable missing at {exe} (run: playwright install chromium)",
            }
    except Exception:
        # Sync check unavailable inside running loop or headless driver; report package present.
        return {"ok": True, "package": pkg}


class PlaywrightHost:
    """Default local browser host using Playwright/Chromium with a `0700` download dir and CDP host confinement."""

    name = "playwright"

    def __init__(
        self,
        *,
        headless: bool = False,
        channel: str | None = None,
        playwright_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._headless = headless
        self._channel = channel
        self._factory = playwright_factory
        self._pw_cm: Any = None
        self._browser: Any = None
        self._ctx: Any = None
        self._dl_dir: Path | None = None
        self._guard_tasks: set[asyncio.Task[Any]] = set()

    async def __aenter__(self) -> PlaywrightHost:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _resolve_factory(self) -> Callable[[], Any]:
        if self._factory is not None:
            return self._factory
        for mod_name in ("playwright.async_api", "patchright.async_api"):
            try:
                mod = __import__(mod_name, fromlist=["async_playwright"])
                factory = getattr(mod, "async_playwright", None)
                if factory is not None:
                    return factory
            except ImportError:
                continue
        raise RuntimeError(
            "PlaywrightHost requires playwright. "
            "Install with: pip install playwright && playwright install chromium"
        )

    async def open(self, url: str, *, allowed_hosts: tuple[str, ...]) -> Page:
        if self._browser is not None or self._ctx is not None or self._pw_cm is not None:
            raise RuntimeError("PlaywrightHost is already open; call close() before reopening.")
        factory = self._resolve_factory()
        self._dl_dir = Path(tempfile.mkdtemp(prefix="sf-pw-dl-"))
        os.chmod(self._dl_dir, 0o700)
        try:
            self._pw_cm = factory()
            pw = await self._pw_cm.__aenter__()
            launch_kwargs: dict[str, Any] = {"headless": self._headless}
            if self._channel:
                launch_kwargs["channel"] = self._channel
            self._browser = await pw.chromium.launch(**launch_kwargs)
            self._ctx = await self._browser.new_context(accept_downloads=True)
            page = await self._ctx.new_page()
            await _install_host_guard(self._ctx, page, allowed_hosts, tasks=self._guard_tasks)
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            return NativePage(page, self._dl_dir, allowed_hosts=allowed_hosts)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        pending = list(self._guard_tasks)
        self._guard_tasks.clear()
        for task in pending:
            if not task.done():
                task.cancel()
        try:
            if pending:
                with contextlib.suppress(Exception):
                    await asyncio.gather(*pending, return_exceptions=True)
            if self._ctx is not None:
                ctx, self._ctx = self._ctx, None
                with contextlib.suppress(Exception):
                    await ctx.close()
            if self._browser is not None:
                browser, self._browser = self._browser, None
                with contextlib.suppress(Exception):
                    await browser.close()
            if self._pw_cm is not None:
                pw_cm, self._pw_cm = self._pw_cm, None
                with contextlib.suppress(Exception):
                    await pw_cm.__aexit__(None, None, None)
        finally:
            self._ctx = None
            self._browser = None
            self._pw_cm = None
            if self._dl_dir is not None:
                dl_dir, self._dl_dir = self._dl_dir, None
                shutil.rmtree(dl_dir, ignore_errors=True)
