"""OSS-safe host-boundary diagnostics, URL/text redaction, and opt-in local debug bundles."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ._staging import write_private_text_atomic

MAX_DIAGNOSTIC_STEPS = 25
MAX_DIAGNOSTIC_BYTES = 4096
MAX_REPORT_FIELD_CHARS = 200

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SIX_DIGITS_RE = re.compile(r"\d{6,}")
_PURE_HEX_16_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_TOKEN_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=_-]{16,}$")
_EMBEDDED_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"""(?i)(?:"|')?authorization(?:"|')?\s*[:=]\s*(?:"|')?(?:bearer\s+|basic\s+)?[^\s,;\"'}\]]+(?:"|')?"""
)
_COOKIE_HEADER_RE = re.compile(r"""(?i)(?<![A-Za-z0-9_-])(?:"|')?(?:set-)?cookie(?:"|')?\s*[:=][^\r\n]+""")
_BEARER_RE = re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_SECRET_KV_RE = re.compile(
    r"""(?i)(?:"|')?(\b[A-Za-z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|session[_-]?id|jsessionid))(?:"|')?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;\"'}\]]+)"""
)
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_CARD_NUMBER_RE = re.compile(r"(?<!\d)(?:\d{4}[-\s]?){3}\d{4}(?!\d)")
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:[\\/][^\s\"'<>|;,]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|;,]+")
_POSIX_PATH_RE = re.compile(r"(?<!://)(?<![A-Za-z0-9_./}>-])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*")
_SEMICOLON_PARAM_RE = re.compile(r";[^/\s?#]*")

# Text-stripped structural DOM skeleton for opt-in local `--debug-dir` captures.
# Deliberately omits innerText, textContent, input values, href query strings, and balances.
STRUCTURAL_DOM_SNAPSHOT_JS = """() => {
  const MAX_NODES = 400;
  const MAX_DEPTH = 14;
  let count = 0;
  const lines = [];
  const keepAttrs = ['id', 'name', 'type', 'role', 'data-testid', 'aria-expanded', 'aria-selected', 'aria-disabled'];
  function walk(el, depth) {
    if (!el || count >= MAX_NODES || depth > MAX_DEPTH) return;
    if (el.nodeType !== 1) return;
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'script' || tag === 'style' || tag === 'svg' || tag === 'noscript') return;
    count += 1;
    const parts = [tag];
    for (const attr of keepAttrs) {
      const val = el.getAttribute && el.getAttribute(attr);
      if (val) {
        const clean = String(val).replace(/\\s+/g, ' ').trim().slice(0, 48);
        if (clean) parts.push(`${attr}=${clean}`);
      }
    }
    const cls = typeof el.className === 'string' ? el.className.trim().replace(/\\s+/g, '.').slice(0, 64) : '';
    if (cls) parts.push(`.${cls}`);
    if (el.disabled) parts.push('[disabled]');
    if (el.hidden) parts.push('[hidden]');
    lines.push('  '.repeat(depth) + parts.join(' '));
    const children = el.children || [];
    for (let i = 0; i < children.length && count < MAX_NODES; i += 1) {
      walk(children[i], depth + 1);
    }
  }
  walk(document.body || document.documentElement, 0);
  return lines.join('\\n');
}"""


def _looks_like_opaque_token(segment: str) -> bool:
    if not segment:
        return False
    if _SIX_DIGITS_RE.search(segment):
        return True
    if _UUID_RE.fullmatch(segment):
        return True
    if _PURE_HEX_16_RE.fullmatch(segment):
        return True
    if len(segment) >= 16 and _TOKEN_CHARS_RE.fullmatch(segment):
        has_digit = any(c.isdigit() for c in segment)
        has_alpha = any(c.isalpha() for c in segment)
        has_upper = any(c.isupper() for c in segment)
        has_lower = any(c.islower() for c in segment)
        if has_digit and has_alpha:
            return True
        if "=" in segment and (has_digit or has_upper):
            return True
        if has_upper and has_lower and "-" not in segment:
            return True
    return False


