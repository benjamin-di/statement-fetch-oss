"""Atomic `0600` isolated staging, portable manifest I/O, and filename sanitization."""
from __future__ import annotations

import errno
import hashlib
import importlib.metadata
import json
import logging
import math
import os
import re
import secrets
import tempfile
from collections.abc import Awaitable, Callable, Iterable, Mapping
from copy import copy, deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal, NamedTuple, Protocol

from ._contracts import (
    API_VERSION,
    MANIFEST_SCHEMA_VERSION,
    Artifact,
    ConfirmationOutcome,
    ProviderSpec,
    ValidationResult,
    ValidatorFn,
)
from ._receipts import (
    RESERVED_RECEIPT_NAMES,
    RESERVED_RECEIPT_PREFIXES,
    load_receipts_for_reuse,
    merge_receipts,
    preflight_receipts,
)


class _ConfirmationHandler(Protocol):
    async def __call__(
        self,
        artifact_id: str,
        reason: str,
        check_cleared: Callable[[], Awaitable[bool]],
        *,
        timeout_s: float | None = None,
        key: str = "",
    ) -> ConfirmationOutcome: ...

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}$")
_RESERVED_STAGE_NAMES = frozenset({"manifest.json"}) | RESERVED_RECEIPT_NAMES
_EXHAUSTED_SKIP_EXACT = frozenset({"empty"})
_EXHAUSTED_SKIP_PREFIXES = (
    "already_held:",
    "empty:",
    "existing:",
    "filtered_out:",
)
_CANONICAL_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_CANONICAL_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_CANONICAL_QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$")
_PRODUCT_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_ISO_4217_RE = re.compile(r"^[A-Z]{3}$")
_MASK_RE = re.compile(r"^\d{4,6}$")
_CATEGORY_FALLBACK_TITLES: dict[str, str] = {
    "statement": "Statement",
    "data_export": "Transactions export",
    "tax": "Tax document",
    "holdings": "Holdings",
    "advice": "Advice",
    "other": "Document",
}
_log = logging.getLogger("statement-fetch.staging")


class _ArtifactFacts(NamedTuple):
    title: str
    doc_type: str
    category: str
    scope: Literal["", "account", "multi", "one"]
    account_ref: str
    mask: str
    product: str
    currency: str
    facts_missing: tuple[str, ...]


def _normalize_scope(raw: str) -> Literal["", "account", "multi", "one"]:
    val = str(raw or "").strip().lower()
    if val == "account":
        return "account"
    if val == "multi":
        return "multi"
    if val == "one":
        return "one"
    return ""


def _normalize_mask(raw: str) -> str:
    """Normalize an optional last-4/6 account or card suffix to digits-only, or '' if invalid."""
    text = str(raw or "").strip()
    if _MASK_RE.fullmatch(text):
        return text
    return ""


def _normalize_currency(raw: str) -> str:
    """Normalize currency to uppercase ISO-4217, returning '' for 'ALL' or invalid tokens."""
    code = str(raw or "").strip().upper()
    if not code or code == "ALL" or not _ISO_4217_RE.fullmatch(code):
        return ""
    return code


def _normalize_product_slug(raw: str) -> str:
    """Normalize a product/hub value to a slug matching `^[a-z][a-z0-9-]{0,31}$`, or '' if invalid."""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"[^a-z0-9-]+", "", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    if not _PRODUCT_SLUG_RE.fullmatch(text):
        return ""
    return text


def _resolve_artifact_facts(
    *,
    art_spec: Any,
    period: str,
    meta: Mapping[str, str],
    scope: str = "",
    currency: str = "",
) -> _ArtifactFacts:
    """Derive per-file runtime manifest facts (`title`, `doc_type`, `category`, `scope`, `account_ref`, `mask`, `product`, `currency`, `facts_missing`)."""
    category = str(getattr(art_spec, "category", "") or "").strip() if art_spec is not None else ""
    meta_doc_type = str(meta.get("doc_type") or "").strip()
    doc_type = meta_doc_type or category
    eff_scope = _normalize_scope(scope or str(meta.get("scope") or ""))
    eff_currency = _normalize_currency(currency or str(meta.get("currency") or ""))
    raw_title = str(meta.get("title") or "").strip()
    if raw_title:
        title = raw_title
    else:
        spec_title = str(getattr(art_spec, "title", "") or "").strip() if art_spec is not None else ""
        base_title = spec_title or (_CATEGORY_FALLBACK_TITLES.get(category, "Document") if art_spec is not None else "")
        readable_period = str(period or "").strip().replace("_to_", " to ")
        if base_title and readable_period:
            title = f"{base_title} ({readable_period})"
        else:
            title = base_title
    account_ref = ""
    for ref_key in ("account_ref", "account_number", "iban", "feed_account", "account"):
        val = str(meta.get(ref_key) or "").strip()
        if val:
            account_ref = val
            break
    mask = _normalize_mask(str(meta.get("mask") or ""))
    product = ""
    for prod_key in ("product", "hub"):
        norm = _normalize_product_slug(str(meta.get(prod_key) or ""))
        if norm:
            product = norm
            break
    missing: list[str] = []
    if art_spec is not None:
        if not title:
            missing.append("title")
        if eff_scope == "one" and not account_ref and not mask and not product:
            missing.append("account_ref")
    return _ArtifactFacts(
        title=title,
        doc_type=doc_type,
        category=category,
        scope=eff_scope,
        account_ref=account_ref,
        mask=mask,
        product=product,
        currency=eff_currency,
        facts_missing=tuple(missing),
    )


def _check_authoritative_period(period: str, val: ValidationResult) -> str:
    """Verify authoritative `statement_to`/`statement_from` against canonical `period` tags.

    Returns an empty string when matching or inapplicable, or a `period_mismatch:...` error string.
    Observed transaction dates (`date_from`/`date_to`) are intentionally never checked here.
    """
    if not val.valid:
        return ""
    auth_raw = (val.statement_to or val.statement_from or "").strip()
    if not auth_raw or not _CANONICAL_ISO_DATE_RE.fullmatch(auth_raw):
        return ""
    p = (period or "").strip()
    if _CANONICAL_MONTH_RE.fullmatch(p):
        if auth_raw[:7] != p:
            return f"period_mismatch:{p}:got_{auth_raw}"
        return ""
    m_q = _CANONICAL_QUARTER_RE.fullmatch(p)
    if m_q:
        expected_ym = f"{int(m_q.group(1)):04d}-{int(m_q.group(2)) * 3:02d}"
        if auth_raw[:7] != expected_ym:
            return f"period_mismatch:{p}:got_{auth_raw}"
        return ""
    if _CANONICAL_ISO_DATE_RE.fullmatch(p):
        if auth_raw != p:
            return f"period_mismatch:{p}:got_{auth_raw}"
        return ""
    return ""


