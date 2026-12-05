"""Async session orchestration, same-origin streaming fetch, and request validation."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import shutil
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from ._contracts import (
    AccountInfo,
    AccountsProvider,
    AccountsRequest,
    FetchRequest,
    FetchResult,
    Host,
    HostBusyError,
    LoginTimeoutError,
    LoginWaiter,
    Page,
    Provider,
    ProviderSpec,
    SessionClosedError,
    Target,
    TargetResolvingProvider,
    allowed_document_url,
    validate_target,
)
from ._diagnostics import (
    MAX_DIAGNOSTIC_BYTES,
    STRUCTURAL_DOM_SNAPSHOT_JS,
    DiagnosticRecorder,
    write_debug_bundle,
)
from ._staging import Stage

log = logging.getLogger("statement-fetch.runner")

WATCH_EVERY = 0.5

_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE = frozenset({"0", "false", "no", "off"})


def allowed_document(url: str, *, hosts: tuple[str, ...]) -> bool:
    """Allow only HTTPS (or loopback HTTP for local fixtures) on `hosts`, plus internal blank/data/blob URLs.

    Matches exact hostnames or subdomains of entries in `hosts` (ports are not pinned).
    """
    return allowed_document_url(url, hosts=hosts)


def parse_provider_options(
    raw_options: Mapping[str, Any] | Iterable[str] | None,
    spec: ProviderSpec,
) -> dict[str, Any]:
    """Parse, default-fill, and strictly validate provider options from CLI `KEY=VALUE` pairs or a mapping."""
    opts: dict[str, Any] = {o.name: o.default for o in spec.options}
    by_name = {o.name: o for o in spec.options}
    if not raw_options:
        return opts

    pairs: list[tuple[str, Any]] = []
    if isinstance(raw_options, Mapping):
        for k, v in raw_options.items():
            if not isinstance(k, str):
                raise ValueError(f"Option name must be str, got {k!r}")
            pairs.append((k.strip(), v))
    else:
        for raw in raw_options:
            if "=" not in raw:
                raise ValueError(f"Invalid --opt {raw!r}; expected KEY=VALUE.")
            k, v = raw.split("=", 1)
            pairs.append((k.strip(), v))

    for key, val in pairs:
        if key not in by_name:
            raise ValueError(f"Unknown option {key!r} for provider {spec.id!r}.")
        ospec = by_name[key]
        if val is None:
            continue
        if ospec.type == "bool":
            if isinstance(val, bool):
                opts[key] = val
            elif isinstance(val, str):
                low = val.strip().lower()
                if low in _BOOL_TRUE:
                    opts[key] = True
                elif low in _BOOL_FALSE:
                    opts[key] = False
                else:
                    raise ValueError(f"Invalid bool value {val!r} for option {key!r}; expected true/false.")
            else:
                raise ValueError(f"Invalid bool value {val!r} for option {key!r}.")
        elif ospec.type == "int":
            if isinstance(val, bool):
                raise ValueError(f"Invalid int value {val!r} for option {key!r}.")
            if isinstance(val, int):
                opts[key] = val
            elif isinstance(val, str):
                try:
                    opts[key] = int(val.strip())
                except ValueError as exc:
                    raise ValueError(f"Invalid int value {val!r} for option {key!r}.") from exc
            else:
                raise ValueError(f"Invalid int value {val!r} for option {key!r}.")
        else:
            if isinstance(val, bool) and ospec.choices and ("true" if val else "false") in ospec.choices:
                val = "true" if val else "false"
            if not isinstance(val, str):
                raise ValueError(f"Invalid str value {val!r} for option {key!r}.")
            if ospec.choices and val not in ospec.choices:
                raise ValueError(
                    f"Invalid option {key!r}={val!r} for provider {spec.id!r}; "
                    f"allowed: {', '.join(ospec.choices)}"
                )
            opts[key] = val
    return opts


async def fetch_same_origin_bytes(
    page: Page,
    url: str,
    *,
    allowed_hosts: tuple[str, ...] = (),
    same_origin_only: bool = True,
    timeout_s: float = 45.0,
    max_bytes: int = 32 * 1024 * 1024,
) -> tuple[bytes, str]:
    """Fetch an authenticated document via `fetch(url, {credentials:'include', redirect:'error'})`.

    By default (`same_origin_only=True`), validates `target.origin === window.location.origin` and
    uses `mode: 'same-origin'`. When `same_origin_only=False`, requires non-empty `allowed_hosts`
    (fail-closed), validates HTTPS/loopback + `allowed_hosts` in both Python and browser JS, and
    uses `mode: 'cors'`. Always rejects redirects and enforces `max_bytes` while streaming chunks.
    """
    cleaned = (url or "").strip()
    if not cleaned or "\\" in cleaned or any(ord(c) < 32 for c in cleaned):
        raise ValueError(f"Invalid URL for authenticated fetch: {url!r}")
    if cleaned.startswith("//"):
        raise ValueError(f"Refused protocol-relative credentialed fetch to {cleaned!r}")
    if not same_origin_only and not allowed_hosts:
        raise ValueError("same_origin_only=False requires non-empty allowed_hosts")
    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid URL for authenticated fetch: {url!r}") from exc
    if allowed_hosts and parsed.scheme:
        if not allowed_document(cleaned, hosts=allowed_hosts):
            raise ValueError(f"Refused credentialed fetch to disallowed URL {cleaned!r} (allowed: {allowed_hosts})")

    chunk_size = 40_000
    allowed_js = json.dumps([h.lower().strip(".") for h in allowed_hosts])
    same_origin_js = "true" if same_origin_only else "false"
    fetch_mode = "same-origin" if same_origin_only else "cors"
    expr = f"""async (href) => {{
      const maxBytes = {int(max_bytes)};
      const chunkSize = {int(chunk_size)};
      const allowedHosts = {allowed_js};
      const sameOriginOnly = {same_origin_js};
      const target = new URL(href, window.location.href);
      if (target.username || target.password) {{
        return {{ ok: false, status: 'userinfo_not_allowed' }};
      }}
      const h = (target.hostname || '').toLowerCase().replace(/^\\[|\\]$/g, '').replace(/\\.$/, '');
      const isLoopback = (h === '127.0.0.1' || h === 'localhost' || h === '::1');
      if (target.protocol !== 'https:' && !(target.protocol === 'http:' && isLoopback)) {{
        return {{ ok: false, status: 'scheme_not_allowed' }};
      }}
      if (sameOriginOnly && target.origin !== window.location.origin) {{
        return {{ ok: false, status: 'cross_origin' }};
      }}
      if (allowedHosts.length > 0) {{
        const okHost = allowedHosts.some(a => h === a || (!isLoopback && h.endsWith('.' + a)));
        if (!okHost) {{
          return {{ ok: false, status: 'host_not_allowed' }};
        }}
      }}
      href = target.href;
      let resp;
      try {{
        resp = await fetch(href, {{ credentials: 'include', mode: '{fetch_mode}', redirect: 'error' }});
      }} catch (err) {{
        return {{ ok: false, status: 'fetch_error', error: String(err) }};
      }}
      if (!resp.ok) return {{ ok: false, status: resp.status }};
      const cl = Number(resp.headers.get('content-length') || 0);
      if (cl > maxBytes) {{
        try {{ await resp.body?.cancel(); }} catch (_e) {{}}
        return {{ ok: false, status: 'too_large', size: cl }};
      }}
      let bytes;
      if (resp.body && typeof resp.body.getReader === 'function') {{
        const reader = resp.body.getReader();
        const chunks = [];
        let total = 0;
        while (true) {{
          const {{ done, value }} = await reader.read();
          if (done) break;
          total += value.byteLength;
          if (total > maxBytes) {{
            try {{ await reader.cancel(); }} catch (_e) {{}}
            return {{ ok: false, status: 'too_large', size: total }};
          }}
          chunks.push(value);
        }}
        bytes = new Uint8Array(total);
        let offset = 0;
        for (const c of chunks) {{
          bytes.set(c, offset);
          offset += c.byteLength;
        }}
      }} else {{
        const buf = await resp.arrayBuffer();
        if (buf.byteLength > maxBytes) {{
          return {{ ok: false, status: 'too_large', size: buf.byteLength }};
        }}
        bytes = new Uint8Array(buf);
      }}
      let bin = '';
      const step = 0x8000;
      for (let i = 0; i < bytes.length; i += step) {{
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
      }}
      const b64 = btoa(bin);
      const disp = resp.headers.get('content-disposition') || '';
      if (b64.length <= chunkSize) {{
        return {{ ok: true, status: resp.status, disp, b64 }};
      }}
      const key = 'b_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 10);
      globalThis.__sfFetchBuf = globalThis.__sfFetchBuf || Object.create(null);
      globalThis.__sfFetchBuf[key] = b64;
      return {{ ok: true, status: resp.status, disp, chunked: true, key, totalLen: b64.length }};
    }}"""
    res = await page.evaluate(expr, cleaned, timeout_s=timeout_s)
    if not isinstance(res, dict) or not res.get("ok"):
        status = res.get("status") if isinstance(res, dict) else "unknown"
        detail = f": {res['error']}" if isinstance(res, dict) and res.get("error") else ""
        raise RuntimeError(f"Same-origin fetch failed for {cleaned!r} (HTTP {status}{detail})")
    if res.get("chunked") and res.get("key"):
        buf_key = str(res["key"])
        total_len = int(res.get("totalLen") or 0)
        max_b64_chars = max(1, ((int(max_bytes) + 2) // 3) * 4)
        b64_text = await _read_chunked_page_buffer(
            page,
            buf_key,
            total_len,
            chunk_size=chunk_size,
            max_chars=max_b64_chars,
            timeout_s=timeout_s,
            label=cleaned,
        )
    else:
        b64_text = str(res.get("b64") or "")
    raw = base64.b64decode(b64_text)
    if not raw:
        raise RuntimeError(f"Same-origin fetch returned empty body for {cleaned!r}")
    return raw, str(res.get("disp") or "")


async def _read_chunked_page_buffer(
    page: Page,
    buf_key: str,
    total_len: int,
    *,
    chunk_size: int = 40_000,
    max_chars: int = 32 * 1024 * 1024,
    timeout_s: float = 45.0,
    label: str = "buffer",
) -> str:
    """Drain a large string from `globalThis.__sfFetchBuf[buf_key]` in bounded chunks and clean up."""
    if chunk_size <= 0:
        raise RuntimeError(f"Invalid chunk_size {chunk_size!r} for {label!r}")
    cleanup_expr = "(k) => { if (globalThis.__sfFetchBuf) { delete globalThis.__sfFetchBuf[k]; } return true; }"
    if total_len <= 0 or total_len > max_chars:
        with contextlib.suppress(Exception):
            await page.evaluate(cleanup_expr, buf_key, timeout_s=10.0)
        raise RuntimeError(f"Chunked transfer length {total_len} out of bounds (1..{max_chars}) for {label!r}")
    parts: list[str] = []
    slice_expr = (
        "(arg) => { const b = globalThis.__sfFetchBuf; const s = b && b[arg.key]; "
        "if (typeof s !== 'string') return null; "
        "const end0 = Math.min(s.length, arg.offset + arg.len); "
        "let end = end0; "
        "if (end < s.length) { const code = s.charCodeAt(end - 1); "
        "if (code >= 0xD800 && code <= 0xDBFF) end += 1; } "
        "return { piece: s.slice(arg.offset, end), nextOffset: end }; }"
    )
    try:
        offset = 0
        while offset < total_len:
            res_slice = await page.evaluate(
                slice_expr,
                {"key": buf_key, "offset": offset, "len": chunk_size},
                timeout_s=min(30.0, max(5.0, timeout_s)),
            )
            if isinstance(res_slice, dict):
                piece = res_slice.get("piece")
                next_offset = res_slice.get("nextOffset")
                if (
                    not isinstance(piece, str)
                    or not piece
                    or not isinstance(next_offset, int)
                    or isinstance(next_offset, bool)
                    or next_offset <= offset
                ):
                    raise RuntimeError(f"Chunked transfer failed at offset {offset} for {label!r}")
                parts.append(piece)
                offset = next_offset
            elif isinstance(res_slice, str) and res_slice:
                parts.append(res_slice)
                offset += len(res_slice.encode("utf-16-le")) // 2
            else:
                raise RuntimeError(f"Chunked transfer failed at offset {offset} for {label!r}")
    finally:
        with contextlib.suppress(Exception):
            await page.evaluate(cleanup_expr, buf_key, timeout_s=10.0)
    return "".join(parts)


async def evaluate_large_json(
    page: Page,
    expression: str,
    arg: Any = None,
    *,
    timeout_s: float = 60.0,
    chunk_size: int = 16_000,
    max_bytes: int = 32 * 1024 * 1024,
) -> Any:
    """Evaluate a JS function that may return a JSON payload larger than transport evaluate caps (>64 KB).

    When the serialized UTF-8 JSON byte length exceeds `chunk_size`, stores it in
    `globalThis.__sfFetchBuf[key]` and transfers it in bounded slices, cleaning up in a `finally:` block.
    Small payloads return inline in a single `page.evaluate()` call.
    """
    if chunk_size <= 0:
        raise RuntimeError(f"Invalid chunk_size {chunk_size!r} for evaluate_large_json")
    if max_bytes <= 0:
        raise RuntimeError(f"Invalid max_bytes {max_bytes!r} for evaluate_large_json")
    wrapped = (
        "async (__arg) => {\n"
        f"  const __fn = ({expression});\n"
        "  const __val = await __fn(__arg);\n"
        "  if (__val === undefined || __val === null) return __val;\n"
        "  const __raw = JSON.stringify(__val);\n"
        f"  if (typeof __raw !== 'string' || new TextEncoder().encode(__raw).length <= {int(chunk_size)}) return __val;\n"
        "  const __key = 'j_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 10);\n"
        "  globalThis.__sfFetchBuf = globalThis.__sfFetchBuf || Object.create(null);\n"
        "  globalThis.__sfFetchBuf[__key] = __raw;\n"
        "  return { __sfChunkedJson: true, key: __key, totalLen: __raw.length };\n"
        "}"
    )
    res = await page.evaluate(wrapped, arg, timeout_s=timeout_s)
    if isinstance(res, dict) and res.get("__sfChunkedJson") and res.get("key"):
        raw_json = await _read_chunked_page_buffer(
            page,
            str(res["key"]),
            int(res.get("totalLen") or 0),
            chunk_size=chunk_size,
            max_chars=max_bytes,
            timeout_s=timeout_s,
            label="evaluate_large_json",
        )
        return json.loads(raw_json)
    return res


def _validate_login_timeout(login_timeout_s: float) -> float:
    try:
        val = float(login_timeout_s)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid login_timeout_s: {login_timeout_s!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"login_timeout_s must be a finite positive number, got {login_timeout_s!r}")
    return val


def validate_fetch_request(provider: Provider[Any], req: FetchRequest) -> tuple[str, ...]:
    """Validate and resolve requested artifacts, period, timeout, options, and account filters before opening a host."""
    spec = provider.spec
    if req.period_start > req.period_end:
        raise ValueError(
            f"period_start ({req.period_start.isoformat()}) must be on or before period_end ({req.period_end.isoformat()})."
        )
    _validate_login_timeout(req.login_timeout_s)
    resolved = spec.resolve_artifacts(req.artifacts)
    if req.accounts and not spec.supports_accounts:
        raise ValueError(f"Provider {spec.id!r} does not support --accounts filtering.")
    parse_provider_options(req.options, spec)
    return resolved


def resolve_provider_target(provider: Provider[Any], req: FetchRequest | AccountsRequest) -> Target:
    """Resolve and validate the typed `Target` honoring `TargetResolvingProvider.resolve_target` when present."""
    if isinstance(provider, TargetResolvingProvider):
        target = provider.resolve_target(req)
    else:
        target = provider.spec.target
    return validate_target(target, owner=f"Provider {provider.spec.id!r}")


def _validate_host_target_compatibility(provider: Provider[Any], host: Host[Any, Any], target: Target) -> None:
    host_kind = str(getattr(host, "target_kind", "") or "").strip().lower()
    target_kind = str(target.kind or "").strip().lower()
    if host_kind != target_kind:
        raise ValueError(
            f"Host {host.name!r} (target_kind={host_kind!r}) cannot open {target_kind!r} target "
            f"for provider {provider.spec.id!r}."
        )


async def _capture_session_snapshot(session: Any) -> tuple[str | None, str | None]:
    """Best-effort capture of a redacted text-stripped DOM snapshot (Web) or UI snapshot (Android)."""
    if session is None:
        return None, None
    eval_fn = getattr(session, "evaluate", None)
    if callable(eval_fn):
        try:
            dom = await asyncio.wait_for(eval_fn(STRUCTURAL_DOM_SNAPSHOT_JS), timeout=5.0)
            if isinstance(dom, str):
                return dom, None
        except Exception as exc:
            log.debug("debug DOM snapshot capture failed: %s", exc)
    snap_fn = getattr(session, "snapshot", None)
    if callable(snap_fn):
        try:
            ui = await asyncio.wait_for(snap_fn(), timeout=10.0)
            if isinstance(ui, str):
                return None, ui
        except Exception as exc:
            log.debug("debug UI snapshot capture failed: %s", exc)
    return None, None


async def run_authenticated_session(
    provider: Provider[Any],
    host: Host[Any, Any],
    *,
    target: Target,
    login_timeout_s: float,
    action: Callable[[Any, dict[str, float]], Any],
    timings: dict[str, float] | None = None,
    on_stage: Callable[[str], None] | None = None,
    on_live_view: Callable[[str], None] | None = None,
    poll_interval: float = WATCH_EVERY,
    diagnostics: DiagnosticRecorder | None = None,
    on_before_close: Callable[[Any], Any] | None = None,
) -> Any:
    """Single authenticated session lifecycle shared by `fetch` and `accounts`."""
    _validate_host_target_compatibility(provider, host, target)
    valid_timeout = _validate_login_timeout(login_timeout_s)
    timing_buf = timings if timings is not None else {}
    session: Any = None
    logged_in = False

    def _emit_stage(name: str) -> None:
        if diagnostics is not None:
            diagnostics.set_stage(name)
        if on_stage is not None:
            with contextlib.suppress(Exception):
                on_stage(name)

    if diagnostics is not None:
        attach_host = getattr(host, "attach_diagnostics", None)
        if callable(attach_host):
            attach_host(diagnostics)

    try:
        _emit_stage("opening")
        t_open = time.monotonic()
        session = await host.open(target)
        timing_buf["open"] = round(time.monotonic() - t_open, 3)

        if diagnostics is not None:
            attach_sess = getattr(session, "attach_diagnostics", None)
            if callable(attach_sess):
                attach_sess(diagnostics)

        expected_session_type = provider.spec.session_type
        if expected_session_type is not None and not isinstance(session, expected_session_type):
            raise TypeError(
                f"Host {host.name!r} returned incompatible session {type(session).__name__} "
                f"for provider {provider.spec.id!r} (expected {expected_session_type.__name__})."
            )

        lv_url = str(getattr(host, "live_view_url", "") or "").strip()
        if lv_url and on_live_view is not None:
            with contextlib.suppress(Exception):
                on_live_view(lv_url)

        t_login = time.monotonic()
        deadline = t_login + max(0.5, valid_timeout)
        if isinstance(session, LoginWaiter):
            async def _check_logged_in() -> bool:
                return bool(await provider.is_logged_in(session))

            raw_post_login = getattr(provider, "is_post_login_url", None)
            post_login_fn = raw_post_login if callable(raw_post_login) else None
            try:
                waited_ok = await session.wait_for_login(
                    _check_logged_in,
                    display_name=provider.spec.display_name,
                    timeout_s=valid_timeout,
                    poll_interval=poll_interval,
                    on_waiting=lambda: _emit_stage("login_waiting"),
                    is_post_login_url=post_login_fn,
                )
            finally:
                timing_buf["login"] = round(time.monotonic() - t_login, 3)
            if waited_ok is not True:
                raise LoginTimeoutError(f"Login timed out after {int(valid_timeout)}s")
            logged_in = True
        else:
            show_tab_fn = getattr(session, "show_tab", None)
            can_auto_focus = callable(show_tab_fn) and bool(getattr(session, "auto_focus", False))
            if can_auto_focus:
                try:
                    if await asyncio.wait_for(provider.is_logged_in(session), timeout=min(15.0, valid_timeout)):
                        logged_in = True
                except (asyncio.CancelledError, SessionClosedError):
                    raise
                except (asyncio.TimeoutError, Exception) as exc:
                    log.debug("initial is_logged_in probe error before focus: %s", exc)
            if not logged_in:
                _emit_stage("login_waiting")
                if can_auto_focus and callable(show_tab_fn):
                    with contextlib.suppress(Exception):
                        await show_tab_fn()
                last_poll_error: str = ""
                warned_errors: set[str] = set()
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timing_buf["login"] = round(time.monotonic() - t_login, 3)
                        suffix = f" (last is_logged_in error: {last_poll_error})" if last_poll_error else ""
                        raise LoginTimeoutError(f"Login timed out after {int(valid_timeout)}s{suffix}")
                    try:
                        if await asyncio.wait_for(provider.is_logged_in(session), timeout=min(15.0, remaining)):
                            logged_in = True
                            break
                    except (asyncio.CancelledError, SessionClosedError):
                        raise
                    except (asyncio.TimeoutError, Exception) as exc:
                        err_desc = f"{exc.__class__.__name__}: {exc}" if str(exc) else exc.__class__.__name__
                        last_poll_error = err_desc
                        if err_desc not in warned_errors:
                            warned_errors.add(err_desc)
                            log.warning("is_logged_in raised %s during login poll", err_desc)
                        else:
                            log.debug("transient is_logged_in error during login poll: %s", exc)
                    await asyncio.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))
            timing_buf["login"] = round(time.monotonic() - t_login, 3)

        return await action(session, timing_buf)
    finally:
        if on_before_close is not None and session is not None:
            with contextlib.suppress(Exception):
                maybe_coro = on_before_close(session)
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro
        try:
            if logged_in and session is not None:
                _emit_stage("logoff")
                try:
                    await asyncio.wait_for(provider.logoff(session), timeout=8.0)
                except (asyncio.TimeoutError, Exception) as exc:
                    log.debug("provider logoff ended with %s", exc)
        finally:
            try:
                await asyncio.wait_for(host.close(), timeout=10.0)
            except (asyncio.TimeoutError, Exception) as exc:
                log.warning("host.close ended with %r", exc)


async def run_async_accounts(
    provider: AccountsProvider[Any],
    host: Host[Any, Any],
    req: AccountsRequest,
    *,
    on_stage: Callable[[str], None] | None = None,
    on_live_view: Callable[[str], None] | None = None,
    poll_interval: float = WATCH_EVERY,
) -> list[AccountInfo]:
    """Run account discovery using the shared authenticated session lifecycle."""
    if not provider.spec.supports_accounts or not isinstance(provider, AccountsProvider):
        raise ValueError(f"Provider {provider.spec.id!r} does not support `accounts` discovery.")
    _validate_login_timeout(req.login_timeout_s)
    normalized_opts = parse_provider_options(req.options, provider.spec)
    effective_req = AccountsRequest(
        login_timeout_s=req.login_timeout_s,
        options=normalized_opts,
    )
    target = resolve_provider_target(provider, effective_req)
    _validate_host_target_compatibility(provider, host, target)

    async def _action(sess: Any, _timings: dict[str, float]) -> list[AccountInfo]:
        return await provider.accounts(sess, effective_req)

    return await run_authenticated_session(
        provider,
        host,
        target=target,
        login_timeout_s=effective_req.login_timeout_s,
        action=_action,
        on_stage=on_stage,
        on_live_view=on_live_view,
        poll_interval=poll_interval,
    )


async def run_async_fetch(
    provider: Provider[Any],
    host: Host[Any, Any],
    req: FetchRequest,
    *,
    stage_dir: Path | None = None,
    on_stage: Callable[[str], None] | None = None,
    on_live_view: Callable[[str], None] | None = None,
    poll_interval: float = WATCH_EVERY,
    debug_dir: Path | None = None,
) -> FetchResult:
    """Single async fetch orchestration path built on `run_authenticated_session`."""
    requested_artifacts = validate_fetch_request(provider, req)
    normalized_opts = parse_provider_options(req.options, provider.spec)
    effective_req = FetchRequest(
        period_start=req.period_start,
        period_end=req.period_end,
        explicit_range=req.explicit_range,
        artifacts=requested_artifacts,
        accounts=req.accounts,
        options=normalized_opts,
        login_timeout_s=req.login_timeout_s,
        skip_existing=req.skip_existing,
    )
    t0 = time.monotonic()
    timings: dict[str, float] = {}
    recorder = DiagnosticRecorder()
    target = resolve_provider_target(provider, effective_req)
    _validate_host_target_compatibility(provider, host, target)
    try:
        stage = Stage(provider.spec.id, stage_dir=stage_dir, spec=provider.spec)
        stage.attach_diagnostics(recorder)
    except Exception as exc:
        recorder.set_error(exc)
        timings["total"] = round(time.monotonic() - t0, 3)
        diag = recorder.to_dict(include_steps=True, max_bytes=MAX_DIAGNOSTIC_BYTES)
        if debug_dir is not None:
            with contextlib.suppress(Exception):
                write_debug_bundle(debug_dir, diagnostics=diag)
        return FetchResult(
            provider=provider.spec.id,
            status="error",
            stage_dir=stage_dir,
            manifest_path=None,
            errors=(str(exc) or exc.__class__.__name__,),
            timings_s=dict(timings),
            diagnostics=diag,
        )

    captured_debug: dict[str, str | None] = {"dom": None, "ui": None}
    completed_ok = {"value": False}

    def _emit_stage(name: str) -> None:
        recorder.set_stage(name)
        if on_stage is not None:
            with contextlib.suppress(Exception):
                on_stage(name)

    async def _before_close(sess: Any) -> None:
        if debug_dir is None or completed_ok["value"]:
            return
        dom, ui = await _capture_session_snapshot(sess)
        captured_debug["dom"] = dom
        captured_debug["ui"] = ui

    async def _action(sess: Any, session_timings: dict[str, float]) -> FetchResult:
        _emit_stage("downloading")
        t_dl = time.monotonic()
        await provider.fetch(sess, effective_req, stage)
        session_timings["download"] = round(time.monotonic() - t_dl, 3)

        _emit_stage("validating")
        accounted = (
            {a.artifact_id for a in stage.artifacts}
            | {s.get("artifact", "") for s in stage.skipped}
            | set(stage.coverage.keys())
        )
        for req_art in requested_artifacts:
            if req_art not in accounted:
                stage.error(f"Requested artifact {req_art!r} was neither staged nor skipped by provider.")

        session_timings["total"] = round(time.monotonic() - t0, 3)
        has_valid = any(a.valid for a in stage.artifacts)
        has_unexhausted = any(
            isinstance(c, dict) and (c.get("exhausted") is False or bool(c.get("truncated_reason")))
            for c in stage.coverage.values()
        )
        if stage.errors and has_valid:
            status: Literal["ok", "empty", "partial", "error"] = "partial"
        elif stage.errors:
            status = "error"
        elif has_unexhausted:
            status = "partial"
        elif not stage.artifacts:
            status = "empty"
        else:
            status = "ok"

        completed_ok["value"] = status == "ok"
        diag = recorder.to_dict(include_steps=(status != "ok"), max_bytes=MAX_DIAGNOSTIC_BYTES)
        manifest_path = stage.write_manifest(
            timings_s=session_timings,
            period_start=req.period_start,
            period_end=req.period_end,
            requested_artifacts=requested_artifacts,
            diagnostics=diag,
        )
        return FetchResult(
            provider=provider.spec.id,
            status=status,
            stage_dir=stage.root,
            manifest_path=manifest_path,
            artifacts=stage.artifacts,
            skipped=stage.skipped,
            errors=stage.errors,
            timings_s=dict(session_timings),
            diagnostics=diag,
        )

    try:
        res = await run_authenticated_session(
            provider,
            host,
            target=target,
            login_timeout_s=effective_req.login_timeout_s,
            action=_action,
            timings=timings,
            on_stage=on_stage,
            on_live_view=on_live_view,
            poll_interval=poll_interval,
            diagnostics=recorder,
            on_before_close=_before_close if debug_dir is not None else None,
        )
        if debug_dir is not None and res.status != "ok":
            with contextlib.suppress(Exception):
                write_debug_bundle(
                    debug_dir,
                    diagnostics=res.diagnostics,
                    dom_snapshot=captured_debug["dom"],
                    ui_snapshot=captured_debug["ui"],
                )
        return res
    except LoginTimeoutError as exc:
        recorder.set_error(exc)
        timings["total"] = round(time.monotonic() - t0, 3)
        diag = recorder.to_dict(include_steps=True, max_bytes=MAX_DIAGNOSTIC_BYTES)
        if debug_dir is not None:
            with contextlib.suppress(Exception):
                write_debug_bundle(
                    debug_dir,
                    diagnostics=diag,
                    dom_snapshot=captured_debug["dom"],
                    ui_snapshot=captured_debug["ui"],
                )
        kept_dir: Path | None = stage.root
        if stage.owns_dir and not stage.artifacts:
            shutil.rmtree(stage.root, ignore_errors=True)
            kept_dir = None
        return FetchResult(
            provider=provider.spec.id,
            status="login_timeout",
            stage_dir=kept_dir,
            manifest_path=None,
            errors=(str(exc) or f"Login timed out after {int(effective_req.login_timeout_s)}s",),
            timings_s=dict(timings),
            diagnostics=diag,
        )
    except SessionClosedError as exc:
        recorder.set_error(exc)
        timings["total"] = round(time.monotonic() - t0, 3)
        diag = recorder.to_dict(include_steps=True, max_bytes=MAX_DIAGNOSTIC_BYTES)
        if debug_dir is not None:
            with contextlib.suppress(Exception):
                write_debug_bundle(
                    debug_dir,
                    diagnostics=diag,
                    dom_snapshot=captured_debug["dom"],
                    ui_snapshot=captured_debug["ui"],
                )
        kept_dir = stage.root
        if stage.owns_dir and not stage.artifacts:
            shutil.rmtree(stage.root, ignore_errors=True)
            kept_dir = None
        return FetchResult(
            provider=provider.spec.id,
            status="window_closed",
            stage_dir=kept_dir,
            manifest_path=None,
            errors=(str(exc) or "Session was closed before fetch completed.",),
            timings_s=dict(timings),
            diagnostics=diag,
        )
    except HostBusyError as exc:
        recorder.set_error(exc)
        timings["total"] = round(time.monotonic() - t0, 3)
        diag = recorder.to_dict(include_steps=True, max_bytes=MAX_DIAGNOSTIC_BYTES)
        if debug_dir is not None:
            with contextlib.suppress(Exception):
                write_debug_bundle(
                    debug_dir,
                    diagnostics=diag,
                    dom_snapshot=captured_debug["dom"],
                    ui_snapshot=captured_debug["ui"],
                )
        kept_dir = stage.root
        if stage.owns_dir and not stage.artifacts:
            shutil.rmtree(stage.root, ignore_errors=True)
            kept_dir = None
        return FetchResult(
            provider=provider.spec.id,
            status="host_busy",
            stage_dir=kept_dir,
            manifest_path=None,
            errors=(str(exc) or "Target host is busy.",),
            timings_s=dict(timings),
            diagnostics=diag,
        )
    except asyncio.CancelledError:
        timings["total"] = round(time.monotonic() - t0, 3)
        if stage.artifacts:
            stage.error("Cancelled during fetch.")
            diag = recorder.to_dict(include_steps=True, max_bytes=MAX_DIAGNOSTIC_BYTES)
            with contextlib.suppress(Exception):
                stage.write_manifest(
                    timings_s=timings,
                    period_start=req.period_start,
                    period_end=req.period_end,
                    requested_artifacts=requested_artifacts,
                    diagnostics=diag,
                )
        elif stage.owns_dir:
            shutil.rmtree(stage.root, ignore_errors=True)
        raise
    except Exception as exc:
        recorder.set_error(exc)
        stage.error(str(exc) or exc.__class__.__name__)
        timings["total"] = round(time.monotonic() - t0, 3)
        diag = recorder.to_dict(include_steps=True, max_bytes=MAX_DIAGNOSTIC_BYTES)
        if debug_dir is not None:
            with contextlib.suppress(Exception):
                write_debug_bundle(
                    debug_dir,
                    diagnostics=diag,
                    dom_snapshot=captured_debug["dom"],
                    ui_snapshot=captured_debug["ui"],
                )
        manifest_path = None
        kept_dir = stage.root
        if stage.artifacts:
            with contextlib.suppress(Exception):
                manifest_path = stage.write_manifest(
                    timings_s=timings,
                    period_start=req.period_start,
                    period_end=req.period_end,
                    requested_artifacts=requested_artifacts,
                    diagnostics=diag,
                )
        elif stage.owns_dir:
            shutil.rmtree(stage.root, ignore_errors=True)
            kept_dir = None
        has_valid = any(a.valid for a in stage.artifacts)
        return FetchResult(
            provider=provider.spec.id,
            status="partial" if has_valid else "error",
            stage_dir=kept_dir,
            manifest_path=manifest_path,
            artifacts=stage.artifacts,
            skipped=stage.skipped,
            errors=stage.errors,
            timings_s=dict(timings),
            diagnostics=diag,
        )
