"""OSS-safe host-boundary diagnostics, URL/text redaction, and opt-in local debug bundles."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import Counter, deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ._staging import write_private_text_atomic

MAX_DIAGNOSTIC_STEPS = 25
MAX_DIAGNOSTIC_MILESTONES = 8
MAX_DIAGNOSTIC_UI_PROBES = 4
MAX_DIAGNOSTIC_BYTES = 4096
LOCAL_DIAGNOSTIC_STEPS = 500
LOCAL_DIAGNOSTIC_MILESTONES = 64
LOCAL_DIAGNOSTIC_UI_PROBES = 16
LOCAL_DIAGNOSTIC_BYTES = 262144
MAX_REPORT_FIELD_CHARS = 200
ALLOWED_DEBUG_ARTIFACT_NAMES: frozenset[str] = frozenset(
    {"network-errors.json", "logcat.txt", "storage-diff.json"}
)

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
_YEAR_4_RE = re.compile(r"20[0-9]{2}")
_UI_DATE_GAP_RE = re.compile(r"\s*(?:[,/]\s*|[–—-]\s*)?")
_UI_TOKEN_RE = re.compile(r"\d+(?:[.,'\s]\d+)*|[^\W\d_]+(?:'[^\W\d_]+)?")
_UI_UNESCAPE_RE = re.compile(r'\\(["\\])')
_UI_STATE_TOKEN_RE = re.compile(r"\[([^\]]+)\]")
_UI_ROLE_CLEAN_RE = re.compile(r"[^a-z0-9_.-]")
_UI_NODE_LINE_RE = re.compile(
    r"^(?P<indent>[ \t]*)@[A-Za-z0-9_-]+\s+\[(?P<role>[A-Za-z0-9_.:-]+)\]"
    r'(?:\s+"(?P<label>(?:[^"\\]|\\.)*)")?'
    r"(?P<states>(?:\s+\[[^\]]+\])*)"
    r"\s*$"
)
_ANDROID_RES_ID_RE = re.compile(
    r"^(?:android|[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)+):id/[A-Za-z0-9_.-]{1,64}$"
)
_UI_CONTROL_ROLES = frozenset(
    {
        "button",
        "tab",
        "heading",
        "alert",
        "dialog",
        "checkbox",
        "switch",
        "radio",
        "progressbar",
        "text-field",
    }
)
_UI_ALLOWED_STATES = frozenset(
    {
        "disabled",
        "enabled",
        "checked",
        "unchecked",
        "selected",
        "focused",
        "expanded",
        "collapsed",
        "hidden",
        "editable",
        "scrollable",
        "hittable",
    }
)
_UI_MONTH_TOKENS = frozenset(
    {
        "jan",
        "feb",
        "mar",
        "apr",
        "may",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
        "january",
        "february",
        "march",
        "april",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    }
)
_UI_VOCABULARY = frozenset(
    {
        "generate", "export", "download", "apply", "cancel", "ok", "okay", "done", "back", "close",
        "retry", "try", "again", "continue", "next", "previous", "confirm", "select", "selected",
        "choose", "change", "edit", "save", "share", "send", "open", "view", "show", "hide",
        "search", "filter", "sort", "refresh", "reload", "update", "skip", "dismiss", "got", "it",
        "yes", "no", "allow", "deny", "accept", "agree", "more", "less", "add", "remove", "delete",
        "clear", "reset", "start", "stop", "help", "support", "contact", "sign", "log", "in", "out",
        "login", "logout", "unlock", "lock", "enter", "passcode", "password", "pin", "code",
        "verify", "verification", "resend",
        "statement", "statements", "document", "documents", "account", "accounts", "transaction",
        "transactions", "report", "reports", "file", "files", "period", "date", "dates", "range",
        "from", "to", "format", "csv", "pdf", "excel", "xlsx", "custom", "monthly", "annual",
        "yearly", "year", "month", "week", "day", "today", "yesterday", "all", "none", "type",
        "currency", "currencies", "language", "profile", "settings", "home", "menu", "tab", "page",
        "list", "details", "summary", "history", "fees", "tax", "interest", "savings", "personal",
        "business", "joint", "current", "crypto", "commodities", "invest", "investment",
        "investments", "stocks", "trading", "card", "cards", "ending", "balance", "hub", "email",
        "mail", "notification", "notifications", "app", "version", "device", "screen", "loading",
        "error", "errors", "failed", "failure", "fail", "unable", "unavailable", "temporarily",
        "something", "went", "wrong", "please", "wait", "later", "soon", "now", "too", "many",
        "requests", "attempts", "limit", "limits", "reached", "exceeded", "ready", "sent",
        "sending", "generating", "generated", "preparing", "prepared", "processing", "processed",
        "pending", "completed", "complete", "success", "successful", "successfully", "not", "found",
        "available", "required", "invalid", "expired", "timeout", "timed", "connection", "network",
        "internet", "offline", "online", "server", "service", "maintenance", "due", "results",
        "activity", "empty", "nothing", "data", "information",
        "a", "an", "the", "of", "for", "on", "at", "by", "with", "and", "or", "is", "are", "was",
        "were", "be", "been", "being", "we", "we'll", "we're", "we've", "you", "your",
        "you'll", "you're", "it's", "its", "this", "that", "these", "those", "there", "here",
        "can", "can't", "cannot", "could", "couldn't", "do", "don't", "does", "doesn't", "did",
        "didn't", "have", "has", "had", "if", "when", "once", "as", "so", "but", "any", "some",
        "only", "up", "minute", "minutes", "second", "seconds", "hour", "hours", "days", "months",
        "years", "new", "old", "last", "first",
        "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
        "january", "february", "march", "april", "june", "july", "august", "september", "october",
        "november", "december",
    }
)
_UI_NOTICE_ROLES = frozenset({"text", "label"})
_UI_TEXT_ROLES = frozenset({"text", "label", "text-field", "heading"})
_UI_NOTICE_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"error|wrong|failed|unable|try\s+again|unavailable|limit|too\s+many|"
    r"email|sent|ready|generating|preparing|processing|please\s+wait|"
    r"no\s+transactions|no\s+results|no\s+statements|no\s+documents|not\s+available|nothing\s+to\s+export|"
    r"couldn't|can't|cannot|passcode|reached|expired|maintenance|offline|connection"
    r")\b",
    re.IGNORECASE,
)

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


def _sanitize_ui_states(states_raw: str) -> list[str]:
    out: list[str] = []
    for raw_state in _UI_STATE_TOKEN_RE.findall(states_raw):
        st = raw_state.strip().lower()
        out.append(f"[{st}]" if st in _UI_ALLOWED_STATES else "[?]")
    return out


def _tokenize_ui_label(label: str) -> tuple[list[str], int]:
    """Tokenize a UI label under the closed vocabulary; returns (tokens, vocab_word_count)."""
    norm = label.replace("\u2019", "'")
    classified: list[tuple[str, str]] = []
    spans: list[tuple[int, int]] = []
    for match in _UI_TOKEN_RE.finditer(norm):
        raw_tok = match.group(0)
        spans.append(match.span())
        if raw_tok[0].isdigit():
            classified.append(("num", raw_tok))
        else:
            low = raw_tok.lower()
            if low in _UI_VOCABULARY:
                classified.append(("vocab", low))
            else:
                classified.append(("other", "_"))

    def _month_at(pos: int, gap: str) -> bool:
        # A year only counts as a date when nothing but a plain date separator sits between it and the month,
        # so a signed or currency-prefixed amount such as "-2024" or "€2025" is masked like any other number.
        if not 0 <= pos < len(classified):
            return False
        kind, val = classified[pos]
        return kind == "vocab" and val in _UI_MONTH_TOKENS and _UI_DATE_GAP_RE.fullmatch(gap) is not None

    tokens: list[str] = []
    vocab_count = 0
    for idx, (kind, val) in enumerate(classified):
        if kind == "vocab":
            tokens.append(val)
            vocab_count += 1
        elif kind == "other":
            if not tokens or tokens[-1] != "_":
                tokens.append("_")
        else:
            start, end = spans[idx]
            prev_is_month = idx > 0 and _month_at(idx - 1, norm[spans[idx - 1][1] : start])
            next_is_month = idx + 1 < len(classified) and _month_at(idx + 1, norm[end : spans[idx + 1][0]])
            if (prev_is_month or next_is_month) and _YEAR_4_RE.fullmatch(val):
                tokens.append(val)
            elif not tokens or tokens[-1] != "#":
                tokens.append("#")
    return tokens, vocab_count


def _format_tokens_bounded(
    tokens: list[str],
    *,
    states: list[str] | tuple[str, ...] = (),
    max_len: int,
    min_vocab: int,
) -> str:
    """Join tokens (and optional sanitized `[state]` tags) within `max_len` on whole-token boundaries."""
    state_parts: list[str] = []
    state_len = 0
    for st in states:
        added = len(st) + (1 if state_parts else 0)
        if state_len + added + 2 <= max_len:
            state_parts.append(st)
            state_len += added
    state_suffix = " ".join(state_parts)
    avail = max_len - (len(state_suffix) + 1 if state_suffix else 0)

    kept: list[str] = []
    cur_len = 0
    for tok in tokens:
        added = len(tok) + (1 if kept else 0)
        if cur_len + added > avail:
            break
        kept.append(tok)
        cur_len += added

    while kept and _YEAR_4_RE.fullmatch(kept[-1]) and (len(kept) < 2 or kept[-2] not in _UI_MONTH_TOKENS):
        kept.pop()

    kept_vocab = sum(1 for tok in kept if tok in _UI_VOCABULARY)
    if kept_vocab < min_vocab or not kept:
        return ""
    body = " ".join(kept)
    return f"{body} {state_suffix}" if state_suffix else body


def _format_res_id_bounded(res_id: str, states: list[str], *, max_len: int = 100) -> str:
    parts = [res_id]
    cur_len = len(res_id)
    for st in states:
        if cur_len + 1 + len(st) <= max_len:
            parts.append(st)
            cur_len += 1 + len(st)
    return " ".join(parts)


def summarize_ui_snapshot(text: str) -> dict[str, Any]:
    """Summarize an accessibility UI snapshot into a bounded structural digest that is safe to upload.

    Privacy invariant (closed vocabulary): every emitted label token in `controls` and `notices` is
    either a lower-case word from `_UI_VOCABULARY`, `_`, `#`, or a 4-digit 20xx year directly
    adjacent to an emitted month name. Bracketed states are restricted to `_UI_ALLOWED_STATES` (or
    `[?]`), role keys are restricted to `[a-z0-9_.-]` (<= 32 chars), and resource ids must match
    `android:id/...` or `<dotted.pkg>:id/<id>` (<= 100 chars).
    """
    node_count = 0
    withheld = 0
    role_counts: Counter[str] = Counter()
    structural_lines: list[str] = []
    ids: list[str] = []
    seen_ids: set[str] = set()
    controls: list[str] = []
    seen_controls: set[str] = set()
    notices: list[str] = []
    seen_notices: set[str] = set()

    for line in (text or "").splitlines():
        m = _UI_NODE_LINE_RE.match(line)
        if not m:
            continue
        node_count += 1
        depth = len(m.group("indent").expandtabs(2))
        role = _UI_ROLE_CLEAN_RE.sub("_", m.group("role").strip().lower())[:32] or "node"
        role_counts[role] += 1
        raw_label = m.group("label") or ""
        unescaped_label = _UI_UNESCAPE_RE.sub(r"\1", raw_label)
        clean_label = unescaped_label.strip()
        sanitized_states = _sanitize_ui_states(m.group("states") or "")
        states_str = " ".join(sanitized_states)

        # Displayed-text roles never count as resource ids, so on-screen text cannot pass through unmasked.
        is_res_id = bool(
            clean_label
            and role not in _UI_TEXT_ROLES
            and len(clean_label) <= 100
            and _ANDROID_RES_ID_RE.fullmatch(clean_label)
        )
        structural_lines.append(f"{depth}:{role}:{clean_label if is_res_id else ''}:{states_str}")

        if is_res_id:
            entry = _format_res_id_bounded(clean_label, sanitized_states, max_len=100)
            if entry not in seen_ids and len(ids) < 8:
                seen_ids.add(entry)
                ids.append(entry)
            continue

        if not clean_label:
            continue

        emitted = False
        if role in _UI_CONTROL_ROLES:
            tokens, vocab_count = _tokenize_ui_label(clean_label)
            if vocab_count >= 1:
                entry = _format_tokens_bounded(tokens, states=sanitized_states, max_len=40, min_vocab=1)
                if entry and entry not in seen_controls and len(controls) < 12:
                    seen_controls.add(entry)
                    controls.append(entry)
                    emitted = True
        elif role in _UI_NOTICE_ROLES and _UI_NOTICE_KEYWORD_RE.search(clean_label.replace("\u2019", "'")):
            tokens, vocab_count = _tokenize_ui_label(clean_label)
            if vocab_count >= 2:
                entry = _format_tokens_bounded(tokens, max_len=80, min_vocab=2)
                if entry and entry not in seen_notices and len(notices) < 3:
                    seen_notices.add(entry)
                    notices.append(entry)
                    emitted = True

        if not emitted:
            withheld += 1

    fp = hashlib.sha1("\n".join(structural_lines).encode("utf-8")).hexdigest()[:12]
    top_roles = dict(sorted(role_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8])
    return {
        "fp": fp,
        "nodes": node_count,
        "roles": top_roles,
        "ids": ids,
        "controls": controls,
        "notices": notices,
        "withheld": withheld,
    }


def _copy_probe(probe: Mapping[str, Any]) -> dict[str, Any]:
    copied: dict[str, Any] = {}
    for k, v in probe.items():
        if isinstance(v, dict):
            copied[k] = dict(v)
        elif isinstance(v, list):
            copied[k] = list(v)
        else:
            copied[k] = v
    return copied


def _encoded_json_len(obj: dict[str, Any]) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _trim_utf8_bytes(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _append_step(
    ring: deque[dict[str, Any]],
    *,
    t_ms: int,
    clean_action: str,
    clean_detail: str,
    ok: bool,
    duration_ms: int | None,
) -> None:
    if ring:
        prev = ring[-1]
        if (
            prev.get("action") == clean_action
            and prev.get("detail", "") == clean_detail
            and prev.get("ok", True) is ok
        ):
            prev["count"] = int(prev.get("count", 1)) + 1
            prev["t_ms"] = t_ms
            if duration_ms is not None:
                prev["ms"] = max(0, int(duration_ms))
            return
    entry: dict[str, Any] = {
        "t_ms": t_ms,
        "action": clean_action,
    }
    if clean_detail:
        entry["detail"] = clean_detail
    if not ok:
        entry["ok"] = False
    if duration_ms is not None:
        entry["ms"] = max(0, int(duration_ms))
    ring.append(entry)


def _evict_oldest_items(out: dict[str, Any], key: str, cap: int) -> None:
    """Drop the oldest ``out[key]`` items until ``out`` fits ``cap`` (drop the key if one item does not fit)."""
    if _encoded_json_len(out) <= cap:
        return
    items = list(out[key])
    if not items:
        out.pop(key, None)
        return
    if _encoded_json_len({**out, key: items[-1:]}) > cap:
        out.pop(key, None)
        return
    lo, hi = 1, len(items) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if _encoded_json_len({**out, key: items[mid:]}) <= cap:
            hi = mid
        else:
            lo = mid + 1
    out[key] = items[lo:]


class DiagnosticRecorder:
    """Bounded, OSS-safe breadcrumb recorder for host/session boundaries and stage transitions."""

    def __init__(self, *, max_steps: int = MAX_DIAGNOSTIC_STEPS) -> None:
        self.max_steps = max(1, int(max_steps))
        self._t0 = time.monotonic()
        self._steps: deque[dict[str, Any]] = deque(maxlen=self.max_steps)
        self._milestones: deque[dict[str, Any]] = deque(maxlen=MAX_DIAGNOSTIC_MILESTONES)
        self._ui_probes: deque[dict[str, Any]] = deque(maxlen=MAX_DIAGNOSTIC_UI_PROBES)
        self._local_steps: deque[dict[str, Any]] = deque(maxlen=LOCAL_DIAGNOSTIC_STEPS)
        self._local_milestones: deque[dict[str, Any]] = deque(maxlen=LOCAL_DIAGNOSTIC_MILESTONES)
        self._local_ui_probes: deque[dict[str, Any]] = deque(maxlen=LOCAL_DIAGNOSTIC_UI_PROBES)
        self._total_steps: int = 0
        self.last_stage: str = ""
        self._stage_frozen: bool = False
        self.url_host_path: str = ""
        self.exc_type: str = ""
        self.error_code: str = ""

    def freeze_stage(self) -> None:
        """Prevent subsequent `set_stage` calls from overwriting `last_stage` (e.g. during error teardown)."""
        self._stage_frozen = True

    def set_stage(self, stage: str) -> None:
        if self._stage_frozen:
            return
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

    def record_milestone(self, action: str, *, detail: str = "") -> None:
        """Record a durable redacted provider milestone and mirror it into the chronological step ring."""
        t_ms = max(0, round((time.monotonic() - self._t0) * 1000))
        clean_action = redact_text(action, max_len=64) or "milestone"
        clean_detail = redact_text(detail, max_len=160) if detail else ""
        entry = {"t_ms": t_ms, "action": clean_action, "detail": clean_detail}
        self._milestones.append(entry)
        self._local_milestones.append(dict(entry))
        self.record(action, detail=detail)

    def add_ui_probe(self, label: str, summary: Mapping[str, Any], *, captured_at: float | None = None) -> None:
        """Record a bounded UI probe summary (retaining 4 for upload, 16 for host-local bundles).

        ``captured_at`` is the ``time.monotonic()`` reading when the screen was sampled, for probes that
        are committed later than they were captured; it defaults to now.
        """
        clean_label = redact_text(label, max_len=40) or "probe"
        at = time.monotonic() if captured_at is None else float(captured_at)
        entry: dict[str, Any] = {"at": clean_label, "t_ms": max(0, round((at - self._t0) * 1000))}
        for k, v in summary.items():
            if k in ("at", "t_ms"):
                continue
            if k == "focus" and isinstance(v, str):
                entry[k] = redact_text(v, max_len=120)
            elif isinstance(v, dict):
                entry[k] = dict(v)
            elif isinstance(v, list):
                entry[k] = list(v)
            else:
                entry[k] = v
        self._ui_probes.append(entry)
        self._local_ui_probes.append(_copy_probe(entry))

    def record(
        self,
        action: str,
        *,
        detail: str = "",
        ok: bool = True,
        duration_ms: int | None = None,
        url: str = "",
    ) -> None:
        self._total_steps += 1
        if url:
            self.set_url(url)
        t_ms = max(0, round((time.monotonic() - self._t0) * 1000))
        clean_action = redact_text(action, max_len=64) or "step"
        clean_detail = redact_text(detail, max_len=160) if detail else ""
        _append_step(
            self._steps,
            t_ms=t_ms,
            clean_action=clean_action,
            clean_detail=clean_detail,
            ok=ok,
            duration_ms=duration_ms,
        )
        _append_step(
            self._local_steps,
            t_ms=t_ms,
            clean_action=clean_action,
            clean_detail=clean_detail,
            ok=ok,
            duration_ms=duration_ms,
        )

    def last_step_summary(self) -> str:
        if not self._steps:
            return ""
        last = self._steps[-1]
        action = str(last.get("action") or "")
        detail = str(last.get("detail") or "")
        text = f"{action}: {detail}" if detail else action
        return redact_text(text, max_len=MAX_REPORT_FIELD_CHARS)

    def _serialize_rings(
        self,
        *,
        steps: deque[dict[str, Any]],
        milestones: deque[dict[str, Any]],
        ui_probes: deque[dict[str, Any]],
        include_steps: bool,
        max_bytes: int,
        scope: str | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if scope is not None:
            out["scope"] = scope
        if self.last_stage:
            out["last_stage"] = self.last_stage
        if self.url_host_path:
            out["url_host_path"] = self.url_host_path
        if self.exc_type:
            out["exc_type"] = self.exc_type
        if self.error_code:
            out["error_code"] = self.error_code
        if self._total_steps > 0:
            out["steps_count"] = self._total_steps
        if include_steps and milestones:
            out["milestones"] = [dict(m) for m in milestones]
        if include_steps and ui_probes:
            out["ui_probes"] = [_copy_probe(p) for p in ui_probes]
        if include_steps and steps:
            out["steps"] = [dict(s) for s in steps]

        cap = max(64, int(max_bytes))
        if _encoded_json_len(out) <= cap:
            return out

        out["truncated"] = True

        # 1. Drop oldest steps first.
        if "steps" in out:
            _evict_oldest_items(out, "steps", cap)
        if _encoded_json_len(out) <= cap:
            return out

        # 2. Strip notices -> controls -> ids from OLDER probes first (preserving newest probe's fields).
        if "ui_probes" in out and len(out["ui_probes"]) > 1:
            for probe in out["ui_probes"][:-1]:
                for field in ("notices", "controls", "ids"):
                    if field in probe:
                        probe.pop(field, None)
                        if _encoded_json_len(out) <= cap:
                            return out

        # 3. Drop oldest milestones.
        if "milestones" in out:
            _evict_oldest_items(out, "milestones", cap)
        if _encoded_json_len(out) <= cap:
            return out

        # 4. Drop older probes before touching the newest probe's fields.
        if "ui_probes" in out:
            probes = out["ui_probes"]
            while len(probes) > 1 and _encoded_json_len(out) > cap:
                probes.pop(0)
            if _encoded_json_len(out) <= cap:
                return out

        # 5. Strip notices -> controls -> ids from the newest probe.
        if "ui_probes" in out and out["ui_probes"]:
            newest = out["ui_probes"][-1]
            for field in ("notices", "controls", "ids"):
                if field in newest:
                    newest.pop(field, None)
                    if _encoded_json_len(out) <= cap:
                        return out

        # 6. Existing string trims.
        for key in ("error_code", "url_host_path", "exc_type", "last_stage"):
            val = out.get(key)
            if isinstance(val, str) and len(val) > 32:
                out[key] = redact_text(val, max_len=32)
            if _encoded_json_len(out) <= cap:
                return out

        # 7. Trim remaining non-core fields of the newest probe (preserving at + fp + t_ms).
        if "ui_probes" in out and out["ui_probes"]:
            newest = out["ui_probes"][-1]
            for extra_key in [k for k in list(newest.keys()) if k not in ("at", "fp", "t_ms")]:
                newest.pop(extra_key, None)
                if _encoded_json_len(out) <= cap:
                    return out

        for key in ("url_host_path", "steps_count"):
            if key in out:
                out.pop(key, None)
                if _encoded_json_len(out) <= cap:
                    return out

        # 8. Final fallback for multi-byte Unicode / tight caps: drop ui_probes, then trim strings by UTF-8 byte length.
        if _encoded_json_len(out) > cap and "ui_probes" in out:
            out.pop("ui_probes", None)
        for byte_limit in (32, 16, 8, 4, 0):
            if _encoded_json_len(out) <= cap:
                break
            for key in ("error_code", "url_host_path", "exc_type", "last_stage"):
                val = out.get(key)
                if isinstance(val, str):
                    trimmed = _trim_utf8_bytes(val, byte_limit)
                    if trimmed:
                        out[key] = trimmed
                    else:
                        out.pop(key, None)
                    if _encoded_json_len(out) <= cap:
                        break
        return out

    def to_dict(self, *, include_steps: bool = True, max_bytes: int = MAX_DIAGNOSTIC_BYTES) -> dict[str, Any]:
        return self._serialize_rings(
            steps=self._steps,
            milestones=self._milestones,
            ui_probes=self._ui_probes,
            include_steps=include_steps,
            max_bytes=max_bytes,
        )

    def to_local_dict(self, *, max_bytes: int = LOCAL_DIAGNOSTIC_BYTES) -> dict[str, Any]:
        """Serialize the wider host-local rings for `--debug-dir` `diagnostics.json`."""
        return self._serialize_rings(
            steps=self._local_steps,
            milestones=self._local_milestones,
            ui_probes=self._local_ui_probes,
            include_steps=True,
            max_bytes=max_bytes,
            scope="local",
        )


def redact_multiline_snapshot(text: str, *, max_lines: int = 500, max_line_len: int = 200) -> str:
    """Line-by-line redaction for host-local debug snapshots (strips secrets/URLs/IBANs/IDs, not names or amounts)."""
    lines = (text or "").splitlines()[:max_lines]
    out: list[str] = []
    for line in lines:
        leading = len(line) - len(line.lstrip(" "))
        indent = " " * min(leading, 32)
        body = redact_text(line.strip(), max_len=max_line_len)
        if body:
            out.append(f"{indent}{body}")
    return "\n".join(out) + ("\n" if out else "")


def _sanitize_probe_filename(label: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(label or "").strip()).strip("._-")[:48] or "probe"
    return f"ui-probe-{safe}.txt"


def write_debug_bundle(
    debug_dir: Path,
    *,
    diagnostics: dict[str, Any],
    dom_snapshot: str | None = None,
    ui_snapshot: str | None = None,
    extra_snapshots: Mapping[str, str] | None = None,
    extra_artifacts: Mapping[str, str] | None = None,
) -> Path:
    """Write host-local debug evidence (`diagnostics.json` + optional snapshots/artifacts) with 0o700/0o600 perms.

    The local bundle is host-local evidence only: snapshot files may still contain free-text names
    and amounts and must never be uploaded. Stale snapshot and allowlisted artifact files from
    earlier runs are deleted before writing.
    """
    target_dir = Path(debug_dir)
    if target_dir.is_symlink():
        raise ValueError(f"Refusing to write debug bundle to symlink directory: {target_dir}")
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)

    extra_files: dict[str, str] = {}
    if extra_snapshots:
        for label, snap_text in extra_snapshots.items():
            fname = _sanitize_probe_filename(label)
            extra_files[fname] = snap_text

    artifact_files: dict[str, str] = {}
    if extra_artifacts:
        for raw_name, content in extra_artifacts.items():
            if raw_name in ALLOWED_DEBUG_ARTIFACT_NAMES and isinstance(content, str):
                artifact_files[raw_name] = content

    keep_names: set[str] = set(extra_files.keys()) | set(artifact_files.keys())
    if dom_snapshot is not None:
        keep_names.add("dom-snapshot.txt")
    if ui_snapshot is not None:
        keep_names.add("ui-snapshot.txt")

    for stale_name in ("dom-snapshot.txt", "ui-snapshot.txt", *sorted(ALLOWED_DEBUG_ARTIFACT_NAMES)):
        if stale_name not in keep_names:
            p = target_dir / stale_name
            if p.is_symlink() or p.is_file():
                p.unlink(missing_ok=True)
    for stale_probe in target_dir.glob("ui-probe-*.txt"):
        if stale_probe.name not in keep_names:
            if stale_probe.is_symlink() or stale_probe.is_file():
                stale_probe.unlink(missing_ok=True)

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
    for fname, snap_text in extra_files.items():
        write_private_text_atomic(
            target_dir / fname,
            redact_multiline_snapshot(snap_text),
        )
    for fname, content in artifact_files.items():
        if fname.endswith(".txt"):
            write_private_text_atomic(
                target_dir / fname,
                redact_multiline_snapshot(content, max_lines=400),
            )
        else:
            write_private_text_atomic(
                target_dir / fname,
                content,
            )
    return target_dir
