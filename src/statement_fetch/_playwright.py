"""Local Playwright/Chromium host (`PlaywrightHost`), `NativePage`, and CDP `Fetch` host confinement."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from ._contracts import (
    Click,
    ConfirmationInputBlockedError,
    DownloadMismatchError,
    DownloadTimeoutError,
    DownloadTrigger,
    Evaluate,
    FrameLocator,
    HostBusyError,
    Keyboard,
    Locator,
    Page,
    WebTarget,
    WindowClosedError,
)
from ._diagnostics import DiagnosticRecorder, redact_text, redact_url_host_path
from ._runner import allowed_document, fetch_same_origin_bytes
from ._staging import sanitize_filename

log = logging.getLogger("statement-fetch.playwright")


class _NativeLocator:
    def __init__(
        self,
        loc: Any,
        check_state: Callable[[], None] | None = None,
        *,
        selector: str = "",
        get_diagnostics: Callable[[], DiagnosticRecorder | None] | None = None,
        check_input: Callable[[str], None] | None = None,
    ) -> None:
        self._loc = loc
        self._check_state = check_state
        self._selector = selector
        self._get_diagnostics = get_diagnostics
        self._check_input = check_input

    def _check(self) -> None:
        if self._check_state is not None:
            self._check_state()

    def _guard_input(self, action: str) -> None:
        if self._check_input is not None:
            self._check_input(action)

    def first(self) -> _NativeLocator:
        return _NativeLocator(
            self._loc.first,
            self._check_state,
            selector=self._selector,
            get_diagnostics=self._get_diagnostics,
            check_input=self._check_input,
        )

    def nth(self, index: int) -> _NativeLocator:
        return _NativeLocator(
            self._loc.nth(int(index)),
            self._check_state,
            selector=self._selector,
            get_diagnostics=self._get_diagnostics,
            check_input=self._check_input,
        )

    async def count(self) -> int:
        self._check()
        return int(await self._loc.count())

    async def click(self, *, timeout_ms: int = 10_000, force: bool = False) -> None:
        self._check()
        self._guard_input("locator.click")
        kwargs: dict[str, Any] = {"timeout": timeout_ms}
        if force:
            kwargs["force"] = True
        rec = self._get_diagnostics() if self._get_diagnostics is not None else None
        t0 = time.monotonic()
        try:
            await self._loc.click(**kwargs)
        except Exception as exc:
            if rec is not None:
                rec.record(
                    "click",
                    detail=f"{self._selector} ({exc.__class__.__name__}: {redact_text(str(exc), max_len=80)})",
                    ok=False,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                )
            raise
        if rec is not None:
            rec.record("click", detail=self._selector, duration_ms=round((time.monotonic() - t0) * 1000))

    async def fill(self, value: str, *, timeout_ms: int = 10_000) -> None:
        self._check()
        self._guard_input("locator.fill")
        await self._loc.fill(value, timeout=timeout_ms)

    async def select_option(self, value: str, *, timeout_ms: int = 10_000) -> None:
        self._check()
        self._guard_input("locator.select_option")
        await self._loc.select_option(value, timeout=timeout_ms)

    async def press(self, key: str, *, timeout_ms: int = 5_000) -> None:
        self._check()
        self._guard_input("locator.press")
        await self._loc.press(key, timeout=timeout_ms)

    async def inner_text(self, *, timeout_ms: int = 5_000) -> str:
        self._check()
        return str(await self._loc.inner_text(timeout=timeout_ms) or "")

    async def get_attribute(self, name: str, *, timeout_ms: int = 5_000) -> str | None:
        self._check()
        val = await self._loc.get_attribute(name, timeout=timeout_ms)
        return None if val is None else str(val)


class _NativeFrameLocator:
    def __init__(
        self,
        fl: Any,
        check_state: Callable[[], None] | None = None,
        *,
        get_diagnostics: Callable[[], DiagnosticRecorder | None] | None = None,
        check_input: Callable[[str], None] | None = None,
    ) -> None:
        self._fl = fl
        self._check_state = check_state
        self._get_diagnostics = get_diagnostics
        self._check_input = check_input

    def locator(self, selector: str) -> _NativeLocator:
        return _NativeLocator(
            self._fl.locator(selector),
            self._check_state,
            selector=selector,
            get_diagnostics=self._get_diagnostics,
            check_input=self._check_input,
        )

    def frame_locator(self, selector: str) -> _NativeFrameLocator:
        return _NativeFrameLocator(
            self._fl.frame_locator(selector),
            self._check_state,
            get_diagnostics=self._get_diagnostics,
            check_input=self._check_input,
        )


class _NativeKeyboard:
    def __init__(self, kb: Any, *, check_input: Callable[[str], None] | None = None) -> None:
        self._kb = kb
        self._check_input = check_input

    async def press(self, key: str) -> None:
        if self._check_input is not None:
            self._check_input("keyboard.press")
        await self._kb.press(key)

    async def type(self, text: str) -> None:
        if self._check_input is not None:
            self._check_input("keyboard.type")
        await self._kb.type(text)


def _supports_isolated_context(page: Any) -> bool:
    eval_fn = getattr(page, "evaluate", None)
    if eval_fn is None:
        return False
    try:
        return "isolated_context" in inspect.signature(eval_fn).parameters
    except (TypeError, ValueError):
        return False


_DOWNLOAD_CT_TOKENS = ("pdf", "csv", "excel", "spreadsheet", "zip", "octet-stream")
_CD_FILENAME_RE = re.compile(
    r"""filename\*\s*=\s*(?:[^'\s;]*'[^'\s;]*')?([^\s;]+)|filename\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s;]+))""",
    re.IGNORECASE,
)
_SAFE_EXT_RE = re.compile(r"^\.[a-z][a-z0-9]{0,9}$")


def _header_value(headers: Any, key: str) -> str:
    if not isinstance(headers, Mapping):
        return ""
    direct = headers.get(key)
    if direct is not None:
        return str(direct)
    low = key.lower()
    for k, v in headers.items():
        if str(k).lower() == low:
            return str(v or "")
    return ""


def _extract_disposition_ext(raw_cd: str) -> str:
    if not raw_cd:
        return ""
    m = _CD_FILENAME_RE.search(raw_cd)
    if not m:
        return ""
    raw_name = next((g for g in m.groups() if g), "").strip().strip('"').strip("'")
    if not raw_name:
        return ""
    ext = Path(raw_name).suffix.lower()
    return ext if _SAFE_EXT_RE.fullmatch(ext) else ""


class NativePage:
    """Async `Page` directly wrapping a Playwright or Patchright async Page."""

    def __init__(
        self,
        page: Any,
        download_dir: Path,
        *,
        allowed_hosts: tuple[str, ...] = (),
        auto_focus: bool = False,
        shared_context: bool = False,
        download_scope: Callable[[], Any] | None = None,
        diagnostics: DiagnosticRecorder | None = None,
    ) -> None:
        self._page = page
        self._download_dir = Path(download_dir)
        self._download_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._allowed_hosts = tuple(allowed_hosts)
        self._has_isolated_ctx = _supports_isolated_context(page)
        self._dl_seq = 0
        self.auto_focus = bool(auto_focus)
        self._shared_context = bool(shared_context)
        self._download_scope = download_scope
        self._diagnostics: DiagnosticRecorder | None = diagnostics
        self._flight_t0 = time.monotonic()
        self._flight_events: deque[dict[str, Any]] = deque(maxlen=50)
        self._flight_listeners: list[tuple[str, Any]] = []
        self._attach_flight_listeners(page)
        self._handback_active: bool = False
        self._sync_url()

    def _attach_flight_listeners(self, page: Any) -> None:
        if page is None or not callable(getattr(page, "on", None)):
            return

        def _on_response(resp: Any) -> None:
            try:
                status = int(getattr(resp, "status", 0) or 0)
                headers = getattr(resp, "headers", None)
                raw_ct = _header_value(headers, "content-type")
                content_type = raw_ct.split(";", 1)[0].strip().lower()[:80]
                raw_cd = _header_value(headers, "content-disposition")
                is_download = any(tok in content_type for tok in _DOWNLOAD_CT_TOKENS) or ("attachment" in raw_cd.lower())
                if status < 400 and not is_download:
                    return
                req = getattr(resp, "request", None)
                method = str(getattr(req, "method", "") or "").upper()[:16]
                url = redact_url_host_path(str(getattr(resp, "url", "") or ""))
                t_ms = max(0, round((time.monotonic() - self._flight_t0) * 1000))
                self._flight_events.append({
                    "t_ms": t_ms,
                    "kind": "response",
                    "method": method,
                    "url": url,
                    "status": status,
                    "content_type": content_type,
                    "disposition_ext": _extract_disposition_ext(raw_cd),
                })
            except Exception:
                pass

        def _on_console(msg: Any) -> None:
            try:
                raw_type = getattr(msg, "type", "")
                msg_type = raw_type() if callable(raw_type) else raw_type
                if str(msg_type or "").lower() != "error":
                    return
                raw_text = getattr(msg, "text", "")
                text = raw_text() if callable(raw_text) else raw_text
                t_ms = max(0, round((time.monotonic() - self._flight_t0) * 1000))
                self._flight_events.append({
                    "t_ms": t_ms,
                    "kind": "console_error",
                    "text": redact_text(str(text or ""), max_len=160),
                })
            except Exception:
                pass

        def _on_pageerror(exc: Any) -> None:
            try:
                t_ms = max(0, round((time.monotonic() - self._flight_t0) * 1000))
                self._flight_events.append({
                    "t_ms": t_ms,
                    "kind": "pageerror",
                    "text": redact_text(str(exc), max_len=160),
                })
            except Exception:
                pass

        for ev_name, cb in (("response", _on_response), ("console", _on_console), ("pageerror", _on_pageerror)):
            with contextlib.suppress(Exception):
                page.on(ev_name, cb)
                self._flight_listeners.append((ev_name, cb))

    def _detach_flight_listeners(self, page: Any) -> None:
        listeners, self._flight_listeners = list(self._flight_listeners), []
        if page is None or not callable(getattr(page, "remove_listener", None)):
            return
        for ev_name, cb in listeners:
            with contextlib.suppress(Exception):
                page.remove_listener(ev_name, cb)

    def debug_artifacts(self) -> dict[str, str]:
        if not self._flight_events:
            return {}
        return {
            "network-errors.json": json.dumps({"events": list(self._flight_events)}, indent=2) + "\n",
        }

    def attach_diagnostics(self, recorder: DiagnosticRecorder | None) -> None:
        self._diagnostics = recorder
        self._sync_url()

    def _get_diagnostics(self) -> DiagnosticRecorder | None:
        return self._diagnostics

    def note_step(self, action: str, detail: str = "") -> None:
        """Keep a redacted milestone in the run's diagnostics."""
        if self._diagnostics is not None:
            self._diagnostics.record_milestone(action, detail=detail)

    def _sync_url(self) -> None:
        if self._diagnostics is not None:
            raw_url = str(getattr(self._page, "url", "") or "")
            if raw_url:
                self._diagnostics.set_url(raw_url)

    def bind_page(self, page: Any) -> None:
        if page is not self._page:
            self._detach_flight_listeners(self._page)
            self._page = page
            self._attach_flight_listeners(page)
        self._has_isolated_ctx = _supports_isolated_context(page)
        self._sync_url()

    async def show_tab(self) -> None:
        self._check_state()
        bring = getattr(self._page, "bring_to_front", None)
        if callable(bring):
            await bring()

    def _check_state(self) -> None:
        if self._page.is_closed():
            raise WindowClosedError("Browser window was closed")

    def _check_input_allowed(self, action: str = "input") -> None:
        if self._handback_active:
            raise ConfirmationInputBlockedError(f"Refused {action} while confirmation hand-back is active.")

    @property
    def keyboard(self) -> Keyboard:
        self._check_state()
        return _NativeKeyboard(self._page.keyboard, check_input=self._check_input_allowed)

    async def url(self) -> str:
        self._check_state()
        cur = str(self._page.url or "")
        if self._diagnostics is not None and cur:
            self._diagnostics.set_url(cur)
        return cur

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> None:
        self._check_state()
        self._check_input_allowed("goto")
        t0 = time.monotonic()
        target_redacted = redact_url_host_path(url)
        try:
            await self._page.goto(url, wait_until=wait_until, timeout=timeout_ms)
        except Exception as exc:
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "goto",
                    detail=f"{target_redacted} ({exc.__class__.__name__}: {redact_text(str(exc), max_len=80)})",
                    ok=False,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                    url=str(getattr(self._page, "url", "") or url),
                )
            raise
        if self._diagnostics is not None:
            self._diagnostics.record(
                "goto",
                detail=target_redacted,
                duration_ms=round((time.monotonic() - t0) * 1000),
                url=str(getattr(self._page, "url", "") or url),
            )

    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any:
        self._check_state()
        kwargs: dict[str, Any] = {"isolated_context": False} if self._has_isolated_ctx else {}
        coro = (
            self._page.evaluate(expression, **kwargs)
            if arg is None
            else self._page.evaluate(expression, arg, **kwargs)
        )
        t0 = time.monotonic()
        try:
            return await asyncio.wait_for(coro, timeout=timeout_s)
        except Exception as exc:
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "evaluate",
                    detail=f"{exc.__class__.__name__}: {redact_text(str(exc), max_len=100)}",
                    ok=False,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                    url=str(getattr(self._page, "url", "") or ""),
                )
            raise

    def locator(self, selector: str) -> Locator:
        return _NativeLocator(
            self._page.locator(selector),
            self._check_state,
            selector=selector,
            get_diagnostics=self._get_diagnostics,
            check_input=self._check_input_allowed,
        )

    def frame_locator(self, selector: str) -> FrameLocator:
        return _NativeFrameLocator(
            self._page.frame_locator(selector),
            self._check_state,
            get_diagnostics=self._get_diagnostics,
            check_input=self._check_input_allowed,
        )

    async def wait_for_selector(self, selector: str, *, timeout_ms: int = 15_000) -> None:
        self._check_state()
        t0 = time.monotonic()
        try:
            await self._page.wait_for_selector(selector, timeout=timeout_ms)
        except Exception as exc:
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "wait_for_selector",
                    detail=f"{selector} ({exc.__class__.__name__}: {redact_text(str(exc), max_len=80)})",
                    ok=False,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                    url=str(getattr(self._page, "url", "") or ""),
                )
            raise
        if self._diagnostics is not None:
            self._diagnostics.record(
                "wait_for_selector",
                detail=selector,
                duration_ms=round((time.monotonic() - t0) * 1000),
                url=str(getattr(self._page, "url", "") or ""),
            )

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, float(seconds)))

    async def _run_download_trigger(self, trigger: DownloadTrigger, *, timeout_s: float) -> None:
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

    async def download(
        self,
        trigger: DownloadTrigger,
        *,
        suffixes: tuple[str, ...] = (),
        timeout_s: float = 30.0,
    ) -> Path:
        self._check_state()
        self._check_input_allowed("download")
        self._dl_seq += 1
        seq = self._dl_seq
        t0 = time.monotonic()
        trig_label = f"click:{trigger.selector}" if isinstance(trigger, Click) else "evaluate"
        scope_cm = self._download_scope() if self._download_scope is not None else contextlib.nullcontext()
        try:
            async with scope_cm:
                trigger_done = False
                dl_popups: list[Any] = []
                dl_source_popups: list[Any] = []
                popup_dl_listeners: list[tuple[Any, Any]] = []
                can_listen_events = hasattr(self._page, "on") and hasattr(self._page, "remove_listener")
                try:
                    try:
                        if can_listen_events:
                            loop = asyncio.get_running_loop()
                            dl_future: asyncio.Future[Any] = loop.create_future()
                            seen_popups: set[int] = set()

                            def _on_download(dl_obj: Any, source_popup: Any = None) -> None:
                                if not dl_future.done():
                                    if source_popup is not None:
                                        dl_source_popups.append(source_popup)
                                    dl_future.set_result(dl_obj)

                            def _on_main_dl(dl_obj: Any) -> None:
                                _on_download(dl_obj, None)

                            def _on_main_close(*_args: Any) -> None:
                                if not dl_future.done():
                                    dl_future.set_exception(WindowClosedError("Browser window was closed"))

                            def _on_popup(pop_page: Any) -> None:
                                if id(pop_page) in seen_popups or pop_page is self._page:
                                    return
                                seen_popups.add(id(pop_page))
                                dl_popups.append(pop_page)
                                if hasattr(pop_page, "on"):
                                    def _on_pop_dl(d: Any, _p: Any = pop_page) -> None:
                                        _on_download(d, _p)

                                    pop_page.on("download", _on_pop_dl)
                                    popup_dl_listeners.append((pop_page, _on_pop_dl))

                            ctx_obj = None if self._shared_context else getattr(self._page, "context", None)
                            listen_ctx = (
                                ctx_obj is not None
                                and hasattr(ctx_obj, "on")
                                and hasattr(ctx_obj, "remove_listener")
                            )
                            self._page.on("download", _on_main_dl)
                            self._page.on("popup", _on_popup)
                            self._page.on("close", _on_main_close)
                            if listen_ctx and ctx_obj is not None:
                                ctx_obj.on("page", _on_popup)
                            try:
                                await self._run_download_trigger(trigger, timeout_s=timeout_s)
                                trigger_done = True
                                dl = await asyncio.wait_for(dl_future, timeout=max(1.0, float(timeout_s)))
                            finally:
                                with contextlib.suppress(Exception):
                                    self._page.remove_listener("download", _on_main_dl)
                                with contextlib.suppress(Exception):
                                    self._page.remove_listener("popup", _on_popup)
                                with contextlib.suppress(Exception):
                                    self._page.remove_listener("close", _on_main_close)
                                if listen_ctx and ctx_obj is not None:
                                    with contextlib.suppress(Exception):
                                        ctx_obj.remove_listener("page", _on_popup)
                                for pop_pg, pop_cb in popup_dl_listeners:
                                    if hasattr(pop_pg, "remove_listener"):
                                        with contextlib.suppress(Exception):
                                            pop_pg.remove_listener("download", pop_cb)
                                if dl_future.done() and not dl_future.cancelled():
                                    dl_future.exception()
                        else:
                            async with self._page.expect_download(timeout=int(max(1.0, timeout_s) * 1000)) as dl_info:
                                await self._run_download_trigger(trigger, timeout_s=timeout_s)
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
                finally:
                    popups_to_close = dl_source_popups if (can_listen_events and dl_source_popups) else dl_popups
                    for pop in popups_to_close:
                        with contextlib.suppress(Exception):
                            if not pop.is_closed():
                                await pop.close()
                if self._diagnostics is not None:
                    self._diagnostics.record(
                        "download",
                        detail=f"{trig_label} -> {Path(suggested).suffix or 'file'}",
                        duration_ms=round((time.monotonic() - t0) * 1000),
                        url=str(getattr(self._page, "url", "") or ""),
                    )
                return dest
        except Exception as exc:
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "download",
                    detail=f"{trig_label} ({exc.__class__.__name__}: {redact_text(str(exc), max_len=80)})",
                    ok=False,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                    url=str(getattr(self._page, "url", "") or ""),
                )
            raise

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