def redact_url_host_path(url: str) -> str:
    """Return redacted `<host><path>` with `;params`, query, fragment, userinfo, and opaque ID segments stripped."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low.startswith("about:"):
        return raw.split("?", 1)[0].split("#", 1)[0][:64]
    if low.startswith(("data:", "blob:")):
        return low.split(":", 1)[0] + ":"
    try:
        parts = urlsplit(raw)
    except ValueError:
        return redact_text(raw, max_len=120)
    host = (parts.hostname or "").lower().rstrip(".")
    raw_path = parts.path or ""
    if raw_path:
        raw_segs = raw_path.split("/")
        clean_segs: list[str] = []
        for seg in raw_segs:
            # Strip matrix/session params such as ;jsessionid=...
            base = seg.split(";", 1)[0]
            if base and _looks_like_opaque_token(base):
                clean_segs.append("{id}")
            else:
                clean_segs.append(base)
        norm_path = "/".join(clean_segs)
        if not norm_path.startswith("/"):
            norm_path = "/" + norm_path
    else:
        norm_path = ""
    if host:
        return f"{host}{norm_path}"
    return norm_path


def redact_text(text: str, *, max_len: int = MAX_REPORT_FIELD_CHARS) -> str:
    """Collapse whitespace, redact URLs/tokens/IBANs/long numeric IDs, and cap length."""
    raw = str(text or "")
    if not raw:
        return ""
    collapsed = re.sub(r"[\x00-\x1f\x7f\s]+", " ", raw).strip()
    if not collapsed:
        return ""
    collapsed = _AUTH_HEADER_RE.sub("Authorization=[redacted]", collapsed)
    collapsed = _COOKIE_HEADER_RE.sub("Cookie=[redacted]", collapsed)
    collapsed = _EMBEDDED_URL_RE.sub(lambda m: redact_url_host_path(m.group(0)), collapsed)
    collapsed = _SEMICOLON_PARAM_RE.sub("", collapsed)
    collapsed = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=[redacted]", collapsed)
    collapsed = _BEARER_RE.sub("[redacted]", collapsed)
    collapsed = _IBAN_RE.sub("{iban}", collapsed)
    collapsed = _CARD_NUMBER_RE.sub("{id}", collapsed)
    collapsed = _LONG_DIGITS_RE.sub("{id}", collapsed)
    collapsed = _WIN_PATH_RE.sub("[path]", collapsed)
    collapsed = _UNC_PATH_RE.sub("[path]", collapsed)
    collapsed = _POSIX_PATH_RE.sub("[path]", collapsed)
    if max_len > 0 and len(collapsed) > max_len:
        if max_len <= 1:
            return collapsed[:max_len]
        return collapsed[: max_len - 1] + "…"
    return collapsed


def configure_logging(
    *,
    level_name: str | None = None,
    default_level: str = "WARNING",
    loggers: tuple[str, ...] = ("statement-fetch",),
) -> str:
    """Configure stdlib logging for `statement-fetch` loggers and return the normalized lowercase level name."""
    raw = (level_name or os.environ.get("STATEMENT_FETCH_LOG_LEVEL") or default_level).strip().upper()
    valid = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "WARN": logging.WARNING,
        "ERROR": logging.ERROR,
        "CRITICAL": logging.CRITICAL,
    }
    numeric = valid.get(raw)
    if numeric is None:
        raw = default_level.strip().upper()
        numeric = valid.get(raw, logging.WARNING)
    if raw == "WARN":
        raw = "WARNING"

    root = logging.getLogger()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in loggers:
        lg = logging.getLogger(name)
        lg.setLevel(numeric)
        if not lg.handlers and not root.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(formatter)
            lg.addHandler(handler)
            lg.propagate = False
    return raw.lower()


class DiagnosticRecorder:
    """Bounded, OSS-safe breadcrumb recorder for host/session boundaries and stage transitions."""

    def __init__(self, *, max_steps: int = MAX_DIAGNOSTIC_STEPS) -> None:
        self.max_steps = max(1, int(max_steps))
        self._t0 = time.monotonic()
        self._steps: deque[dict[str, Any]] = deque(maxlen=self.max_steps)
        self.last_stage: str = ""
        self.url_host_path: str = ""
        self.exc_type: str = ""
        self.error_code: str = ""

    def set_stage(self, stage: str) -> None:
        cleaned = redact_text(stage, max_len=64)
        if cleaned:
            self.last_stage = cleaned

    def set_url(self, url: str) -> None:
        redacted = redact_url_host_path(url)
        if redacted:
            self.url_host_path = redacted[:MAX_REPORT_FIELD_CHARS]

    def set_error(self, exc: BaseException | str, *, error_code: str = "") -> None:
        if isinstance(exc, BaseException):
            self.exc_type = redact_text(exc.__class__.__name__, max_len=80)
            code = error_code or str(exc) or exc.__class__.__name__
        else:
            code = error_code or str(exc)
        if code:
            self.error_code = redact_text(code, max_len=MAX_REPORT_FIELD_CHARS)

    def record(
        self,
        action: str,
        *,
        detail: str = "",
        ok: bool = True,
        duration_ms: int | None = None,
        url: str = "",
    ) -> None:
        if url:
            self.set_url(url)
        entry: dict[str, Any] = {
            "t_ms": max(0, round((time.monotonic() - self._t0) * 1000)),
            "action": redact_text(action, max_len=64) or "step",
        }
        if detail:
            clean_detail = redact_text(detail, max_len=160)
            if clean_detail:
                entry["detail"] = clean_detail
        if not ok:
            entry["ok"] = False
        if duration_ms is not None:
            entry["ms"] = max(0, int(duration_ms))
        self._steps.append(entry)

    def last_step_summary(self) -> str:
        if not self._steps:
            return ""
        last = self._steps[-1]
        action = str(last.get("action") or "")
        detail = str(last.get("detail") or "")
        text = f"{action}: {detail}" if detail else action
        return redact_text(text, max_len=MAX_REPORT_FIELD_CHARS)

    def to_dict(self, *, include_steps: bool = True, max_bytes: int = MAX_DIAGNOSTIC_BYTES) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.last_stage:
            out["last_stage"] = self.last_stage
        if self.url_host_path:
            out["url_host_path"] = self.url_host_path
        if self.exc_type:
            out["exc_type"] = self.exc_type
        if self.error_code:
            out["error_code"] = self.error_code
        if include_steps and self._steps:
            out["steps"] = [dict(s) for s in self._steps]

        cap = max(64, int(max_bytes))
        if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) <= cap:
            return out

        if "steps" in out:
            steps_list = list(out["steps"])
            out["truncated"] = True
            while steps_list and len(json.dumps({**out, "steps": steps_list}, ensure_ascii=False).encode("utf-8")) > cap:
                # Drop oldest breadcrumbs first so the most recent failure context survives.
                steps_list.pop(0)
            if steps_list:
                out["steps"] = steps_list
            else:
                out.pop("steps", None)

        if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) <= cap:
            return out

        # Final safeguard: trim string fields if still above cap.
        for key in ("error_code", "url_host_path", "exc_type", "last_stage"):
            val = out.get(key)
            if isinstance(val, str) and len(val) > 32:
                out[key] = redact_text(val, max_len=32)
            if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) <= cap:
                break
        return out


def redact_multiline_snapshot(text: str, *, max_lines: int = 500, max_line_len: int = 200) -> str:
    """Redact a multi-line UI or DOM snapshot line-by-line."""
    lines = (text or "").splitlines()[:max_lines]
    out: list[str] = []
    for line in lines:
        leading = len(line) - len(line.lstrip(" "))
        indent = " " * min(leading, 32)
        body = redact_text(line.strip(), max_len=max_line_len)
        if body:
            out.append(f"{indent}{body}")
    return "\n".join(out) + ("\n" if out else "")


def write_debug_bundle(
    debug_dir: Path,
    *,
    diagnostics: dict[str, Any],
    dom_snapshot: str | None = None,
    ui_snapshot: str | None = None,
) -> Path:
    """Write redacted local debug artifacts (`diagnostics.json` + optional structural snapshot) with 0o700/0o600 perms."""
    target_dir = Path(debug_dir)
    if target_dir.is_symlink():
        raise ValueError(f"Refusing to write debug bundle to symlink directory: {target_dir}")
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)
    write_private_text_atomic(
        target_dir / "diagnostics.json",
        json.dumps(diagnostics, indent=2, ensure_ascii=False) + "\n",
    )
    if dom_snapshot is not None:
        write_private_text_atomic(
            target_dir / "dom-snapshot.txt",
            redact_multiline_snapshot(dom_snapshot),
        )
    if ui_snapshot is not None:
        write_private_text_atomic(
            target_dir / "ui-snapshot.txt",
            redact_multiline_snapshot(ui_snapshot),
        )
    return target_dir