def _normalize_existing_key(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    return Path(raw).name.lower()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def open_private_exclusive(path: Path) -> BinaryIO:
    """Create and open a new file atomically with `0o600` permissions from birth (no umask exposure window)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def write_private_text_atomic(dest: Path, text: str) -> None:
    """Atomically write UTF-8 text to `dest` via an exclusive `0o600` temp file."""
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.part"
    try:
        with open_private_exclusive(tmp) as wf:
            wf.write(text.encode("utf-8"))
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def publish_exclusive_file(tmp: Path, dest: Path) -> None:
    """Publish `tmp` to `dest` without overwriting an existing `dest`.

    Uses `os.link(tmp, dest)` + unlink on POSIX filesystems that support hardlinks,
    falling back to `O_CREAT|O_EXCL` copy (at `0o600`) on filesystems without hardlink
    support (e.g. exFAT, SMB, FUSE). Raises `FileExistsError` if `dest` already exists.
    """
    try:
        os.link(tmp, dest)
        tmp.unlink(missing_ok=True)
        return
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTSUP, errno.EACCES):
            raise
    # Fallback for filesystems without hardlink support: exclusive create + stream copy.
    try:
        with tmp.open("rb") as rf, open_private_exclusive(dest) as wf:
            while True:
                chunk = rf.read(65536)
                if not chunk:
                    break
                wf.write(chunk)
    except FileExistsError:
        raise
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    tmp.unlink(missing_ok=True)


def sanitize_filename(name: str) -> str:
    """Normalize a filename into a portable ASCII basename while preserving its extension."""
    base = Path(name).name
    if not base or base in (".", ".."):
        raise ValueError(f"Unsafe staged filename: {name!r}")
    base_low = base.lower()
    if (
        base_low in _RESERVED_STAGE_NAMES
        or base_low.startswith(".manifest")
        or base_low.startswith(RESERVED_RECEIPT_PREFIXES)
    ):
        raise ValueError(f"Reserved staged filename: {name!r}")
    p = Path(base)
    raw_stem = p.stem if p.suffix else base
    raw_ext = p.suffix.lower() if p.suffix else ""
    clean_ext = re.sub(r"[^a-z0-9]", "", raw_ext.lstrip("."))
    ext = f".{clean_ext[:16]}" if clean_ext else ""
    clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_stem).strip("._-")
    if not clean_stem:
        digest = hashlib.sha256(base.encode("utf-8", errors="replace")).hexdigest()[:10]
        clean_stem = f"artifact-{digest}"
    max_stem = 180 - len(ext)
    candidate = f"{clean_stem[:max_stem]}{ext}"
    cand_low = candidate.lower()
    if (
        cand_low in _RESERVED_STAGE_NAMES
        or cand_low.startswith(".manifest")
        or cand_low.startswith(RESERVED_RECEIPT_PREFIXES)
    ):
        raise ValueError(f"Reserved staged filename: {name!r}")
    if not _SAFE_FILENAME_RE.fullmatch(candidate):
        raise ValueError(f"Unsafe staged filename: {name!r}")
    return candidate


_OBS_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_OBS_MASKED_REF_RE = re.compile(r"^\*{2,8}\d{4}$")
_OBS_SHORT_MASK_RE = re.compile(r"^\d{4,6}$")
_OBS_ACCOUNT_LIKE_RE = re.compile(r"^(?:[A-Za-z]{2}\d[\d\s\-]*|\d[\d\s\-/]*)$")
_OBS_CCY_LIST_RE = re.compile(r"^[a-z]{3}(?:-[a-z]{3}){0,5}$")
_OBS_PLACEHOLDER_REFS: frozenset[str] = frozenset(
    {"investor", "brokerage", "all", "default", "primary", "personal"}
)
_OBS_OWNER_HINTS: frozenset[str] = frozenset(
    {"self", "joint", "primary", "secondary", "company", "other"}
)
_OBS_ACCOUNT_KINDS: frozenset[str] = frozenset(
    {
        "account",
        "current",
        "savings",
        "card",
        "credit",
        "loan",
        "mortgage",
        "term_deposit",
        "depot",
        "investment",
        "brokerage",
        "portfolio",
        "fund",
        "master",
        "postbox",
        "personal",
        "crypto",
        "commodities",
        "stocks",
        "other",
    }
)
_OBS_ACCOUNT_KIND_ALIASES: dict[str, str] = {
    "current_account": "current",
    "checking": "current",
    "savings_account": "savings",
    "credit_card": "card",
    "credit-card": "card",
    "card-movements": "card",
    "term-deposit": "term_deposit",
    "invest": "investment",
    "general_investment": "investment",
    "extracto": "current",
    "aviso": "account",
}
_OBS_UNRECOGNIZED_CATEGORIES: frozenset[str] = frozenset(
    {
        "other",
        "unknown",
        "notice",
        "advice",
        "tax",
        "statement",
        "holdings",
        "card",
        "loan",
        "deposit",
        "investment",
        "postbox_other",
    }
)


def _redact_account_ref(raw: str) -> str:
    """Redact an account ref for ``observed`` so full numbers, balances, or names never leak."""
    clean = str(raw or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if low in _OBS_PLACEHOLDER_REFS:
        return low
    if _OBS_CCY_LIST_RE.fullmatch(clean):
        return clean
    if _OBS_MASKED_REF_RE.fullmatch(clean) or _OBS_SHORT_MASK_RE.fullmatch(clean):
        return clean
    if _OBS_ACCOUNT_LIKE_RE.fullmatch(clean):
        digits = re.sub(r"\D+", "", clean)
        if len(digits) >= 7:
            return f"****{digits[-4:]}"
        if len(digits) >= 4:
            return digits
    return ""


def _opaque_item_key(raw: str) -> str:
    """Return a deterministic opaque hash key for an observed portal item (never raw titles/URLs)."""
    clean = str(raw or "").strip()
    if not clean:
        return ""
    return "k:" + hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]


def _normalize_account_kind(raw: str) -> str:
    """Map an account kind to a closed non-identifying vocabulary (fallback ``'account'``)."""
    clean = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if not clean:
        return ""
    mapped = _OBS_ACCOUNT_KIND_ALIASES.get(clean, clean)
    if mapped in _OBS_ACCOUNT_KINDS:
        return mapped
    return "account"


def _normalize_unrecognized_category(raw: str) -> str:
    """Map an unrecognized category to a closed vocabulary or deterministic opaque hash."""
    clean = str(raw or "").strip().lower()
    if not clean:
        return "other"
    if clean in _OBS_UNRECOGNIZED_CATEGORIES:
        return clean
    return "cat:" + hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]


def _normalize_owner_hint(raw: str) -> str:
    clean = str(raw or "").strip().lower()
    return clean if clean in _OBS_OWNER_HINTS else ""


def _normalize_obs_currency(raw: str) -> str:
    clean = str(raw or "").strip().upper()
    if clean == "ALL":
        return ""
    return clean if _OBS_CURRENCY_RE.fullmatch(clean) else ""


def _normalize_obs_period(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    if ".." in clean:
        parts = clean.split("..")
        if len(parts) != 2:
            return ""
        try:
            s_dt = date.fromisoformat(parts[0])
            e_dt = date.fromisoformat(parts[1])
        except ValueError:
            return ""
        if not (1900 <= s_dt.year <= 2099 and 1900 <= e_dt.year <= 2099 and s_dt <= e_dt):
            return ""
        return f"{s_dt.isoformat()}..{e_dt.isoformat()}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean):
        try:
            dt = date.fromisoformat(clean)
        except ValueError:
            return ""
        return dt.isoformat() if 1900 <= dt.year <= 2099 else ""
    if re.fullmatch(r"\d{4}-\d{2}", clean):
        yr, mo = int(clean[:4]), int(clean[5:7])
        return clean if (1900 <= yr <= 2099 and 1 <= mo <= 12) else ""
    if re.fullmatch(r"\d{4}-Q[1-4]", clean):
        yr = int(clean[:4])
        return clean if 1900 <= yr <= 2099 else ""
    if re.fullmatch(r"\d{4}", clean):
        yr = int(clean)
        return clean if 1900 <= yr <= 2099 else ""
    return ""


class Stage:
    """Isolated per-run staging directory producing a portable, atomic `manifest.json`."""

    def __init__(
        self,
        provider_id: str,
        stage_dir: Path | None = None,
        *,
        spec: ProviderSpec | None = None,
        skip_existing: bool = False,
        existing_keys: Iterable[str] = (),
    ) -> None:
        self.provider_id = provider_id
        self.spec = spec
        self._skip_existing = bool(skip_existing)
        self._existing_keys: set[str] = set()
        self.add_existing_keys(existing_keys)
        self.owns_dir = stage_dir is None
        self._persistent = not self.owns_dir
        if stage_dir is None:
            raw = Path(tempfile.mkdtemp(prefix=f"sf-{provider_id}-"))
            os.chmod(raw, 0o700)
            self.root = raw.resolve()
        else:
            if stage_dir.is_symlink():
                raise ValueError(f"Refusing to use symlink stage directory: {stage_dir}")
            stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(stage_dir, 0o700)
            self.root = stage_dir.resolve()
        self._preserve_receipt = False
        self._previous_downloads: dict[str, dict[str, Any]] | None = None
        self._artifacts: list[Artifact] = []
        self._skipped: list[dict[str, str]] = []
        self._errors: list[str] = []
        self._errored_artifacts: set[str] = set()
        self._has_global_error: bool = False
        self._coverage: dict[str, dict[str, Any]] = {}
        self._unexhausted_skips: dict[str, str] = {}
        self._status: Literal["ok", "empty", "partial", "error"] | None = None
        self._diagnostics: Any = None
        self._timings_s: dict[str, float] = {}
        self._confirmations: list[dict[str, Any]] = []
        self._confirmation_handler: _ConfirmationHandler | None = None
        self._warnings: list[str] = []
        self._observed_accounts: dict[tuple[str, str, str], dict[str, str]] = {}
        self._observed_items: dict[str, list[dict[str, str]]] = {}
        self._observed_item_keys: dict[str, set[tuple[str, str, str]]] = {}
        self._observed_artifact_complete: dict[str, bool] = {}
        self._observed_unrecognized: dict[str, int] = {}
        self._observed_complete: bool = True
        self._has_inventory_observed: bool = False

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(self._warnings)

    def _record_missing_facts(self, artifact_id: str, facts_missing: tuple[str, ...]) -> None:
        if not facts_missing:
            return
        joined = ",".join(facts_missing)
        warning = f"facts_missing:{artifact_id}:{joined}"
        if warning not in self._warnings:
            self._warnings.append(warning)
        self.note("facts_missing", f"{artifact_id}: {joined}")
        _log.warning("Staged %s/%s missing facts: %s", self.provider_id, artifact_id, joined)

    def _sync_missing_facts_warnings(
        self,
        artifact_id: str,
        old_missing: tuple[str, ...],
        new_missing: tuple[str, ...],
    ) -> None:
        if old_missing and old_missing != new_missing:
            old_warning = f"facts_missing:{artifact_id}:{','.join(old_missing)}"
            still_present = any(
                a.artifact_id == artifact_id and a.facts_missing == old_missing
                for a in self._artifacts
            )
            if not still_present and old_warning in self._warnings:
                self._warnings.remove(old_warning)
        if new_missing and new_missing != old_missing:
            self._record_missing_facts(artifact_id, new_missing)

    def add_timing(self, key: str, seconds: float) -> None:
        """Accumulate a finite non-negative provider timing metric (e.g. `dl.<artifact_id>`)."""
        clean = str(key or "").strip()
        if not clean:
            return
        try:
            val = float(seconds)
        except (TypeError, ValueError):
            return
        if not (val >= 0.0 and val < float("inf")):
            return
        self._timings_s[clean] = round(self._timings_s.get(clean, 0.0) + val, 3)

    @property
    def timings_s(self) -> dict[str, float]:
        return dict(self._timings_s)

    def attach_diagnostics(self, recorder: Any) -> None:
        """Attach an optional `DiagnosticRecorder` to capture provider `stage.note(...)` milestones."""
        self._diagnostics = recorder

    def attach_confirmation_handler(self, handler: _ConfirmationHandler | None) -> None:
        """Attach the runner-managed mid-run confirmation hand-back handler."""
        self._confirmation_handler = handler

    @property
    def confirmations(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(c) for c in self._confirmations)

    def observe_account(
        self,
        ref: str,
        *,
        kind: str = "",
        currency: str = "",
        owner_hint: str = "",
    ) -> None:
        """Record a privacy-safe portal account/hub seen during this run for ``observed.accounts``."""
        redacted_ref = _redact_account_ref(ref)
        norm_kind = _normalize_account_kind(kind)
        norm_ccy = _normalize_obs_currency(currency)
        norm_owner = _normalize_owner_hint(owner_hint)
        if not redacted_ref and not norm_kind:
            return
        dedupe_key = (redacted_ref, norm_kind, norm_ccy)
        entry = self._observed_accounts.get(dedupe_key)
        if entry is None:
            entry = {}
            if redacted_ref:
                entry["ref"] = redacted_ref
            if norm_kind:
                entry["kind"] = norm_kind
            if norm_ccy:
                entry["currency"] = norm_ccy
            if norm_owner:
                entry["owner_hint"] = norm_owner
            self._observed_accounts[dedupe_key] = entry
        elif norm_owner and not entry.get("owner_hint"):
            entry["owner_hint"] = norm_owner
        self._has_inventory_observed = True

    def observe_item(
        self,
        artifact_id: str,
        *,
        key: str,
        period: str = "",
        account_ref: str = "",
    ) -> None:
        """Record a listed portal document/period for ``observed.artifacts[artifact_id].items``."""
        clean_art = str(artifact_id or "").strip()
        if not clean_art:
            return
        if self.spec is not None and clean_art not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {clean_art!r} for provider {self.spec.id!r}")
        opaque_key = _opaque_item_key(key)
        norm_period = _normalize_obs_period(period)
        redacted_ref = _redact_account_ref(account_ref)
        if not opaque_key and not norm_period:
            return
        seen = self._observed_item_keys.setdefault(clean_art, set())
        dedupe = (opaque_key, norm_period, redacted_ref)
        if dedupe in seen:
            return
        seen.add(dedupe)
        item: dict[str, str] = {}
        if opaque_key:
            item["key"] = opaque_key
        if norm_period:
            item["period"] = norm_period
        if redacted_ref:
            item["account_ref"] = redacted_ref
        self._observed_items.setdefault(clean_art, []).append(item)
        self._observed_artifact_complete.setdefault(clean_art, True)
        self._has_inventory_observed = True

    def observe_artifact_complete(self, artifact_id: str, complete: bool) -> None:
        """Record whether the portal scan for ``artifact_id`` completed without truncation."""
        clean_art = str(artifact_id or "").strip()
        if not clean_art:
            return
        if self.spec is not None and clean_art not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {clean_art!r} for provider {self.spec.id!r}")
        prev = self._observed_artifact_complete.get(clean_art, True)
        self._observed_artifact_complete[clean_art] = prev and bool(complete)
        if not complete:
            self._observed_complete = False
        self._has_inventory_observed = True

    def observe_unrecognized(self, category: str, count: int = 1) -> None:
        """Record counts of unrecognized portal items under a redacted category slug."""
        try:
            n = int(count)
        except (TypeError, ValueError):
            return
        if n <= 0:
            return
        cat = _normalize_unrecognized_category(category)
        self._observed_unrecognized[cat] = self._observed_unrecognized.get(cat, 0) + n
        self._has_inventory_observed = True

    def mark_observed_incomplete(self) -> None:
        """Mark the run's observed portal inventory as incomplete (truncated/errored/budget-stopped)."""
        self._observed_complete = False
        self._has_inventory_observed = True

    def record_confirmation(
        self,
        artifact_id: str,
        reason: str,
        outcome: ConfirmationOutcome,
        waited_s: float = 0.0,
    ) -> None:
        """Record a mid-run confirmation hand-back observation for ``observed.confirmations``."""
        if self.spec is not None and artifact_id not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        if outcome not in ("cleared", "timed_out", "unsupported", "not_requested"):
            raise ValueError(f"Invalid confirmation outcome: {outcome!r}")
        try:
            val = float(waited_s)
        except (TypeError, ValueError):
            val = 0.0
        if not math.isfinite(val) or val < 0.0:
            val = 0.0
        self._confirmations.append({
            "artifact": str(artifact_id),
            "reason": str(reason),
            "outcome": outcome,
            "waited_s": round(val, 3),
        })

    async def wait_for_confirmation(
        self,
        artifact_id: str,
        reason: str,
        check_cleared: Callable[[], Awaitable[bool]],
        *,
        timeout_s: float | None = None,
        key: str = "",
    ) -> ConfirmationOutcome:
        """Request a mid-run human confirmation hand-back when opted in and supported by the session.

        Returns ``"not_requested"`` when the caller did not opt in to confirmation
        hand-back, ``"unsupported"`` when no handler/waiter or window reopen is
        available, ``"cleared"`` when the prompt clears, or ``"timed_out"`` when
        the shared budget expires or a previously cleared prompt reappears.
        """
        if self.spec is not None and artifact_id not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        if self._confirmation_handler is None:
            self.record_confirmation(artifact_id, reason, "unsupported", 0.0)
            return "unsupported"
        return await self._confirmation_handler(
            artifact_id,
            reason,
            check_cleared,
            timeout_s=timeout_s,
            key=key,
        )

    def note(self, step: str, detail: str = "") -> None:
        """Record an optional redacted diagnostic milestone when a recorder is attached."""
        rec = self._diagnostics
        if rec is None:
            return
        if hasattr(rec, "record_milestone"):
            rec.record_milestone(step, detail=detail)
        elif hasattr(rec, "record"):
            rec.record(step, detail=detail)

    def add_existing_keys(self, keys: Iterable[str]) -> None:
        """Register known-existing artifact basenames for fetch-time skipping."""
        for key in keys:
            norm = _normalize_existing_key(key)
            if norm:
                self._existing_keys.add(norm)

    def is_known_existing(self, filename: str) -> bool:
        """Return True when `filename`'s basename matches a known-existing key (case-insensitive)."""
        if not self._existing_keys:
            return False
        norm = _normalize_existing_key(filename)
        if not norm:
            return False
        if norm in self._existing_keys:
            return True
        try:
            safe = sanitize_filename(filename).lower()
        except ValueError:
            return False
        return safe in self._existing_keys

    def skip_known_existing(self, artifact_id: str, filename: str) -> bool:
        """Record an exhausted `already_held:<basename>` skip and return True if `filename` is known existing."""
        if not self.is_known_existing(filename):
            return False
        self.skip(artifact_id, f"already_held:{Path(filename).name}", exhausted=True)
        return True

    @property
    def artifacts(self) -> tuple[Artifact, ...]:
        return tuple(self._artifacts)

    @property
    def skipped(self) -> tuple[dict[str, str], ...]:
        return tuple(self._skipped)

    @property
    def errors(self) -> tuple[str, ...]:
        return tuple(self._errors)

    @property
    def coverage(self) -> dict[str, dict[str, Any]]:
        return deepcopy(self._coverage)

    def _validate_download(
        self, path: Path, size: int, validator: ValidatorFn | None, artifact_id: str,
    ) -> ValidationResult:
        if path.suffix.lower() == ".pdf":
            # Custom validators can add source checks but cannot bypass structural parsing.
            from ._validators import validate_pdf

            result = validate_pdf(path)
            if result.valid and not result.restricted and validator not in (None, validate_pdf):
                assert validator is not None
                result = validator(path)
        else:
            result = validator(path) if validator is not None else ValidationResult(valid=size > 0)
        if result.restricted:
            warning = f"pdf_restricted:{artifact_id}"
            if warning not in self._warnings:
                self._warnings.append(warning)
        return result

    def add(
        self,
        src: Path,
        *,
        artifact_id: str,
        kind: str,
        period: str,
        filename: str | None = None,
        currency: str = "",
        scope: Literal["", "account", "multi", "one"] = "",
        meta: Mapping[str, str] | None = None,
        validator: ValidatorFn | None = None,
        move: bool = True,
        content_addressed: bool | None = None,
        reuse_on_collision: bool = True,
    ) -> Artifact:
        """Stage a file. Set reuse_on_collision=False to require an exclusive new destination."""
        if scope and scope not in ("account", "multi", "one"):
            raise ValueError(f"Invalid artifact scope {scope!r}; expected '', 'account', 'multi', or 'one'")
        raw_src = Path(src)
        if raw_src.is_symlink():
            raise ValueError(f"Refusing to stage symlink source: {src}")
        src_path = raw_src.resolve()
        if not src_path.is_file():
            raise FileNotFoundError(f"Source artifact not found: {src}")
        safe_name = sanitize_filename(filename or src_path.name)
        raw_dest = self.root / safe_name
        if self._skip_existing and not reuse_on_collision and (raw_dest.is_symlink() or raw_dest.exists()):
            if meta and meta.get("identity_policy") == "source-v1":
                raise self._receipt_conflict(artifact_id)
        if raw_dest.is_symlink():
            raise ValueError(f"Refusing to stage over symlink destination: {safe_name!r}")
        dest = raw_dest.resolve()
        if dest.parent != self.root:
            raise ValueError(f"Staged path escapes stage root: {safe_name!r}")
        if dest.exists():
            if reuse_on_collision and self._skip_existing and not any(a.name == safe_name for a in self._artifacts):
                reused = self.reuse_existing(
                    safe_name,
                    artifact_id=artifact_id,
                    kind=kind,
                    period=period,
                    currency=currency,
                    scope=scope,
                    meta=meta,
                    validator=validator,
                    content_addressed=content_addressed,
                    expected_sha256=sha256_file(src_path),
                )
                if reused is None:
                    raise self._receipt_conflict(artifact_id)
                if move and src_path != dest:
                    src_path.unlink(missing_ok=True)
                return reused
            else:
                raise FileExistsError(f"Staged artifact already exists (refusing overwrite): {safe_name!r}")

        eff_validator = validator
        eff_content_addressed: bool | None = content_addressed
        art_spec = None
        if self.spec is not None:
            amap = self.spec.artifact_map()
            if artifact_id not in amap:
                raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
            art_spec = amap[artifact_id]
            if eff_content_addressed is None:
                eff_content_addressed = art_spec.content_addressed
            if eff_validator is None:
                eff_validator = art_spec.validator

        # Single-pass atomic copy + SHA-256 into an exclusive 0o600 temp file preserving extension before validation.
        tmp = self.root / f".part-{os.getpid()}-{secrets.token_hex(6)}-{safe_name}"
        h = hashlib.sha256()
        size_bytes = 0
        try:
            with src_path.open("rb") as rf, open_private_exclusive(tmp) as wf:
                while True:
                    chunk = rf.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
                    wf.write(chunk)
                    size_bytes += len(chunk)
            val = self._validate_download(tmp, size_bytes, eff_validator, artifact_id)
            period_err = _check_authoritative_period(period, val)
            if period_err:
                val = ValidationResult(
                    valid=False,
                    kind=val.kind,
                    rows=val.rows,
                    date_from=val.date_from,
                    date_to=val.date_to,
                    statement_from=val.statement_from,
                    statement_to=val.statement_to,
                    currency=val.currency,
                    error=period_err,
                )
            if not val.valid and (dest.suffix.lower() in {".pdf", ".zip"} or val.kind in {"pdf", "zip"}):
                # Preserve the Artifact return contract for plugins without registering
                # a nonexistent or unsafe path in this run's delivery manifest.
                self.error(f"{artifact_id}: {period_err or 'document_validation_failed'}", artifact_id=artifact_id)
                return Artifact(
                    artifact_id=artifact_id, path=dest, name=safe_name, sha256=h.hexdigest(), bytes=size_bytes,
                    provider=self.provider_id, kind=kind, period=period, currency=currency, valid=False,
                    error=val.error or "invalid PDF",
                )
            clean_meta = {str(k): str(v) for k, v in (meta or {}).items() if str(v)}
            facts = _resolve_artifact_facts(
                art_spec=art_spec,
                period=period,
                meta=clean_meta,
                scope=scope,
                currency=currency or val.currency or clean_meta.get("currency", ""),
            )
            art = Artifact(
                artifact_id=artifact_id,
                path=dest,
                name=safe_name,
                sha256=h.hexdigest(),
                bytes=size_bytes,
                provider=self.provider_id,
                kind=kind,
                period=period,
                currency=facts.currency,
                valid=val.valid,
                error=val.error,
                restricted=val.restricted,
                observed_start=val.date_from,
                observed_end=val.date_to,
                meta=clean_meta,
                content_addressed=eff_content_addressed,
                rows=val.rows if val.rows is not None else None,
                title=facts.title,
                doc_type=facts.doc_type,
                category=facts.category,
                scope=facts.scope,
                account_ref=facts.account_ref,
                mask=facts.mask,
                product=facts.product,
                facts_missing=facts.facts_missing,
            )
            self._preflight_receipts()
            publish_exclusive_file(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

        if art.valid and self._persistent:
            try:
                self._persist_receipts((art,))
            except BaseException:
                self._preserve_receipt = True
                dest.unlink(missing_ok=True)
                raise

        if move and src_path != dest:
            src_path.unlink(missing_ok=True)

        self._artifacts.append(art)
        self._record_missing_facts(artifact_id, facts.facts_missing)
        if not val.valid:
            self._errored_artifacts.add(artifact_id)
            self._errors.append(f"{safe_name}: {val.error or 'validation failed'}")
        return art

    def _preflight_receipts(self) -> None:
        """Verify receipt index integrity before publishing new artifacts in a persistent stage."""
        if not self._persistent:
            return
        try:
            preflight_receipts(self.root)
        except (OSError, ValueError):
            self._preserve_receipt = True
            raise

    def _load_receipts(self) -> dict[str, dict[str, Any]]:
        """Load verified local receipts for explicit persistent stages (importing legacy manifest on first use)."""
        if not self._persistent:
            return {}
        if self._previous_downloads is None:
            self._previous_downloads = load_receipts_for_reuse(self.root)
        return self._previous_downloads

    def _persist_receipts(
        self,
        artifacts: Iterable[Artifact],
        *,
        remove_names: Iterable[str] = (),
    ) -> None:
        """Persist verified artifacts into the durable receipt index for explicit persistent stages."""
        if not self._persistent:
            return
        valid_entries = [a.to_manifest_dict() for a in artifacts if a.valid]
        removals = tuple(n for n in remove_names if n)
        if not valid_entries and not removals:
            return
        merge_receipts(self.root, valid_entries, remove_names=removals, import_legacy=True)
        if self._previous_downloads is not None:
            for rname in removals:
                if not (self.root / rname).exists():
                    self._previous_downloads.pop(rname, None)
            for item in valid_entries:
                self._previous_downloads[item["name"]] = item

    def _receipt_conflict(self, artifact_id: str) -> ValueError:
        self._preserve_receipt = True
        self.skip(artifact_id, "local_receipt_conflict", exhausted=False)
        self.record_coverage(artifact_id, exhausted=False, truncated_reason="local_receipt_conflict")
        return ValueError("Cannot confirm the existing download. Keep it and use a fresh output folder.")

    def _reuse_from_manifest(
        self,
        filename: str,
        *,
        artifact_id: str,
        kind: str,
        period: str,
        scope: Literal["account", "one"],
        meta: Mapping[str, str],
        currency: str = "",
        downloaded: Path | None = None,
        validator: ValidatorFn | None = None,
        content_addressed: bool | None = None,
    ) -> Artifact | None:
        """Only reuse bytes recorded after the provider started checking source identity.

        The policy marker says which checks ran, not that every format exposed an
        account and period. A renamed file or a legacy receipt is not sufficient.
        """
        filename = sanitize_filename(filename)
        dest = self.root / filename
        if dest.is_symlink():
            raise self._receipt_conflict(artifact_id)
        if not dest.exists():
            return None
        if not dest.is_file() or not meta.get("rel"):
            raise self._receipt_conflict(artifact_id)
        try:
            receipts = self._load_receipts()
        except (OSError, ValueError):
            raise self._receipt_conflict(artifact_id) from None
        entry = receipts.get(filename, {})
        digest = entry.get("sha256")
        previous = entry.get("meta")
        if (
            entry.get("provider") != self.provider_id or entry.get("path") != filename
            or entry.get("valid") is not True or entry.get("artifact_id") != artifact_id
            or entry.get("period") != period or entry.get("kind") != kind
            or entry.get("scope") != scope or entry.get("rel") != meta["rel"]
            or not isinstance(previous, dict) or previous.get("identity_policy") != "source-v1"
            or any(
                previous.get(k, "") != meta.get(k, "")
                for k in ("rel", "account_ref", "mask", "product", "source_account_digest")
            )
            or any(entry.get(k, "") != meta.get(k, "") for k in ("account_ref", "mask", "product"))
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise self._receipt_conflict(artifact_id)
        # A name known only after download cannot justify discarding changed bytes.
        if downloaded is not None and (downloaded.is_symlink() or sha256_file(downloaded) != digest):
            raise self._receipt_conflict(artifact_id)
        if currency and entry.get("currency") != currency:
            # A CSV can explicitly report a different currency from the overview.
            # Accept only the currency confirmed by the previously recorded bytes.
            observed = validator(dest).currency if validator is not None else ""
            if not observed or observed != entry.get("currency"):
                raise self._receipt_conflict(artifact_id)
            currency = observed
        artifact = self.reuse_existing(
            filename, artifact_id=artifact_id, kind=kind, period=period, scope=scope,
            meta={**meta, "identity_policy": "source-v1"}, currency=currency,
            validator=validator, content_addressed=content_addressed, expected_sha256=digest,
        )
        if artifact is None:
            raise self._receipt_conflict(artifact_id)
        return artifact

    def _receipt_matches(
        self,
        entry: Mapping[str, Any],
        *,
        safe_name: str,
        artifact_id: str,
        kind: str,
        period: str,
        digest: str,
        size_bytes: int,
        facts: _ArtifactFacts,
        clean_meta: Mapping[str, str],
    ) -> bool:
        """Return True iff `entry` proves the same provider, identity, size, and SHA-256."""
        if (
            entry.get("provider") != self.provider_id
            or entry.get("name") != safe_name
            or entry.get("path") != safe_name
            or entry.get("valid") is not True
            or entry.get("artifact_id") != artifact_id
            or entry.get("kind") != kind
            or entry.get("period") != period
            or entry.get("sha256") != digest
            or entry.get("bytes") != size_bytes
            or entry.get("scope", "") != facts.scope
            or entry.get("currency", "") != facts.currency
            or entry.get("account_ref", "") != facts.account_ref
            or entry.get("mask", "") != facts.mask
            or entry.get("product", "") != facts.product
            or entry.get("rel", "") != clean_meta.get("rel", "")
        ):
            return False
        raw_meta = entry.get("meta")
        if raw_meta is not None and not isinstance(raw_meta, Mapping):
            return False
        entry_meta = raw_meta or {}
        for k, v in clean_meta.items():
            if entry_meta.get(k, "") != v:
                return False
        for k in (
            "rel",
            "account_ref",
            "account_number",
            "iban",
            "feed_account",
            "account",
            "mask",
            "product",
            "hub",
            "source_account_digest",
            "identity_policy",
            "timezone",
        ):
            if entry_meta.get(k, "") != clean_meta.get(k, ""):
                return False
        return True

    def reuse_existing(
        self,
        filename: str,
        *,
        artifact_id: str,
        kind: str,
        period: str,
        currency: str = "",
        scope: Literal["", "account", "multi", "one"] = "",
        meta: Mapping[str, str] | None = None,
        validator: ValidatorFn | None = None,
        content_addressed: bool | None = None,
        expected_sha256: str | None = None,
    ) -> Artifact | None:
        """Validate and register a staged file, enforcing known digest and identity."""
        if scope and scope not in ("account", "multi", "one"):
            raise ValueError(f"Invalid artifact scope {scope!r}; expected '', 'account', 'multi', or 'one'")
        safe_name = sanitize_filename(filename)
        if self.spec is not None and artifact_id not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        for existing in self._artifacts:
            if existing.name == safe_name:
                if existing.artifact_id != artifact_id:
                    raise FileExistsError(
                        f"Staged artifact {safe_name!r} already registered for artifact_id {existing.artifact_id!r}, "
                        f"cannot reuse for {artifact_id!r}"
                    )
                if expected_sha256 is not None and existing.sha256 != expected_sha256:
                    return None
                return existing
        raw_dest = self.root / safe_name
        if raw_dest.is_symlink():
            return None
        dest = raw_dest.resolve()
        if dest.parent != self.root or not dest.is_file():
            return None
        eff_validator = validator
        eff_content_addressed: bool | None = content_addressed
        art_spec = None
        if self.spec is not None:
            amap = self.spec.artifact_map()
            if artifact_id not in amap:
                raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
            art_spec = amap[artifact_id]
            if eff_content_addressed is None:
                eff_content_addressed = art_spec.content_addressed
            if eff_validator is None:
                eff_validator = art_spec.validator
        size_bytes = dest.stat().st_size
        val = self._validate_download(dest, size_bytes, eff_validator, artifact_id)
        period_err = _check_authoritative_period(period, val)
        if not val.valid or period_err:
            # An existing file is user data even when it cannot be parsed.
            return None
        digest = sha256_file(dest)
        clean_meta = {str(k): str(v) for k, v in (meta or {}).items() if str(v)}
        facts = _resolve_artifact_facts(
            art_spec=art_spec,
            period=period,
            meta=clean_meta,
            scope=scope,
            currency=currency or val.currency or clean_meta.get("currency", ""),
        )
        if expected_sha256 is not None:
            if digest != expected_sha256:
                return None
            if self._persistent:
                try:
                    receipts = self._load_receipts()
                except (OSError, ValueError):
                    self._preserve_receipt = True
                    return None
                entry = receipts.get(safe_name)
                if entry is not None and not self._receipt_matches(
                    entry,
                    safe_name=safe_name,
                    artifact_id=artifact_id,
                    kind=kind,
                    period=period,
                    digest=digest,
                    size_bytes=size_bytes,
                    facts=facts,
                    clean_meta=clean_meta,
                ):
                    return None
        else:
            if not self._persistent:
                return None
            try:
                receipts = self._load_receipts()
            except (OSError, ValueError):
                self._preserve_receipt = True
                return None
            entry = receipts.get(safe_name)
            if entry is None or not self._receipt_matches(
                entry,
                safe_name=safe_name,
                artifact_id=artifact_id,
                kind=kind,
                period=period,
                digest=digest,
                size_bytes=size_bytes,
                facts=facts,
                clean_meta=clean_meta,
            ):
                return None
        art = Artifact(
            artifact_id=artifact_id,
            path=dest,
            name=safe_name,
            sha256=digest,
            bytes=size_bytes,
            provider=self.provider_id,
            kind=kind,
            period=period,
            currency=facts.currency,
            valid=True,
            reused=True,
            restricted=val.restricted,
            observed_start=val.date_from,
            observed_end=val.date_to,
            meta=clean_meta,
            content_addressed=eff_content_addressed,
            rows=val.rows if val.rows is not None else None,
            title=facts.title,
            doc_type=facts.doc_type,
            category=facts.category,
            scope=facts.scope,
            account_ref=facts.account_ref,
            mask=facts.mask,
            product=facts.product,
            facts_missing=facts.facts_missing,
        )
        self._artifacts.append(art)
        self._record_missing_facts(artifact_id, facts.facts_missing)
        return art

    def add_bytes(
        self,
        data: bytes,
        *,
        artifact_id: str,
        kind: str,
        period: str,
        filename: str,
        currency: str = "",
        scope: Literal["", "account", "multi", "one"] = "",
        meta: Mapping[str, str] | None = None,
        validator: ValidatorFn | None = None,
        reuse_on_collision: bool = True,
    ) -> Artifact:
        """Stage in-memory bytes atomically with `0o600` permissions, SHA-256 hashing, and validation."""
        safe_name = sanitize_filename(filename)
        tmp = self.root / f".{safe_name}.{os.getpid()}.{secrets.token_hex(6)}.src"
        try:
            with open_private_exclusive(tmp) as wf:
                wf.write(data)
            return self.add(
                tmp,
                artifact_id=artifact_id,
                kind=kind,
                period=period,
                filename=safe_name,
                currency=currency,
                scope=scope,
                meta=meta,
                validator=validator,
                move=True,
                reuse_on_collision=reuse_on_collision,
            )
        finally:
            tmp.unlink(missing_ok=True)

    def rename_artifact(
        self,
        old_name: str,
        new_filename: str,
        *,
        meta_updates: Mapping[str, str] | None = None,
    ) -> Artifact | None:
        """Atomically rename an already-staged artifact and optionally update its `meta`."""
        safe_new = sanitize_filename(new_filename)
        for idx, art in enumerate(self._artifacts):
            if art.name != old_name:
                continue
            if Path(safe_new).suffix.lower() in {".pdf", ".zip"} and art.path.suffix.lower() != Path(safe_new).suffix.lower():
                raise ValueError("Cannot rename an unchecked artifact to a document format")
            raw_new = self.root / safe_new
            if raw_new.is_symlink():
                raise ValueError(f"Refusing to rename over symlink destination: {safe_new!r}")
            new_path = raw_new.resolve()
            if new_path.parent != self.root:
                raise ValueError(f"Renamed path escapes stage root: {safe_new!r}")
            if new_path != art.path and new_path.exists():
                raise FileExistsError(f"Cannot rename onto existing artifact: {safe_new!r}")
            merged_meta = dict(art.meta)
            if meta_updates:
                for k, v in meta_updates.items():
                    if str(v):
                        merged_meta[str(k)] = str(v)
                    else:
                        merged_meta.pop(str(k), None)
            art_spec = self.spec.artifact_map().get(art.artifact_id) if self.spec is not None else None
            scope_updated = bool(meta_updates and "scope" in meta_updates)
            currency_updated = bool(meta_updates and "currency" in meta_updates)
            eff_input_scope = str(merged_meta.get("scope") or "") if scope_updated else (str(merged_meta.get("scope") or "") or art.scope)
            eff_input_currency = str(merged_meta.get("currency") or "") if currency_updated else (art.currency or str(merged_meta.get("currency") or ""))
            facts = _resolve_artifact_facts(
                art_spec=art_spec,
                period=art.period,
                meta=merged_meta,
                scope=eff_input_scope,
                currency=eff_input_currency,
            )
            if art_spec is not None:
                eff_title = facts.title
                eff_doc_type = facts.doc_type
                eff_category = facts.category
                eff_scope = facts.scope
                eff_account_ref = facts.account_ref
                eff_mask = facts.mask
                eff_product = facts.product
            else:
                eff_title = facts.title
                eff_doc_type = facts.doc_type
                eff_category = facts.category or art.category
                eff_scope = facts.scope if scope_updated else (facts.scope or art.scope)
                eff_account_ref = facts.account_ref
                eff_mask = facts.mask
                eff_product = facts.product
            updated = Artifact(
                artifact_id=art.artifact_id,
                path=new_path,
                name=safe_new,
                sha256=art.sha256,
                bytes=art.bytes,
                provider=art.provider,
                kind=art.kind,
                period=art.period,
                currency=facts.currency,
                valid=art.valid,
                reused=art.reused,
                restricted=art.restricted,
                error=art.error,
                observed_start=art.observed_start,
                observed_end=art.observed_end,
                meta=merged_meta,
                content_addressed=art.content_addressed,
                rows=art.rows,
                title=eff_title,
                doc_type=eff_doc_type,
                category=eff_category,
                scope=eff_scope,
                account_ref=eff_account_ref,
                mask=eff_mask,
                product=eff_product,
                facts_missing=facts.facts_missing,
            )
            if updated.valid and self._persistent:
                self._preflight_receipts()
            if new_path != art.path:
                publish_exclusive_file(art.path, new_path)
            if updated.valid and self._persistent:
                try:
                    self._persist_receipts(
                        (updated,),
                        remove_names=(old_name,) if old_name != safe_new else (),
                    )
                except BaseException:
                    self._preserve_receipt = True
                    if new_path != art.path and new_path.exists() and not art.path.exists():
                        try:
                            publish_exclusive_file(new_path, art.path)
                        except OSError:
                            pass
                    raise
            self._artifacts[idx] = updated
            self._sync_missing_facts_warnings(art.artifact_id, art.facts_missing, updated.facts_missing)
            return updated
        return None

    def skip(self, artifact_id: str, reason: str, *, exhausted: bool | None = None) -> None:
        """Record that nothing was staged for `artifact_id`.

        `exhausted=True` claims the portal was read and holds nothing more, which lets consumers mark
        the period complete. Claim it only on evidence from the page: a list that rendered (any row,
        even outside the period) or the portal's own "no documents" text. A selector that never
        appeared proves nothing: pass `exhausted=False`.
        """
        if self.spec is not None and artifact_id not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        self._skipped.append({"artifact": artifact_id, "reason": reason})
        if exhausted is None:
            norm = str(reason or "").strip()
            is_exhausted = norm in _EXHAUSTED_SKIP_EXACT or norm.startswith(_EXHAUSTED_SKIP_PREFIXES)
        else:
            is_exhausted = bool(exhausted)
        if not is_exhausted:
            self._unexhausted_skips.setdefault(artifact_id, reason)

    def error(self, message: str, *, artifact_id: str | None = None) -> None:
        aid = str(artifact_id).strip() if artifact_id is not None else ""
        if aid:
            if self.spec is not None and aid not in self.spec.artifact_map():
                raise ValueError(f"Undeclared artifact_id {aid!r} for provider {self.spec.id!r}")
            self._errored_artifacts.add(aid)
        else:
            self._has_global_error = True
        self._errors.append(message)

    def artifact_clean(self, artifact_id: str) -> bool:
        """True while no error and no incomplete (`exhausted=False`) skip was recorded for the artifact."""
        return artifact_id not in self._errored_artifacts and artifact_id not in self._unexhausted_skips

    def truncate(self, requested_artifacts: Iterable[str], reason: str) -> None:
        """Close an interrupted run: artifacts without recorded coverage become incomplete.

        Staged files stay deliverable. Coverage bounds stay blank because the provider never said how
        far it got, so the next run asks for the whole window again.
        """
        for artifact_id in requested_artifacts:
            if artifact_id in self._coverage:
                continue
            self.skip(artifact_id, reason, exhausted=False)
            self.record_coverage(artifact_id, exhausted=False, truncated_reason=reason)

    def _apply_coverage_poisoning(self) -> None:
        """Monotonically clamp errored and unexhausted-skip coverage entries to exhausted=False."""
        for aid, entry in self._coverage.items():
            if not isinstance(entry, dict):
                continue
            if self._has_global_error or aid in self._errored_artifacts or aid in self._unexhausted_skips:
                # Unscoped failures cannot safely be attributed to a single account.
                if entry.pop("by_account", None) is not None and entry.get("truncated_reason") == "account_scoped":
                    entry.pop("truncated_reason")
            if self._has_global_error or aid in self._errored_artifacts:
                entry["exhausted"] = False
                if not entry.get("truncated_reason"):
                    entry["truncated_reason"] = "provider_error"
            if aid in self._unexhausted_skips:
                entry["exhausted"] = False
                if not entry.get("truncated_reason"):
                    entry["truncated_reason"] = self._unexhausted_skips[aid]

    def _compute_status(self) -> Literal["ok", "empty", "partial", "error"]:
        has_valid = any(a.valid for a in self._artifacts)
        has_unexhausted = any(
            isinstance(c, dict) and (c.get("exhausted") is False or bool(c.get("truncated_reason")))
            for c in self._coverage.values()
        )
        if self._errors and has_valid:
            return "partial"
        if self._errors:
            return "error"
        if has_unexhausted:
            return "partial"
        if not self._artifacts:
            return "empty"
        return "ok"

    def finalize(
        self,
        requested_artifacts: tuple[str, ...] | list[str],
        period_start: date | None,
        period_end: date | None,
    ) -> Literal["ok", "empty", "partial", "error"]:
        """Finalize requested-artifact accounting, monotonic error poisoning, and run outcome status."""
        accounted = (
            {a.artifact_id for a in self._artifacts}
            | {s.get("artifact", "") for s in self._skipped}
            | set(self._coverage.keys())
            | self._errored_artifacts
        )
        for req_art in requested_artifacts:
            if req_art not in accounted:
                self.error(
                    f"Requested artifact {req_art!r} was neither staged nor skipped by provider.",
                    artifact_id=req_art,
                )
        self.ensure_default_coverage(
            requested_artifacts,
            period_start,
            period_end,
            has_errors=bool(self._errors),
        )
        self._apply_coverage_poisoning()
        status = self._compute_status()
        self._status = status
        return status

    @staticmethod
    def _coalesce_verified_intervals(
        raw: Iterable[tuple[str, str] | list[str]] | None,
    ) -> list[list[str]]:
        if not raw:
            return []
        parsed: list[tuple[date, date]] = []
        for item in raw:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                continue
            try:
                sd = date.fromisoformat(str(item[0] or "").strip()[:10])
                ed = date.fromisoformat(str(item[1] or "").strip()[:10])
            except ValueError:
                continue
            if sd <= ed:
                parsed.append((sd, ed))
        if not parsed:
            return []
        parsed.sort()
        merged: list[tuple[date, date]] = [parsed[0]]
        for sd, ed in parsed[1:]:
            prev_s, prev_e = merged[-1]
            if sd <= prev_e + timedelta(days=1):
                merged[-1] = (prev_s, max(prev_e, ed))
            else:
                merged.append((sd, ed))
        return [[s.isoformat(), e.isoformat()] for s, e in merged]

    def record_listing_coverage(
        self,
        artifact_id: str,
        start: date,
        end: date,
        *,
        account_refs: Iterable[str] = (),
        unresolved: Mapping[str, str],
        truncated_reason: str = "",
        oldest: date | None = None,
    ) -> None:
        """A row with no reliable date can fall anywhere in its account's window.

        An empty account key means attribution itself failed. A listing cut short
        can still report its traversal limit for unaffected accounts.
        """
        self.observe_artifact_complete(artifact_id, not unresolved and not truncated_reason)
        if "" in unresolved:
            self.record_coverage(artifact_id, exhausted=False, truncated_reason=unresolved[""])
            return
        refs = set(account_refs) | set(unresolved)
        first = oldest if truncated_reason else start
        for ref in sorted(refs or {""}):
            reason = unresolved.get(ref, truncated_reason)
            bounded = ref not in unresolved and first is not None
            self.record_coverage(
                artifact_id,
                account_ref=ref,
                covered_from=first.isoformat() if bounded and first else "",
                covered_to=end.isoformat() if bounded else "",
                exhausted=not reason,
                truncated_reason=reason,
            )

    def record_coverage(
        self,
        artifact_id: str,
        *,
        covered_from: str = "",
        covered_to: str = "",
        exhausted: bool = True,
        truncated_reason: str = "",
        verified_intervals: Iterable[tuple[str, str] | list[str]] | None = None,
        account_ref: str | None = None,
        account_refs: Iterable[str] | None = None,
    ) -> None:
        if self.spec is not None and str(artifact_id) not in self.spec.artifact_map():
            raise ValueError(f"Undeclared artifact_id {artifact_id!r} for provider {self.spec.id!r}")
        entry: dict[str, Any] = {
            "covered_from": str(covered_from or ""),
            "covered_to": str(covered_to or ""),
            "exhausted": bool(exhausted),
        }
        if truncated_reason:
            entry["truncated_reason"] = str(truncated_reason)
        coalesced = self._coalesce_verified_intervals(verified_intervals)
        if coalesced:
            entry["verified_intervals"] = coalesced
        refs: set[str] = set()
        if account_ref is not None:
            clean_ref = str(account_ref).strip()
            if clean_ref:
                refs.add(clean_ref)
        if account_refs is not None:
            for raw_ref in account_refs:
                clean_ref = str(raw_ref or "").strip()
                if clean_ref:
                    refs.add(clean_ref)
        if refs:
            entry["account_refs"] = sorted(refs)
        key = str(artifact_id)
        previous = self._coverage.get(key)
        if previous and bool(previous.get("account_refs")) != bool(refs):
            # An incomplete portal-wide observation limits every account. A
            # complete one cannot override more specific evidence.
            scoped, broad = (entry, previous) if refs else (previous, entry)
            entry = broad if not broad["exhausted"] or broad.get("truncated_reason") else scoped
        elif refs and previous and set(previous["account_refs"]) != refs:
            # A v1 reader sees only a conservative summary. Never combine one
            # account's date range with a different account's exhaustion flag.
            rows = previous.get("by_account")
            if rows is None:
                prior = {k: v for k, v in previous.items() if k != "account_refs"}
                rows = [dict(prior, account_ref=ref) for ref in previous["account_refs"]]
            indexed = {row["account_ref"]: row for row in rows}
            evidence = {k: v for k, v in entry.items() if k != "account_refs"}
            for ref in refs:
                indexed[ref] = dict(evidence, account_ref=ref)
            ordered = sorted(indexed)
            if all(row == dict(evidence, account_ref=ref) for ref, row in indexed.items()):
                entry["account_refs"] = ordered
            else:
                entry = {
                    "covered_from": "", "covered_to": "", "exhausted": False,
                    "truncated_reason": "account_scoped", "account_refs": ordered,
                    "by_account": [indexed[ref] for ref in ordered],
                }
        self._coverage[key] = entry

    def ensure_default_coverage(
        self,
        requested_artifacts: tuple[str, ...] | list[str],
        period_start: date | None,
        period_end: date | None,
        *,
        has_errors: bool = False,
    ) -> None:
        """Synthesize default coverage entries for any requested artifact not already recorded."""
        if period_start is None or period_end is None:
            return
        cov_from = period_start.isoformat()
        cov_to = period_end.isoformat()
        for art_id in requested_artifacts:
            key = str(art_id).strip()
            if not key or key in self._coverage:
                continue
            key_errored = (
                self._has_global_error
                or key in self._errored_artifacts
                or (has_errors and not self._errored_artifacts)
            )
            # A delivered sibling proves nothing about how far the scan progressed.
            # Only the provider can report narrower bounds or verified intervals.
            complete = not key_errored and key not in self._unexhausted_skips
            self.record_coverage(
                key,
                covered_from=cov_from if complete else "",
                covered_to=cov_to if complete else "",
                exhausted=complete,
                truncated_reason="provider_error" if key_errored else self._unexhausted_skips.get(key, ""),
            )

    def to_manifest_payload(
        self,
        *,
        timings_s: dict[str, float] | None = None,
        period_start: date | None = None,
        period_end: date | None = None,
        requested_artifacts: tuple[str, ...] | list[str] | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a detached report without certifying evidence on the live stage."""
        snapshot = copy(self)
        snapshot._coverage = self.coverage
        snapshot._errors = list(self._errors)
        snapshot._errored_artifacts = self._errored_artifacts.copy()
        if requested_artifacts is None:
            requested_artifacts = sorted(
                {a.artifact_id for a in self._artifacts} | {s["artifact"] for s in self._skipped}
            )
        status = snapshot.finalize(requested_artifacts, period_start, period_end)
        return snapshot._render_manifest(status, timings_s, period_start, period_end, diagnostics)

    def _render_manifest(
        self, status: str, timings_s: dict[str, float] | None, period_start: date | None,
        period_end: date | None, diagnostics: dict[str, Any] | None,
    ) -> dict[str, Any]:
        try:
            tool_version = importlib.metadata.version("statement-fetch")
        except importlib.metadata.PackageNotFoundError:
            tool_version = "0.0.0-dev"
        payload: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "api_version": API_VERSION,
            "tool_version": tool_version,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "provider": self.provider_id,
            "status": status,
            "artifacts": [a.to_manifest_dict() for a in self._artifacts],
            "skipped": list(self._skipped),
            "errors": list(self._errors),
            "coverage": dict(self.coverage),
            "timings_s": dict(timings_s or {}),
        }
        diag_out: dict[str, Any] = dict(diagnostics) if diagnostics else {}
        if self._warnings:
            existing_warnings = list(diag_out.get("warnings") or [])
            for w in self._warnings:
                if w not in existing_warnings:
                    existing_warnings.append(w)
            diag_out["warnings"] = existing_warnings
        if diag_out:
            payload["diagnostics"] = diag_out
        if self._confirmations or self._has_inventory_observed:
            observed_out: dict[str, Any] = {}
            if self._has_inventory_observed:
                if period_start is not None or period_end is not None:
                    win: dict[str, str] = {}
                    if period_start is not None:
                        win["from"] = period_start.isoformat()
                    if period_end is not None:
                        win["to"] = period_end.isoformat()
                    observed_out["window"] = win
                any_cov_unexhausted = any(
                    isinstance(c, dict)
                    and (c.get("exhausted") is False or bool(c.get("truncated_reason")))
                    for c in self._coverage.values()
                )
                art_complete_map: dict[str, bool] = {}
                all_obs_arts = set(self._observed_items.keys()) | set(
                    self._observed_artifact_complete.keys()
                )
                for art_id in sorted(all_obs_arts):
                    cov_entry = self._coverage.get(art_id)
                    cov_ok = True
                    if isinstance(cov_entry, dict):
                        cov_ok = (
                            cov_entry.get("exhausted") is not False
                            and not bool(cov_entry.get("truncated_reason"))
                        )
                    art_ok = (
                        self._observed_artifact_complete.get(art_id, True)
                        and cov_ok
                        and art_id not in self._errored_artifacts
                        and art_id not in self._unexhausted_skips
                        and not self._has_global_error
                    )
                    art_complete_map[art_id] = art_ok
                overall_complete = (
                    self._observed_complete
                    and not self._errors
                    and not self._has_global_error
                    and not self._unexhausted_skips
                    and not any_cov_unexhausted
                    and all(art_complete_map.values())
                )
                observed_out["complete"] = overall_complete
                if self._observed_accounts:
                    observed_out["accounts"] = [
                        dict(self._observed_accounts[k])
                        for k in sorted(self._observed_accounts.keys())
                    ]
                if all_obs_arts:
                    observed_out["artifacts"] = {
                        art_id: {
                            "complete": art_complete_map[art_id],
                            "items": [dict(it) for it in self._observed_items.get(art_id, [])],
                        }
                        for art_id in sorted(all_obs_arts)
                    }
                if self._observed_unrecognized:
                    observed_out["unrecognized"] = {
                        k: self._observed_unrecognized[k]
                        for k in sorted(self._observed_unrecognized.keys())
                    }
            if self._confirmations:
                observed_out["confirmations"] = [dict(c) for c in self._confirmations]
            payload["observed"] = observed_out
        if period_start is not None:
            payload["period_start"] = period_start.isoformat()
        if period_end is not None:
            payload["period_end"] = period_end.isoformat()
        return deepcopy(payload)

    def write_manifest(
        self,
        *,
        timings_s: dict[str, float] | None = None,
        period_start: date | None = None,
        period_end: date | None = None,
        requested_artifacts: tuple[str, ...] | list[str] | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> Path:
        if self._persistent:
            valid_entries = [a.to_manifest_dict() for a in self._artifacts if a.valid]
            if self._preserve_receipt:
                if valid_entries:
                    try:
                        merge_receipts(self.root, valid_entries, import_legacy=True)
                    except (OSError, ValueError):
                        pass
            else:
                merge_receipts(self.root, valid_entries, import_legacy=True)
        # A partial result must not replace the evidence needed to resolve a local conflict.
        manifest_path = self.root / (
            f"manifest.partial-{secrets.token_hex(8)}.json" if self._preserve_receipt else "manifest.json"
        )
        payload = self.to_manifest_payload(
            timings_s=timings_s,
            period_start=period_start,
            period_end=period_end,
            requested_artifacts=requested_artifacts,
            diagnostics=diagnostics,
        )
        write_private_text_atomic(manifest_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return manifest_path


def load_manifest(path: Path) -> tuple[Path, dict[str, Any]]:
    """Load and validate a `manifest.json`, returning `(manifest_path, payload)`."""
    target = (path / "manifest.json" if path.is_dir() else path).resolve()
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(f"Unsupported or invalid manifest: {target}")
    if not isinstance(raw.get("artifacts"), list):
        raise ValueError(f"Manifest missing artifacts list: {target}")
    return target, raw