async def _cancel_tasks(tasks: set[asyncio.Task[Any]]) -> None:
    pending = list(tasks)
    tasks.clear()
    for task in pending:
        if not task.done():
            task.cancel()
    if pending:
        with contextlib.suppress(Exception):
            await asyncio.gather(*pending, return_exceptions=True)


async def _run_shielded_cleanup(coro: Any, *, timeout_s: float = 10.0) -> None:
    """Run a best-effort async cleanup step shielded from cancellation up to `timeout_s`."""
    task = asyncio.ensure_future(coro)
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    cancelled = False
    while not task.done():
        rem = deadline - time.monotonic()
        if rem <= 0:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            break
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=rem)
            break
        except asyncio.CancelledError:
            cancelled = True
        except (asyncio.TimeoutError, TimeoutError):
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            break
        except Exception:
            break
    if cancelled:
        raise asyncio.CancelledError()


async def _attach_cdp_host_guard(
    ctx: Any,
    page: Any,
    allowed_hosts: tuple[str, ...],
    *,
    tasks: set[asyncio.Task[Any]] | None = None,
    sessions: list[Any] | None = None,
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

    cdp: Any = None
    try:
        cdp = await ctx.new_cdp_session(page)
        if not hasattr(cdp, "on"):
            if hasattr(cdp, "detach"):
                with contextlib.suppress(Exception):
                    await cdp.detach()
            return False
        main_frame_id = await _cdp_main_frame_id(cdp)
        cdp.on("Fetch.requestPaused", lambda p: _spawn_task(task_bag, _on_paused(p)))
        await cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})
        if sessions is not None:
            sessions.append(cdp)
    except Exception as exc:
        if cdp is not None and hasattr(cdp, "detach"):
            with contextlib.suppress(Exception):
                await cdp.detach()
        log.debug("CDP Fetch guard unavailable, falling back to route guard: %s", exc)
        return False
    return True


