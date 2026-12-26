"""Async session orchestration, same-origin streaming fetch, and request validation."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import logging
import math
import shutil
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from ._contracts import (
    AccountInfo,
    AccountsProvider,
    AccountsRequest,
    AccountValidatingProvider,
    ConfirmationOutcome,
    ConfirmationWaiter,
    FetchRequest,
    FetchResult,
    Host,
    HostBusyError,
    LoginRequiredError,
    LoginTimeoutError,
    LoginWaiter,
    Page,
    Provider,
    ProviderSpec,
    SessionClosedError,
    Target,
    TargetResolvingProvider,
    WebTarget,
    allowed_document_url,
    validate_target,
)
from ._diagnostics import (
    MAX_DIAGNOSTIC_BYTES,
    STRUCTURAL_DOM_SNAPSHOT_JS,
    DiagnosticRecorder,
    summarize_ui_snapshot,
    write_debug_bundle,
)
from ._staging import Stage, _ConfirmationHandler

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
    *,
    strict: bool = False,
    include_defaults: bool = True,
) -> dict[str, Any]:
    """Parse, default-fill, and strictly validate provider options from CLI `KEY=VALUE` pairs or a mapping.

    When `strict=True`, rejects implicit type coercions (e.g. stringified ints or bool-to-str choices).
    When `include_defaults=False`, returns only explicitly supplied option keys.
    """
    opts: dict[str, Any] = {o.name: o.default for o in spec.options} if include_defaults else {}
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
            if strict:
                raise ValueError(f"unknown option {key!r} for provider {spec.id!r}")
            raise ValueError(f"Unknown option {key!r} for provider {spec.id!r}.")
        ospec = by_name[key]
        if val is None:
            continue
        if ospec.type == "bool":
            if isinstance(val, bool):
                opts[key] = val
            elif not strict and isinstance(val, str):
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
            elif not strict and isinstance(val, str):
                try:
                    opts[key] = int(val.strip())
                except ValueError as exc:
                    raise ValueError(f"Invalid int value {val!r} for option {key!r}.") from exc
            else:
                raise ValueError(f"Invalid int value {val!r} for option {key!r}.")
        else:
            if not strict and isinstance(val, bool) and ospec.choices and ("true" if val else "false") in ospec.choices:
                val = "true" if val else "false"
            if not isinstance(val, str):
                raise ValueError(f"Invalid str value {val!r} for option {key!r}.")
            if ospec.choices and val not in ospec.choices:
                if strict:
                    raise ValueError(f"invalid value {val!r} for option {key!r}; choices: {', '.join(ospec.choices)}")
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
        "  if (typeof __raw !== 'string') return __val;\n"
        "  const __byteLen = new TextEncoder().encode(__raw).length;\n"
        f"  if (__byteLen > {int(max_bytes)}) return {{ __sfChunkedTooLarge: true, byteLen: __byteLen }};\n"
        f"  if (__byteLen <= {int(chunk_size)}) return __val;\n"
        "  const __key = 'j_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 10);\n"
        "  globalThis.__sfFetchBuf = globalThis.__sfFetchBuf || Object.create(null);\n"
        "  globalThis.__sfFetchBuf[__key] = __raw;\n"
        "  return { __sfChunkedJson: true, key: __key, totalLen: __raw.length, byteLen: __byteLen };\n"
        "}"
    )
    res = await page.evaluate(wrapped, arg, timeout_s=timeout_s)
    if isinstance(res, dict) and res.get("__sfChunkedTooLarge"):
        raise RuntimeError(
            f"evaluate_large_json payload exceeds max_bytes ({int(res.get('byteLen') or 0)} > {max_bytes})"
        )
    if isinstance(res, dict) and res.get("__sfChunkedJson") and res.get("key"):
        # Each UTF-16 code unit encodes to at most 3 UTF-8 bytes (or 4 for surrogate pairs,
        # which consume 2 UTF-16 units -> <=2 UTF-8 bytes per unit), so chunk_size // 3
        # guarantees every sliced UTF-8 payload stays within `chunk_size` bytes.
        utf16_slice_len = max(1, int(chunk_size) // 3)
        raw_json = await _read_chunked_page_buffer(
            page,
            str(res["key"]),
            int(res.get("totalLen") or 0),
            chunk_size=utf16_slice_len,
            max_chars=max_bytes,
            timeout_s=timeout_s,
            label="evaluate_large_json",
        )
        if len(raw_json.encode("utf-8")) > max_bytes:
            raise RuntimeError(
                f"evaluate_large_json payload exceeds max_bytes ({len(raw_json.encode('utf-8'))} > {max_bytes})"
            )
        return json.loads(raw_json)
    return res


def _validate_timeout(value: float, *, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {name}: {value!r}")
    try:
        val = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}: {value!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    return val


def _validate_login_timeout(login_timeout_s: float) -> float:
    return _validate_timeout(login_timeout_s, name="login_timeout_s")


def make_confirmation_handler(
    session: Any,
    stage: Stage,
    *,
    display_name: str,
    budget_s: float,
    enabled: bool = False,
    poll_interval: float = WATCH_EVERY,
    on_waiting: Callable[[str, str], None] | None = None,
    on_resumed: Callable[[], None] | None = None,
) -> _ConfirmationHandler:
    """Build a bounded, shared-budget mid-run confirmation coordinator bound to `session` and `stage`.

    When ``enabled`` is ``False`` (the default), requests never invoke
    ``session.wait_for_confirmation`` and immediately record ``"not_requested"``
    in ``observed.confirmations``.
    """
    remaining_budget_s = _validate_timeout(budget_s, name="confirmation_timeout_s")
    cleared_keys: set[tuple[str, str, str]] = set()

    async def _handle(
        artifact_id: str,
        reason: str,
        check_cleared: Callable[[], Awaitable[bool]],
        *,
        timeout_s: float | None = None,
        key: str = "",
    ) -> ConfirmationOutcome:
        nonlocal remaining_budget_s
        if not enabled:
            stage.record_confirmation(artifact_id, reason, "not_requested", 0.0)
            return "not_requested"

        if not isinstance(session, ConfirmationWaiter):
            stage.record_confirmation(artifact_id, reason, "unsupported", 0.0)
            return "unsupported"

        dedup_key = (str(artifact_id), str(reason), str(key))
        if dedup_key in cleared_keys:
            stage.record_confirmation(artifact_id, reason, "timed_out", 0.0)
            return "timed_out"

        if remaining_budget_s <= 0.0:
            stage.record_confirmation(artifact_id, reason, "timed_out", 0.0)
            return "timed_out"

        effective_timeout = remaining_budget_s
        if timeout_s is not None:
            requested = _validate_timeout(timeout_s, name="timeout_s")
            effective_timeout = min(remaining_budget_s, requested)

        waiting_emitted = False

        def _notify_waiting() -> None:
            nonlocal waiting_emitted
            if not waiting_emitted:
                waiting_emitted = True
                if on_waiting is not None:
                    with contextlib.suppress(Exception):
                        on_waiting(artifact_id, reason)

        t_start = time.monotonic()
        returned_normally = False
        try:
            raw_outcome = await session.wait_for_confirmation(
                check_cleared,
                artifact_id=artifact_id,
                reason=reason,
                display_name=display_name,
                timeout_s=effective_timeout,
                poll_interval=poll_interval,
                on_waiting=_notify_waiting,
            )
            returned_normally = True
        finally:
            elapsed = max(0.0, time.monotonic() - t_start)
            if returned_normally and waiting_emitted and on_resumed is not None:
                with contextlib.suppress(Exception):
                    on_resumed()

        if raw_outcome == "unsupported":
            stage.record_confirmation(artifact_id, reason, "unsupported", elapsed)
            return "unsupported"

        remaining_budget_s = max(0.0, remaining_budget_s - elapsed)
        if raw_outcome is True or raw_outcome == "cleared":
            cleared_keys.add(dedup_key)
            stage.record_confirmation(artifact_id, reason, "cleared", elapsed)
            return "cleared"
        stage.record_confirmation(artifact_id, reason, "timed_out", elapsed)
        return "timed_out"

    return _handle


def validate_fetch_request(provider: Provider[Any], req: FetchRequest) -> tuple[str, ...]:
    """Validate and resolve requested artifacts, period, timeout, options, and account filters before opening a host."""
    spec = provider.spec
    if req.period_start > req.period_end:
        raise ValueError(
            f"period_start ({req.period_start.isoformat()}) must be on or before period_end ({req.period_end.isoformat()})."
        )
    _validate_login_timeout(req.login_timeout_s)
    _validate_timeout(req.confirmation_timeout_s, name="confirmation_timeout_s")
    if req.time_budget_s is not None:
        _validate_timeout(req.time_budget_s, name="time_budget_s")
    if not isinstance(req.confirmation_handback, bool):
        raise ValueError(f"confirmation_handback must be a boolean, got {req.confirmation_handback!r}")
    if not isinstance(req.include_gated_history, bool):
        raise ValueError(f"include_gated_history must be a boolean, got {req.include_gated_history!r}")
    resolved = spec.resolve_artifacts(req.artifacts)
    if req.accounts and not spec.supports_accounts:
        raise ValueError(f"Provider {spec.id!r} does not support --accounts filtering.")
    if req.accounts and isinstance(provider, AccountValidatingProvider):
        provider.validate_accounts(req.accounts)
    parse_provider_options(req.options, spec)
    return resolved


def normalize_fetch_request(provider: Provider[Any], req: FetchRequest) -> FetchRequest:
    """Validate `req` and return a normalized copy preserving all `FetchRequest` fields."""
    resolved_artifacts = validate_fetch_request(provider, req)
    normalized_opts = parse_provider_options(req.options, provider.spec)
    return replace(req, artifacts=resolved_artifacts, options=normalized_opts)


# A provider that watches `time_budget_s` itself may finish its last step in this extra time.
TIME_BUDGET_GRACE_S: float = 30.0
TIME_BUDGET_REASON = "time_budget"


def _hard_limit_for(time_budget_s: float | None) -> float | None:
    """Seconds after which the runner stops `fetch`; None without a budget."""
    return None if time_budget_s is None else time_budget_s + min(TIME_BUDGET_GRACE_S, time_budget_s / 10)


async def _execute_provider_fetch(
    provider: Provider[Any],
    session: Any,
    req: FetchRequest,
    stage: Stage,
    *,
    timings: dict[str, float],
    poll_interval: float = WATCH_EVERY,
    on_confirmation_waiting: Callable[[str, str], None] | None = None,
    on_confirmation_resumed: Callable[[], None] | None = None,
) -> None:
    """Attach confirmation handler, run `provider.fetch`, detach handler, and merge download timings.

    With `req.time_budget_s` set, a fetch that overruns is stopped and what it staged is kept: every
    requested artifact it had not accounted for becomes incomplete. Waiting for a person does not
    count, and the budget starts again afterwards, as the hosted window's saving limit does.
    """
    limit_s = _hard_limit_for(req.time_budget_s)
    limit = asyncio.timeout(limit_s)

    def _waiting(artifact_id: str, reason: str) -> None:
        if limit_s is not None:
            limit.reschedule(None)
        if on_confirmation_waiting is not None:
            on_confirmation_waiting(artifact_id, reason)

    confirm = make_confirmation_handler(
        session,
        stage,
        display_name=provider.spec.display_name,
        budget_s=req.confirmation_timeout_s,
        enabled=req.confirmation_handback,
        poll_interval=poll_interval,
        on_waiting=_waiting,
        on_resumed=on_confirmation_resumed,
    )

    async def _confirm(*args: Any, **kwargs: Any) -> ConfirmationOutcome:
        try:
            return await confirm(*args, **kwargs)
        finally:
            # However the wait ended, a provider that carries on is on the clock again.
            if limit_s is not None and limit.when() is None:
                limit.reschedule(asyncio.get_running_loop().time() + limit_s)

    stage.attach_confirmation_handler(_confirm)
    t_dl = time.monotonic()
    try:
        try:
            async with limit:
                await provider.fetch(session, req, stage)
        except TimeoutError:
            if not limit.expired():
                raise  # the provider's own timeout
        if limit.expired():
            stage.note("runner.time_budget", f"stopped after {time.monotonic() - t_dl:.0f}s")
            stage.truncate(req.artifacts, TIME_BUDGET_REASON)
    finally:
        stage.attach_confirmation_handler(None)
        timings["download"] = round(time.monotonic() - t_dl, 3)
        for t_key, t_val in stage.timings_s.items():
            timings.setdefault(t_key, t_val)


def _finalize_stage_outcome(
    stage: Stage,
    *,
    requested_artifacts: tuple[str, ...],
    period_start: date,
    period_end: date,
    timings: dict[str, float],
    started_at: float,
) -> Literal["ok", "empty", "partial", "error"]:
    """Finalize stage accounting/coverage and stamp total elapsed time."""
    status = stage.finalize(requested_artifacts, period_start, period_end)
    timings["total"] = round(time.monotonic() - started_at, 3)
    return status


def _build_diagnostics_dict(
    recorder: DiagnosticRecorder,
    stage: Stage | None,
    *,
    include_steps: bool,
) -> dict[str, Any]:
    """Build redacted diagnostics payload while preserving stage warnings."""
    diag = recorder.to_dict(include_steps=include_steps, max_bytes=MAX_DIAGNOSTIC_BYTES)
    if stage is not None and stage.warnings:
        existing_warnings = list(diag.get("warnings") or [])
        for w in stage.warnings:
            if w not in existing_warnings:
                existing_warnings.append(w)
        diag["warnings"] = existing_warnings
    return diag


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


async def _capture_session_snapshot(session: Any) -> tuple[str | None, str | None, str]:
    """Best-effort capture of a structural DOM snapshot or UI snapshot (with optional focus)."""
    if session is None:
        return None, None, ""
    eval_fn = getattr(session, "evaluate", None)
    if callable(eval_fn):
        try:
            dom = await asyncio.wait_for(eval_fn(STRUCTURAL_DOM_SNAPSHOT_JS), timeout=5.0)
            if isinstance(dom, str):
                return dom, None, ""
        except Exception as exc:
            log.debug("debug DOM snapshot capture failed: %s", exc)
    diag_snap_fn = getattr(session, "diagnostic_snapshot", None)
    if callable(diag_snap_fn):
        try:
            res = await asyncio.wait_for(diag_snap_fn(), timeout=10.0)
            if isinstance(res, tuple) and len(res) == 2:
                raw_focus, raw_ui = res
                focus = raw_focus if isinstance(raw_focus, str) else ""
                ui = raw_ui if isinstance(raw_ui, str) else None
                return None, ui, focus
        except Exception as exc:
            log.debug("diagnostic UI snapshot capture failed: %s", exc)
        return None, None, ""
    snap_fn = getattr(session, "snapshot", None)
    if callable(snap_fn):
        try:
            ui = await asyncio.wait_for(snap_fn(), timeout=10.0)
            if isinstance(ui, str):
                return None, ui, ""
        except Exception as exc:
            log.debug("debug UI snapshot capture failed: %s", exc)
    return None, None, ""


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
    no_logoff: bool = False,
    fail_if_logged_out: bool = False,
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

    interrupted = False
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
        allowed_web_hosts = target.allowed_hosts if isinstance(target, WebTarget) else ()

        async def _guarded_is_logged_in() -> bool:
            return bool(await provider.is_logged_in(session))

        if fail_if_logged_out:
            _emit_stage("login_check")
            try:
                is_signed_in = await asyncio.wait_for(
                    _guarded_is_logged_in(),
                    timeout=min(15.0, valid_timeout),
                )
            except (asyncio.CancelledError, SessionClosedError):
                raise
            except (asyncio.TimeoutError, Exception) as exc:
                log.debug("fail_if_logged_out is_logged_in check failed: %s", exc)
                is_signed_in = False
            finally:
                timing_buf["login"] = round(time.monotonic() - t_login, 3)
            if not is_signed_in:
                raise LoginRequiredError("Session is not logged in (--fail-if-logged-out).")
            logged_in = True
        elif isinstance(session, LoginWaiter):
            raw_post_login = getattr(provider, "is_post_login_url", None)
            if callable(raw_post_login):
                if allowed_web_hosts:
                    def _guarded_post_login(url: str) -> bool:
                        return allowed_document_url(url, hosts=allowed_web_hosts) and bool(raw_post_login(url))
                    post_login_fn: Any = _guarded_post_login
                else:
                    post_login_fn = raw_post_login
            else:
                post_login_fn = None
            try:
                waited_ok = await session.wait_for_login(
                    _guarded_is_logged_in,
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
                    if await asyncio.wait_for(_guarded_is_logged_in(), timeout=min(15.0, valid_timeout)):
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
                        if await asyncio.wait_for(_guarded_is_logged_in(), timeout=min(15.0, remaining)):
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
    except Exception:
        if diagnostics is not None:
            diagnostics.freeze_stage()
        raise
    except BaseException:
        interrupted = True
        if diagnostics is not None:
            diagnostics.freeze_stage()
        raise
    finally:
        try:
            if not interrupted and on_before_close is not None and session is not None:
                with contextlib.suppress(Exception):
                    maybe_coro = on_before_close(session)
                    if asyncio.iscoroutine(maybe_coro):
                        await maybe_coro
            if logged_in and session is not None and not no_logoff:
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
    effective_req = replace(req, options=normalized_opts)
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
    persist_receipts: bool = True,
    on_stage: Callable[[str], None] | None = None,
    on_live_view: Callable[[str], None] | None = None,
    poll_interval: float = WATCH_EVERY,
    debug_dir: Path | None = None,
    no_logoff: bool = False,
    fail_if_logged_out: bool = False,
) -> FetchResult:
    """Single async fetch orchestration path built on `run_authenticated_session`."""
    effective_req = normalize_fetch_request(provider, req)
    requested_artifacts = effective_req.artifacts
    t0 = time.monotonic()
    timings: dict[str, float] = {}
    recorder = DiagnosticRecorder()
    target = resolve_provider_target(provider, effective_req)
    _validate_host_target_compatibility(provider, host, target)
    try:
        stage = Stage(
            provider.spec.id,
            stage_dir=stage_dir,
            spec=provider.spec,
            skip_existing=req.skip_existing,
            existing_keys=req.existing_keys,
        )
        if not persist_receipts:
            stage._persistent = False
        stage.attach_diagnostics(recorder)
    except Exception as exc:
        recorder.set_error(exc)
        timings["total"] = round(time.monotonic() - t0, 3)
        diag = _build_diagnostics_dict(recorder, None, include_steps=True)
        if debug_dir is not None:
            with contextlib.suppress(Exception):
                write_debug_bundle(debug_dir, diagnostics=recorder.to_local_dict())
        return FetchResult(
            provider=provider.spec.id,
            status="error",
            stage_dir=stage_dir,
            manifest_path=None,
            errors=(str(exc) or exc.__class__.__name__,),
            timings_s=dict(timings),
            diagnostics=diag,
        )

    captured_debug: dict[str, Any] = {"dom": None, "ui": None, "extra": None, "artifacts": None, "done": False}
    completed_ok = {"value": False}

    def _emit_stage(name: str) -> None:
        recorder.set_stage(name)
        if on_stage is not None:
            with contextlib.suppress(Exception):
                on_stage(name)

    async def _capture_failure_evidence(sess: Any) -> None:
        if captured_debug["done"] or completed_ok["value"] or sess is None:
            return
        captured_debug["done"] = True
        has_eval = callable(getattr(sess, "evaluate", None))
        has_diag_snap = callable(getattr(sess, "diagnostic_snapshot", None))
        has_snap = callable(getattr(sess, "snapshot", None))
        dom: str | None = None
        ui: str | None = None
        focus = ""
        if has_eval:
            if debug_dir is not None:
                dom, _, _ = await _capture_session_snapshot(sess)
        elif has_diag_snap or has_snap:
            _, ui, focus = await _capture_session_snapshot(sess)
            if ui is not None or focus:
                summary: dict[str, Any] = summarize_ui_snapshot(ui) if ui is not None else {"fp": "", "nodes": 0, "roles": {}}
                if focus:
                    summary["focus"] = focus
                recorder.add_ui_probe("close", summary)
        captured_debug["dom"] = dom
        captured_debug["ui"] = ui
        if debug_dir is not None:
            extra_fn = getattr(sess, "debug_snapshots", None)
            if callable(extra_fn):
                with contextlib.suppress(Exception):
                    extra = extra_fn()
                    if isinstance(extra, Mapping) and extra:
                        captured_debug["extra"] = dict(extra)
            art_fn = getattr(sess, "debug_artifacts", None)
            if callable(art_fn):
                with contextlib.suppress(Exception):
                    raw_art = art_fn()
                    if inspect.isawaitable(raw_art):
                        raw_art = await asyncio.wait_for(raw_art, timeout=10.0)
                    if isinstance(raw_art, Mapping) and raw_art:
                        captured_debug["artifacts"] = {
                            str(k): v
                            for k, v in raw_art.items()
                            if isinstance(k, str) and isinstance(v, str)
                        }

    async def _before_close(sess: Any) -> None:
        await _capture_failure_evidence(sess)

    async def _action(sess: Any, session_timings: dict[str, float]) -> FetchResult:
        _emit_stage("downloading")

        def _on_confirmation_waiting(art: str, rsn: str) -> None:
            recorder.record("confirmation_waiting", detail=f"{art}:{rsn}")
            _emit_stage("confirmation_waiting")

        await _execute_provider_fetch(
            provider,
            sess,
            effective_req,
            stage,
            timings=session_timings,
            poll_interval=poll_interval,
            on_confirmation_waiting=_on_confirmation_waiting,
            on_confirmation_resumed=lambda: _emit_stage("downloading"),
        )

        _emit_stage("validating")
        status = _finalize_stage_outcome(
            stage,
            requested_artifacts=requested_artifacts,
            period_start=req.period_start,
            period_end=req.period_end,
            timings=session_timings,
            started_at=t0,
        )

        completed_ok["value"] = status == "ok"
        if status != "ok":
            recorder.freeze_stage()
            await _capture_failure_evidence(sess)
        diag = _build_diagnostics_dict(recorder, stage, include_steps=(status != "ok"))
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
            coverage=stage.coverage,
        )

    def _finalize_failed_fetch(
        exc: Exception,
        *,
        status: Any,
        default_msg: str,
        record_stage_error: bool = False,
    ) -> FetchResult:
        recorder.set_error(exc)
        err_msg = str(exc) or default_msg
        if record_stage_error or stage.artifacts:
            stage.error(err_msg)
            if stage.artifacts:
                stage.finalize(requested_artifacts, req.period_start, req.period_end)
            else:
                stage._apply_coverage_poisoning()
        timings["total"] = round(time.monotonic() - t0, 3)
        diag = _build_diagnostics_dict(recorder, stage, include_steps=True)
        if debug_dir is not None:
            with contextlib.suppress(Exception):
                write_debug_bundle(
                    debug_dir,
                    diagnostics=recorder.to_local_dict(),
                    dom_snapshot=captured_debug["dom"],
                    ui_snapshot=captured_debug["ui"],
                    extra_snapshots=captured_debug["extra"],
                    extra_artifacts=captured_debug["artifacts"],
                )
        manifest_path: Path | None = None
        kept_dir: Path | None = stage.root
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
        return FetchResult(
            provider=provider.spec.id,
            status=status,
            stage_dir=kept_dir,
            manifest_path=manifest_path,
            artifacts=stage.artifacts,
            skipped=stage.skipped,
            errors=stage.errors if stage.errors else (err_msg,),
            timings_s=dict(timings),
            diagnostics=diag,
            coverage=stage.coverage,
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
            on_before_close=_before_close,
            no_logoff=no_logoff,
            fail_if_logged_out=fail_if_logged_out,
        )
        if debug_dir is not None and res.status != "ok":
            with contextlib.suppress(Exception):
                write_debug_bundle(
                    debug_dir,
                    diagnostics=recorder.to_local_dict(),
                    dom_snapshot=captured_debug["dom"],
                    ui_snapshot=captured_debug["ui"],
                    extra_snapshots=captured_debug["extra"],
                    extra_artifacts=captured_debug["artifacts"],
                )
        return res
    except LoginRequiredError as exc:
        return _finalize_failed_fetch(
            exc,
            status="login_required",
            default_msg="Session is not logged in (--fail-if-logged-out).",
        )
    except LoginTimeoutError as exc:
        return _finalize_failed_fetch(
            exc,
            status="login_timeout",
            default_msg=f"Login timed out after {int(effective_req.login_timeout_s)}s",
        )
    except SessionClosedError as exc:
        return _finalize_failed_fetch(
            exc,
            status="window_closed",
            default_msg="Session was closed before fetch completed.",
        )
    except HostBusyError as exc:
        return _finalize_failed_fetch(
            exc,
            status="host_busy",
            default_msg="Target host is busy.",
        )
    except asyncio.CancelledError:
        timings["total"] = round(time.monotonic() - t0, 3)
        if stage.artifacts:
            stage.error("Cancelled during fetch.")
            diag = _build_diagnostics_dict(recorder, stage, include_steps=True)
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
        has_valid = any(a.valid for a in stage.artifacts)
        return _finalize_failed_fetch(
            exc,
            status="partial" if has_valid else "error",
            default_msg=exc.__class__.__name__,
            record_stage_error=True,
        )