async def _cdp_main_frame_id(cdp: Any) -> str:
    """Main frame id of the session's page target, read without waiting on the page.

    A page target's id is its main frame's id. ``Target.getTargetInfo`` answers at once, whereas
    ``Page.getFrameTree`` waits while the page's first navigation is held, which is exactly when
    a popup's guard is attached (the context route holds that navigation until the guard is on).
    """
    with contextlib.suppress(Exception):
        info = await cdp.send("Target.getTargetInfo")
        target = (info or {}).get("targetInfo") or {}
        if target.get("type") == "page" and target.get("targetId"):
            return str(target["targetId"])
    tree = await cdp.send("Page.getFrameTree")
    return str(((tree or {}).get("frameTree") or {}).get("frame", {}).get("id") or "")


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

    async def _ensure_page_cdp(target_page: Any) -> None:
        if not cdp_supported or target_page is None or target_page in guarded_pages:
            return
        lock = page_locks.get(target_page)
        if lock is None:
            lock = asyncio.Lock()
            page_locks[target_page] = lock
        async with lock:
            if target_page not in guarded_pages:
                if await _attach_cdp_host_guard(ctx, target_page, allowed_hosts, tasks=task_bag):
                    guarded_pages.add(target_page)

    if cdp_supported and hasattr(ctx, "on"):
        ctx.on("page", lambda new_pg: _spawn_task(task_bag, _ensure_page_cdp(new_pg)))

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
                await _ensure_page_cdp(req_page)
                if req_page in guarded_pages:
                    await route.continue_()
                    return
            # Non-CDP fallback (or CDP attach failed): resolve any 3xx redirect chain hop-by-hop.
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


def _probe_playwright_module() -> tuple[str, Callable[[], Any]] | None:
    """Return `(package_name, async_playwright)` for the first installed Playwright/Patchright package."""
    for mod_name in ("playwright.async_api", "patchright.async_api"):
        try:
            mod = __import__(mod_name, fromlist=["async_playwright"])
            factory = getattr(mod, "async_playwright", None)
            if factory is not None:
                return mod_name.split(".", 1)[0], factory
        except ImportError:
            continue
    return None


def check_playwright_available() -> dict[str, Any]:
    """Check whether Playwright (or Patchright) and a Chromium executable are available."""
    found = _probe_playwright_module()
    if found is None:
        return {
            "ok": False,
            "error": 'Playwright is missing. Run python -m pip install "statement-fetch[playwright]" and then playwright install chromium.',
        }
    pkg, _factory = found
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
                "error": f"Chromium executable missing at {exe} (run: {pkg} install chromium)",
            }
    except Exception:
        # Sync check unavailable inside running loop or headless driver; report package present.
        return {"ok": True, "package": pkg}


class PlaywrightHost:
    """Default local browser host using Playwright/Chromium with a `0700` download dir and CDP host confinement."""

    name = "playwright"
    target_kind = "web"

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

    async def open(self, target: WebTarget) -> Page:
        if not isinstance(target, WebTarget):
            raise ValueError(f"PlaywrightHost requires WebTarget, got {target!r}")
        if self._browser is not None or self._ctx is not None or self._pw_cm is not None:
            raise RuntimeError("PlaywrightHost is already open; call close() before reopening.")
        url = target.login_url
        allowed_hosts = target.allowed_hosts
        factory = _resolve_playwright_factory(self._factory)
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
        async def _teardown() -> None:
            await _cancel_tasks(self._guard_tasks)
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

        try:
            await _run_shielded_cleanup(_teardown())
        finally:
            self._ctx = None
            self._browser = None
            self._pw_cm = None
            if self._dl_dir is not None:
                dl_dir, self._dl_dir = self._dl_dir, None
                shutil.rmtree(dl_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Native Chrome hosts (dedicated persistent profile & CDP attach) + HostPlugins
# ---------------------------------------------------------------------------

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE = frozenset({"0", "false", "no", "off"})
_CHROME_REMOTE_DEBUG_HINT = (
    "Open chrome://inspect/#remote-debugging in Chrome and enable remote debugging, "
    "or pass --host-opt cdp_url=http://127.0.0.1:9222."
)


def _parse_bool_opt(raw: str, *, key: str) -> bool:
    low = raw.strip().lower()
    if low in _BOOL_TRUE:
        return True
    if low in _BOOL_FALSE:
        return False
    raise ValueError(f"Invalid boolean host option {key}={raw!r}; expected true or false.")


def _resolve_playwright_factory(custom_factory: Callable[[], Any] | None = None) -> Callable[[], Any]:
    if custom_factory is not None:
        return custom_factory
    found = _probe_playwright_module()
    if found is not None:
        return found[1]
    raise RuntimeError(
        "Playwright is required for this host. "
        "Install with: pip install \"statement-fetch[playwright]\""
    )


def _check_playwright_package() -> dict[str, Any]:
    found = _probe_playwright_module()
    if found is not None:
        return {"ok": True, "package": found[0]}
    return {
        "ok": False,
        "error": 'playwright not installed (install with: pip install "statement-fetch[playwright]")',
    }


def default_chrome_profile_dir() -> Path:
    """Return the default per-user dedicated Chrome profile directory for `--host chrome`."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "statement-fetch" / "chrome"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "statement-fetch" / "chrome"
    xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "statement-fetch" / "chrome"


def validate_cdp_url(raw_url: str) -> str:
    """Validate a CDP endpoint URL (loopback `http`/`ws`, or TLS `https`/`wss`; no userinfo)."""
    cleaned = (raw_url or "").strip()
    if not cleaned or any(ord(c) < 32 for c in cleaned) or "\\" in cleaned:
        raise ValueError(f"Invalid CDP URL: {raw_url!r}")
    parts = urlsplit(cleaned)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https", "ws", "wss") or not host:
        raise ValueError(f"Invalid CDP URL {raw_url!r}; expected http(s):// or ws(s):// with a host.")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"Refused userinfo in CDP URL: {raw_url!r}")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in CDP URL: {raw_url!r}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Out-of-range port {port} in CDP URL: {raw_url!r}")
    if scheme in ("http", "ws") and host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Refused non-loopback plaintext CDP URL {raw_url!r}; use loopback (127.0.0.1/localhost) or wss://."
        )
    return cleaned


def parse_devtools_active_port(path: Path) -> str:
    """Parse a Chrome `DevToolsActivePort` file into a `ws://127.0.0.1:<port><ws_path>` URL."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError(f"Malformed DevToolsActivePort file at {path}: expected 2 lines.")
    try:
        port = int(lines[0])
    except ValueError as exc:
        raise ValueError(f"Malformed port in DevToolsActivePort file at {path}: {lines[0]!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"Out-of-range port {port} in DevToolsActivePort file at {path}")
    ws_path = lines[1]
    if not ws_path.startswith("/"):
        raise ValueError(f"Malformed WebSocket path in DevToolsActivePort file at {path}: {ws_path!r}")
    return f"ws://127.0.0.1:{port}{ws_path}"


def _is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _candidate_devtools_active_port_paths(*, include_wsl_windows: bool = True) -> list[Path]:
    paths: list[Path] = []
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        paths.extend([
            local_app / "Google" / "Chrome" / "User Data" / "DevToolsActivePort",
            local_app / "Google" / "Chrome Beta" / "User Data" / "DevToolsActivePort",
            local_app / "Chromium" / "User Data" / "DevToolsActivePort",
            local_app / "Microsoft" / "Edge" / "User Data" / "DevToolsActivePort",
        ])
    elif sys.platform == "darwin":
        app_sup = Path.home() / "Library" / "Application Support"
        paths.extend([
            app_sup / "Google" / "Chrome" / "DevToolsActivePort",
            app_sup / "Google" / "Chrome Beta" / "DevToolsActivePort",
            app_sup / "Chromium" / "DevToolsActivePort",
            app_sup / "Microsoft Edge" / "DevToolsActivePort",
        ])
    else:
        xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
        cfg = Path(xdg) if xdg else (Path.home() / ".config")
        paths.extend([
            cfg / "google-chrome" / "DevToolsActivePort",
            cfg / "google-chrome-beta" / "DevToolsActivePort",
            cfg / "chromium" / "DevToolsActivePort",
            cfg / "microsoft-edge" / "DevToolsActivePort",
        ])
        if include_wsl_windows and _is_wsl():
            users_root = Path("/mnt/c/Users")
            if users_root.is_dir():
                wsl_candidates: list[Path] = []
                for rel in (
                    "AppData/Local/Google/Chrome/User Data/DevToolsActivePort",
                    "AppData/Local/Chromium/User Data/DevToolsActivePort",
                    "AppData/Local/Microsoft/Edge/User Data/DevToolsActivePort",
                ):
                    with contextlib.suppress(OSError):
                        for user_dir in users_root.iterdir():
                            cand = user_dir / rel
                            if cand.is_file():
                                wsl_candidates.append(cand)
                wsl_candidates.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
                paths.extend(wsl_candidates)
    return paths


def discover_chrome_cdp_url(
    *,
    search_paths: list[Path] | None = None,
    include_wsl_windows: bool = True,
    probe_reachable: bool = True,
) -> tuple[str, Path] | None:
    """Auto-discover a running Chrome's CDP WebSocket URL from `DevToolsActivePort`.

    When multiple `DevToolsActivePort` files exist (e.g. a stale crashed profile alongside a live browser),
    prefers the first TCP-reachable endpoint and falls back to the first parseable file only if none answer.
    """
    candidates = (
        list(search_paths)
        if search_paths is not None
        else _candidate_devtools_active_port_paths(include_wsl_windows=include_wsl_windows)
    )
    first_parsed: tuple[str, Path] | None = None
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            ws_url = parse_devtools_active_port(cand)
        except (OSError, ValueError):
            continue
        if not probe_reachable or _check_cdp_tcp_reachable(ws_url, timeout_s=0.4):
            return ws_url, cand
        if first_parsed is None:
            first_parsed = (ws_url, cand)
    return first_parsed


def _check_cdp_tcp_reachable(cdp_url: str, *, timeout_s: float = 1.5) -> bool:
    parts = urlsplit(cdp_url)
    host = parts.hostname or ""
    if not host:
        return False
    default_port = 443 if parts.scheme.lower() in ("https", "wss") else 80
    port = parts.port or default_port
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _detect_system_chrome_channel(channel: str) -> str | None:
    """Best-effort check for an installed Chrome/Edge browser matching Playwright's `channel` lookup."""
    ch = (channel or "chrome").strip().lower()
    if ch == "chromium":
        pw_info = check_playwright_available()
        exe = pw_info.get("executable")
        return str(exe) if pw_info.get("ok") and exe else None
    if os.name == "nt":
        roots = [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")),
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")),
            Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")),
        ]
        rel_map: dict[str, tuple[str, ...]] = {
            "chrome": (r"Google\Chrome\Application\chrome.exe",),
            "chrome-beta": (r"Google\Chrome Beta\Application\chrome.exe",),
            "msedge": (r"Microsoft\Edge\Application\msedge.exe",),
        }
        for root in roots:
            for rel in rel_map.get(ch, ()):
                cand = root / rel
                if cand.is_file():
                    return str(cand)
        return None
    if sys.platform == "darwin":
        mac_map: dict[str, str] = {
            "chrome": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "chrome-beta": "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
            "msedge": "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        }
        cand_str = mac_map.get(ch)
        return cand_str if cand_str and Path(cand_str).is_file() else None
    linux_map: dict[str, tuple[str, ...]] = {
        "chrome": ("/opt/google/chrome/chrome",),
        "chrome-beta": ("/opt/google/chrome-beta/chrome",),
        "msedge": ("/opt/microsoft/msedge/msedge",),
    }
    for path_str in linux_map.get(ch, ()):
        if Path(path_str).is_file():
            return path_str
    return None


class ChromeProfileHost:
    """System Chrome host with a dedicated `0o700` persistent (or ephemeral) profile and full context confinement."""

    name = "chrome"
    target_kind = "web"

    def __init__(
        self,
        *,
        channel: str | None = "chrome",
        profile_dir: Path | None = None,
        ephemeral: bool = False,
        headless: bool = False,
        executable_path: str | None = None,
        playwright_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._channel = channel
        self._profile_dir = Path(profile_dir).expanduser() if profile_dir is not None else None
        self._ephemeral = bool(ephemeral)
        self._headless = bool(headless)
        self._executable_path = executable_path
        self._factory = playwright_factory
        self._pw_cm: Any = None
        self._ctx: Any = None
        self._dl_dir: Path | None = None
        self._temp_profile_dir: Path | None = None
        self._guard_tasks: set[asyncio.Task[Any]] = set()

    async def __aenter__(self) -> ChromeProfileHost:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _prepare_profile_dir(self) -> Path:
        active_profile = self._profile_dir or default_chrome_profile_dir()
        if active_profile.is_symlink():
            raise ValueError(f"Refused symlink Chrome profile directory: {active_profile}")
        if active_profile.exists() and not active_profile.is_dir():
            raise ValueError(f"Chrome profile path exists and is not a directory: {active_profile}")
        active_profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(active_profile, 0o700)
        return active_profile

    async def _launch_persistent(self, active_profile: Path, *, busy_hint: str) -> Any:
        factory = _resolve_playwright_factory(self._factory)
        self._pw_cm = factory()
        pw = await self._pw_cm.__aenter__()
        launch_kwargs: dict[str, Any] = {
            "headless": self._headless,
            "accept_downloads": True,
            "no_viewport": True,
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            "ignore_default_args": ["--disable-extensions", "--enable-automation"],
        }
        if self._executable_path:
            launch_kwargs["executable_path"] = self._executable_path
        elif self._channel:
            launch_kwargs["channel"] = self._channel
        try:
            self._ctx = await pw.chromium.launch_persistent_context(str(active_profile), **launch_kwargs)
        except Exception as exc:
            msg = str(exc)
            if any(tok in msg for tok in ("ProcessSingleton", "SingletonLock", "profile directory is already in use")):
                raise HostBusyError(
                    f"Chrome profile {active_profile} is already open in another browser window. {busy_hint}"
                ) from exc
            raise
        return self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()

    async def open(self, target: WebTarget) -> Page:
        if not isinstance(target, WebTarget):
            raise ValueError(f"ChromeProfileHost requires WebTarget, got {target!r}")
        if self._ctx is not None or self._pw_cm is not None:
            raise RuntimeError("ChromeProfileHost is already open; call close() before reopening.")
        url = target.login_url
        allowed_hosts = target.allowed_hosts
        self._dl_dir = Path(tempfile.mkdtemp(prefix="sf-pw-dl-"))
        os.chmod(self._dl_dir, 0o700)
        if self._ephemeral:
            self._temp_profile_dir = Path(tempfile.mkdtemp(prefix="sf-chrome-prof-"))
            os.chmod(self._temp_profile_dir, 0o700)
            active_profile = self._temp_profile_dir
        else:
            active_profile = self._prepare_profile_dir()
        try:
            page = await self._launch_persistent(
                active_profile,
                busy_hint="Close that window or pass --host-opt ephemeral=true.",
            )
            await _install_host_guard(self._ctx, page, allowed_hosts, tasks=self._guard_tasks)
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            return NativePage(page, self._dl_dir, allowed_hosts=allowed_hosts)
        except BaseException:
            await self.close()
            raise

    async def launch_setup(self, url: str = "chrome://extensions/") -> Path:
        """Open the dedicated Chrome profile unconfined so the user can install extensions, then wait for close."""
        if self._ephemeral:
            raise ValueError("Cannot run profile setup with ephemeral=true.")
        if self._ctx is not None or self._pw_cm is not None:
            raise RuntimeError("ChromeProfileHost is already open; call close() before reopening.")
        active_profile = self._prepare_profile_dir()
        try:
            page = await self._launch_persistent(active_profile, busy_hint="Close it first.")
            assert self._ctx is not None
            closed = asyncio.Event()
            self._ctx.on("close", lambda *_a: closed.set())
            if url:
                with contextlib.suppress(Exception):
                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            await closed.wait()
            return active_profile
        finally:
            await self.close()

    async def close(self) -> None:
        async def _teardown() -> None:
            await _cancel_tasks(self._guard_tasks)
            if self._ctx is not None:
                ctx, self._ctx = self._ctx, None
                with contextlib.suppress(Exception):
                    await ctx.close()
            if self._pw_cm is not None:
                pw_cm, self._pw_cm = self._pw_cm, None
                with contextlib.suppress(Exception):
                    await pw_cm.__aexit__(None, None, None)

        try:
            await _run_shielded_cleanup(_teardown())
        finally:
            self._ctx = None
            self._pw_cm = None
            if self._dl_dir is not None:
                dl_dir, self._dl_dir = self._dl_dir, None
                shutil.rmtree(dl_dir, ignore_errors=True)
            if self._temp_profile_dir is not None:
                prof_dir, self._temp_profile_dir = self._temp_profile_dir, None
                shutil.rmtree(prof_dir, ignore_errors=True)


class CdpChromeHost:
    """Attach to an already-running Chrome via native CDP (`DevToolsActivePort` or explicit `cdp_url`).

    Uses per-tab CDP `Fetch.enable` confinement only (never installs `ctx.route` on the user's shared
    browser context) and closes only the tab(s) it opened on teardown without terminating Chrome.
    """

    name = "chrome-attach"
    target_kind = "web"

    def __init__(
        self,
        *,
        cdp_url: str = "",
        reuse_tab: bool = False,
        playwright_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._cdp_url = validate_cdp_url(cdp_url) if (cdp_url or "").strip() else ""
        self._reuse_tab = bool(reuse_tab)
        self._factory = playwright_factory
        self._pw_cm: Any = None
        self._browser: Any = None
        self._browser_cdp: Any = None
        self._owned_pages: list[Any] = []
        self._page_cdp_sessions: list[Any] = []
        self._attached_page_listeners: list[tuple[Any, str, Any]] = []
        self._native_page_ref: weakref.ref[NativePage] | None = None
        self._dl_dir: Path | None = None
        self._cdp_artifacts_dir: Path | None = None
        self._guard_tasks: set[asyncio.Task[Any]] = set()

    async def __aenter__(self) -> CdpChromeHost:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _resolve_endpoint(self) -> str:
        if self._cdp_url:
            return self._cdp_url
        found = discover_chrome_cdp_url()
        if found is None:
            raise RuntimeError(
                f"Could not find a running Chrome with remote debugging enabled. {_CHROME_REMOTE_DEBUG_HINT}"
            )
        ws_url, port_file = found
        if _is_wsl() and str(port_file).startswith("/mnt/c/") and not _check_cdp_tcp_reachable(ws_url, timeout_s=0.4):
            raise RuntimeError(
                f"Found Windows Chrome DevToolsActivePort at {port_file}, but {ws_url} is unreachable from WSL2. "
                "Enable WSL mirrored networking, run statement-fetch from Windows, or pass --host-opt cdp_url=..."
            )
        return ws_url

    async def _set_download_behavior(self, behavior: str, *, download_path: str | None = None) -> None:
        if self._browser_cdp is None:
            return
        params: dict[str, Any] = {"behavior": behavior}
        if download_path is not None:
            params["downloadPath"] = download_path
            params["eventsEnabled"] = True
        with contextlib.suppress(Exception):
            await self._browser_cdp.send("Browser.setDownloadBehavior", params)

    @contextlib.asynccontextmanager
    async def _scoped_download_behavior(self) -> Any:
        if self._cdp_artifacts_dir is not None:
            await self._set_download_behavior("allowAndName", download_path=str(self._cdp_artifacts_dir))
        try:
            yield
        finally:
            await _run_shielded_cleanup(self._set_download_behavior("default"))

    async def open(self, target: WebTarget) -> Page:
        if not isinstance(target, WebTarget):
            raise ValueError(f"CdpChromeHost requires WebTarget, got {target!r}")
        if self._browser is not None or self._pw_cm is not None:
            raise RuntimeError("CdpChromeHost is already open; call close() before reopening.")
        url = target.login_url
        allowed_hosts = target.allowed_hosts
        endpoint = self._resolve_endpoint()
        factory = _resolve_playwright_factory(self._factory)
        self._dl_dir = Path(tempfile.mkdtemp(prefix="sf-pw-dl-"))
        os.chmod(self._dl_dir, 0o700)
        self._cdp_artifacts_dir = Path(tempfile.mkdtemp(prefix="sf-cdp-art-"))
        os.chmod(self._cdp_artifacts_dir, 0o700)
        try:
            self._pw_cm = factory()
            pw = await self._pw_cm.__aenter__()
            print(
                "[chrome-attach] Connecting to Chrome via CDP (approve the remote debugging prompt in Chrome if shown)...",
                file=sys.stderr,
                flush=True,
            )
            cdp_kwargs: dict[str, Any] = {"timeout": 60_000}
            try:
                if "artifacts_dir" in inspect.signature(pw.chromium.connect_over_cdp).parameters:
                    cdp_kwargs["artifacts_dir"] = str(self._cdp_artifacts_dir)
            except (TypeError, ValueError):
                pass
            self._browser = await pw.chromium.connect_over_cdp(endpoint, **cdp_kwargs)
            if hasattr(self._browser, "new_browser_cdp_session"):
                with contextlib.suppress(Exception):
                    self._browser_cdp = await self._browser.new_browser_cdp_session()
                    # Immediately restore default download behavior so user downloads in unrelated tabs
                    # are never redirected to Playwright's temporary artifacts directory and deleted on close.
                    await self._set_download_behavior("default")
            if self._reuse_tab:
                if not self._browser.contexts:
                    raise RuntimeError(
                        f"reuse_tab=true found no open tab matching allowed_hosts={allowed_hosts!r}."
                    )
                matches: list[tuple[Any, Any]] = []
                for cand_ctx in list(self._browser.contexts):
                    for candidate in list(getattr(cand_ctx, "pages", ()) or ()):
                        is_closed_fn = getattr(candidate, "is_closed", None)
                        if callable(is_closed_fn) and is_closed_fn():
                            continue
                        cand_url = str(getattr(candidate, "url", "") or "").strip()
                        if not cand_url or cand_url.lower().startswith(("about:", "data:", "blob:")):
                            continue
                        if allowed_document(cand_url, hosts=allowed_hosts):
                            matches.append((cand_ctx, candidate))
                if len(matches) == 0:
                    raise RuntimeError(
                        f"reuse_tab=true found no open tab matching allowed_hosts={allowed_hosts!r}."
                    )
                if len(matches) > 1:
                    raise RuntimeError(
                        f"reuse_tab=true found {len(matches)} open tabs matching allowed_hosts={allowed_hosts!r} "
                        "(ambiguous; close extra tabs first)."
                    )
                ctx, page = matches[0]
                self._owned_pages = []
            else:
                ctx = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context(accept_downloads=True)
                page = await ctx.new_page()
                self._owned_pages = [page]
            guarded = await _attach_cdp_host_guard(
                ctx,
                page,
                allowed_hosts,
                tasks=self._guard_tasks,
                sessions=self._page_cdp_sessions,
            )
            if not guarded:
                raise RuntimeError("Failed to attach CDP Fetch host guard to attached Chrome tab.")
            if self._reuse_tab:
                post_url = str(getattr(page, "url", "") or "").strip()
                if (
                    not post_url
                    or post_url.lower().startswith(("about:", "data:", "blob:"))
                    or not allowed_document(post_url, hosts=allowed_hosts)
                ):
                    raise RuntimeError(
                        f"Reused Chrome tab navigated outside allowed_hosts={allowed_hosts!r} during guard attach."
                    )

            seen_popups: set[int] = {id(page)}

            def _on_popup(pop_page: Any) -> None:
                if id(pop_page) in seen_popups:
                    return
                seen_popups.add(id(pop_page))
                self._owned_pages.append(pop_page)

                async def _close_if_disallowed(target_page: Any) -> bool:
                    cur = str(getattr(target_page, "url", "") or "")
                    if cur and not allowed_document(cur, hosts=allowed_hosts):
                        with contextlib.suppress(Exception):
                            if not target_page.is_closed():
                                await target_page.close()
                        return True
                    return False

                async def _guard_popup() -> None:
                    with contextlib.suppress(Exception):
                        if await _close_if_disallowed(pop_page):
                            return
                        pop_guarded = await _attach_cdp_host_guard(ctx, pop_page, allowed_hosts, tasks=self._guard_tasks)
                        if not pop_guarded:
                            if not pop_page.is_closed():
                                await pop_page.close()
                            return
                        await _close_if_disallowed(pop_page)

                if hasattr(pop_page, "on"):
                    def _on_nav(frame: Any) -> None:
                        if getattr(frame, "parent_frame", None) is None:
                            _spawn_task(self._guard_tasks, _close_if_disallowed(pop_page))

                    pop_page.on("framenavigated", _on_nav)
                    pop_page.on("popup", _on_popup)
                _spawn_task(self._guard_tasks, _guard_popup())

            if hasattr(page, "on"):
                page.on("popup", _on_popup)
                self._attached_page_listeners.append((page, "popup", _on_popup))
            if not self._reuse_tab:
                await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            native_page = NativePage(
                page,
                self._dl_dir,
                allowed_hosts=allowed_hosts,
                auto_focus=True,
                shared_context=True,
                download_scope=self._scoped_download_behavior if self._browser_cdp is not None else None,
            )
            self._native_page_ref = weakref.ref(native_page)
            return native_page
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        async def _teardown() -> None:
            npage = self._native_page_ref() if self._native_page_ref is not None else None
            self._native_page_ref = None
            if npage is not None:
                npage._detach_flight_listeners(npage._page)
            listeners, self._attached_page_listeners = list(self._attached_page_listeners), []
            for pg_obj, ev_name, cb in listeners:
                if callable(getattr(pg_obj, "remove_listener", None)):
                    with contextlib.suppress(Exception):
                        pg_obj.remove_listener(ev_name, cb)
            page_cdps, self._page_cdp_sessions = list(self._page_cdp_sessions), []
            for pcdp in reversed(page_cdps):
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(pcdp.send("Fetch.disable"), timeout=2.0)
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(pcdp.detach(), timeout=2.0)
            await _cancel_tasks(self._guard_tasks)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self._set_download_behavior("default"), timeout=2.0)
            if self._browser_cdp is not None:
                bcdp, self._browser_cdp = self._browser_cdp, None
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(bcdp.detach(), timeout=2.0)
            owned, self._owned_pages = list(self._owned_pages), []
            for pg in reversed(owned):
                with contextlib.suppress(Exception):
                    if not pg.is_closed():
                        await pg.close()
            if self._browser is not None:
                browser, self._browser = self._browser, None
                with contextlib.suppress(Exception):
                    await browser.close()
            if self._pw_cm is not None:
                pw_cm, self._pw_cm = self._pw_cm, None
                with contextlib.suppress(Exception):
                    await pw_cm.__aexit__(None, None, None)

        try:
            await _run_shielded_cleanup(_teardown())
        finally:
            self._owned_pages = []
            self._browser_cdp = None
            self._browser = None
            self._pw_cm = None
            if self._dl_dir is not None:
                dl_dir, self._dl_dir = self._dl_dir, None
                shutil.rmtree(dl_dir, ignore_errors=True)
            if self._cdp_artifacts_dir is not None:
                art_dir, self._cdp_artifacts_dir = self._cdp_artifacts_dir, None
                shutil.rmtree(art_dir, ignore_errors=True)


class PlaywrightHostPlugin:
    """Built-in `statement_fetch.hosts` plugin for isolated ephemeral Playwright Chromium."""

    id = "playwright"
    target_kind = "web"
    _ALLOWED_KEYS = frozenset({"headless", "channel"})

    def validate_config(self, config: Mapping[str, str] | None = None) -> None:
        cfg = dict(config or {})
        unknown = sorted(set(cfg) - self._ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"Unknown host option(s) for {self.id!r}: {', '.join(unknown)}")
        if "headless" in cfg:
            _parse_bool_opt(cfg["headless"], key="headless")

    def create(self, config: Mapping[str, str] | None = None) -> PlaywrightHost:
        from . import api as _api

        self.validate_config(config)
        cfg = dict(config or {})
        headless = _parse_bool_opt(cfg["headless"], key="headless") if "headless" in cfg else False
        channel = (cfg.get("channel") or "").strip() or None
        return _api.PlaywrightHost(headless=headless, channel=channel)

    def check_health(self, config: Mapping[str, str] | None = None) -> dict[str, Any]:
        self.validate_config(config)
        cfg = dict(config or {})
        channel = (cfg.get("channel") or "").strip()
        if channel:
            pkg = _check_playwright_package()
            if not pkg.get("ok"):
                return pkg
            found = _detect_system_chrome_channel(channel)
            if found:
                return {"ok": True, "package": pkg.get("package"), "channel": channel, "executable": found}
            return {
                "ok": False,
                "package": pkg.get("package"),
                "channel": channel,
                "error": f"Browser channel {channel!r} not found on this machine.",
            }
        return check_playwright_available()


class ChromeHostPlugin:
    """Built-in `statement_fetch.hosts` plugin for installed Chrome with a dedicated persistent profile."""

    id = "chrome"
    target_kind = "web"
    _ALLOWED_KEYS = frozenset({"channel", "profile", "ephemeral", "headless", "executable_path"})

    def validate_config(self, config: Mapping[str, str] | None = None) -> None:
        cfg = dict(config or {})
        unknown = sorted(set(cfg) - self._ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"Unknown host option(s) for {self.id!r}: {', '.join(unknown)}")
        for k in ("channel", "profile", "executable_path"):
            if k in cfg and any(ord(c) < 32 for c in cfg[k]):
                raise ValueError(f"Invalid control character in host option {k!r}.")
        ephemeral = _parse_bool_opt(cfg["ephemeral"], key="ephemeral") if "ephemeral" in cfg else False
        if ephemeral and (cfg.get("profile") or "").strip():
            raise ValueError("Cannot combine host options ephemeral=true and profile=...")
        if "headless" in cfg:
            _parse_bool_opt(cfg["headless"], key="headless")

    def create(self, config: Mapping[str, str] | None = None) -> ChromeProfileHost:
        self.validate_config(config)
        cfg = dict(config or {})
        channel = (cfg.get("channel") or "chrome").strip() or "chrome"
        profile_raw = (cfg.get("profile") or "").strip()
        profile_dir = Path(profile_raw) if profile_raw else None
        ephemeral = _parse_bool_opt(cfg["ephemeral"], key="ephemeral") if "ephemeral" in cfg else False
        headless = _parse_bool_opt(cfg["headless"], key="headless") if "headless" in cfg else False
        exe_path = (cfg.get("executable_path") or "").strip() or None
        return ChromeProfileHost(
            channel=channel,
            profile_dir=profile_dir,
            ephemeral=ephemeral,
            headless=headless,
            executable_path=exe_path,
        )

    def check_health(self, config: Mapping[str, str] | None = None) -> dict[str, Any]:
        self.validate_config(config)
        cfg = dict(config or {})
        pkg = _check_playwright_package()
        if not pkg.get("ok"):
            return pkg
        exe_raw = (cfg.get("executable_path") or "").strip()
        channel = (cfg.get("channel") or "chrome").strip() or "chrome"
        profile_raw = (cfg.get("profile") or "").strip()
        ephemeral = _parse_bool_opt(cfg["ephemeral"], key="ephemeral") if "ephemeral" in cfg else False
        profile_info = "(ephemeral)" if ephemeral else str(Path(profile_raw).expanduser() if profile_raw else default_chrome_profile_dir())
        if exe_raw:
            exe_ok = Path(exe_raw).is_file()
            if exe_ok:
                return {"ok": True, "package": pkg.get("package"), "executable": exe_raw, "profile": profile_info}
            return {"ok": False, "package": pkg.get("package"), "error": f"Browser executable not found: {exe_raw}"}
        found = _detect_system_chrome_channel(channel)
        if found:
            return {"ok": True, "package": pkg.get("package"), "channel": channel, "executable": found, "profile": profile_info}
        return {
            "ok": False,
            "package": pkg.get("package"),
            "channel": channel,
            "error": f"Installed browser for channel {channel!r} not found. Install Chrome or pass --host-opt executable_path=...",
        }


class CdpChromeHostPlugin:
    """Built-in `statement_fetch.hosts` plugin attaching to an already-running Chrome via CDP."""

    id = "chrome-attach"
    target_kind = "web"
    _ALLOWED_KEYS = frozenset({"cdp_url", "reuse_tab"})

    def validate_config(self, config: Mapping[str, str] | None = None) -> None:
        cfg = dict(config or {})
        unknown = sorted(set(cfg) - self._ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"Unknown host option(s) for {self.id!r}: {', '.join(unknown)}")
        if "cdp_url" in cfg:
            validate_cdp_url(cfg["cdp_url"])
        if "reuse_tab" in cfg:
            _parse_bool_opt(cfg["reuse_tab"], key="reuse_tab")

    def create(self, config: Mapping[str, str] | None = None) -> CdpChromeHost:
        self.validate_config(config)
        cfg = dict(config or {})
        reuse_tab = _parse_bool_opt(cfg["reuse_tab"], key="reuse_tab") if "reuse_tab" in cfg else False
        return CdpChromeHost(cdp_url=(cfg.get("cdp_url") or "").strip(), reuse_tab=reuse_tab)

    def check_health(self, config: Mapping[str, str] | None = None) -> dict[str, Any]:
        self.validate_config(config)
        cfg = dict(config or {})
        pkg = _check_playwright_package()
        if not pkg.get("ok"):
            return pkg
        raw_url = (cfg.get("cdp_url") or "").strip()
        source = "explicit"
        if raw_url:
            endpoint = validate_cdp_url(raw_url)
        else:
            found = discover_chrome_cdp_url()
            if found is None:
                return {
                    "ok": False,
                    "package": pkg.get("package"),
                    "error": f"No active Chrome DevToolsActivePort found. {_CHROME_REMOTE_DEBUG_HINT}",
                }
            endpoint, port_file = found
            source = str(port_file)
        if not _check_cdp_tcp_reachable(endpoint):
            hint = (
                "Enable WSL mirrored networking, run statement-fetch from Windows, or pass --host-opt cdp_url=..."
                if _is_wsl() and source.startswith("/mnt/c/")
                else _CHROME_REMOTE_DEBUG_HINT
            )
            return {
                "ok": False,
                "package": pkg.get("package"),
                "cdp_url": endpoint,
                "source": source,
                "error": f"Chrome CDP endpoint {endpoint} is not reachable. {hint}",
            }
        return {
            "ok": True,
            "package": pkg.get("package"),
            "cdp_url": endpoint,
            "source": source,
        }
