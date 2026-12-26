"""Core public protocols, dataclasses, typed errors, and date-range parsing for `statement-fetch`."""
from __future__ import annotations

import calendar
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, runtime_checkable
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from ._staging import Stage

API_VERSION = 2
MANIFEST_SCHEMA_VERSION = 1
PROVIDER_ENTRY_POINT_GROUP = "statement_fetch.providers"
SINK_ENTRY_POINT_GROUP = "statement_fetch.sinks"
HOST_ENTRY_POINT_GROUP = "statement_fetch.hosts"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_LOGIN_TIMEOUT = 3
EXIT_PARTIAL = 4

_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_ARTIFACT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
_TARGET_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")


def is_valid_host(host: str) -> bool:
    """Return True when `host` is a bare lowercase hostname or loopback literal (no scheme/port/path)."""
    if not isinstance(host, str) or not host or host != host.strip() or any(ord(c) < 32 for c in host):
        return False
    low = host.lower().rstrip(".")
    if not low or "://" in low or "/" in low or "\\" in low or ":" in low and low != "::1":
        return False
    if low in ("127.0.0.1", "localhost", "::1"):
        return True
    return bool(_HOSTNAME_RE.fullmatch(low))


def allowed_document_url(url: str, *, hosts: tuple[str, ...]) -> bool:
    """Allow only HTTPS (or loopback HTTP for local fixtures) on `hosts`, plus internal blank/data/blob URLs."""
    if not url or "\\" in url or any(ord(c) < 32 for c in url):
        return False
    if url.startswith(("about:", "data:", "blob:")):
        return True
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.username is not None or parts.password is not None or not host:
        return False
    if parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return any(host == h.lower().strip(".") for h in hosts if h and h.strip("."))
    if parts.scheme != "https":
        return False
    return any(
        host == norm or host.endswith("." + norm)
        for h in hosts
        if (norm := h.lower().strip("."))
    )


# ---------------------------------------------------------------------------
# Typed errors
# ---------------------------------------------------------------------------


class DownloadTimeoutError(RuntimeError):
    """Raised when a triggered browser download does not arrive before timeout."""


class DownloadRefusedError(DownloadTimeoutError):
    """Raised when the app reported it will not deliver the file (for example it emailed it instead)."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = str(reason)
        super().__init__(message if message is not None else f"Download refused ({self.reason})")


class DownloadMismatchError(RuntimeError):
    """Raised when a downloaded file does not match the expected suffix or constraints."""


class SessionClosedError(RuntimeError):
    """Raised when the host session terminates or disconnects before the operation completes."""


class WindowClosedError(SessionClosedError):
    """Raised when the browser window or tab is closed before sign-in completes."""


class LoginTimeoutError(TimeoutError):
    """Raised when human login does not complete within `login_timeout_s`."""


class LoginRequiredError(RuntimeError):
    """Raised when `--fail-if-logged-out` is set and the session is not already logged in."""


class DuplicatePluginError(RuntimeError):
    """Raised when two plugins register the same provider or sink ID."""


class HostBusyError(RuntimeError):
    """Raised when a target host resource (browser profile, device, etc.) is already claimed."""


# ---------------------------------------------------------------------------
# Typed targets
# ---------------------------------------------------------------------------


@runtime_checkable
class Target(Protocol):
    """Open protocol for any provider session target (web, mobile, desktop, or custom)."""

    @property
    def kind(self) -> str: ...

    @property
    def display_label(self) -> str: ...

    def to_dict(self) -> dict[str, Any]: ...


def validate_target(target: Any, *, owner: str = "") -> Target:
    """Strictly validate a `Target` implementation (kind, JSON round-trip, display_label, and web reservation)."""
    prefix = f"{owner}: " if owner else ""
    if not isinstance(target, Target):
        raise ValueError(f"{prefix}target must implement Target protocol, got {target!r}")
    kind = target.kind
    if not isinstance(kind, str) or not _TARGET_KIND_RE.fullmatch(kind):
        raise ValueError(f"{prefix}invalid Target.kind {kind!r}; expected lowercase identifier matching ^[a-z][a-z0-9_-]{{0,31}}$")
    if kind == "web" and not isinstance(target, WebTarget):
        raise ValueError(f"{prefix}Target.kind='web' is reserved for WebTarget instances, got {type(target).__name__}")
    label = target.display_label
    if not isinstance(label, str) or not label.strip() or not label.isprintable():
        raise ValueError(f"{prefix}Target.display_label must be a non-empty printable string, got {label!r}")
    to_dict_fn = getattr(target, "to_dict", None)
    if not callable(to_dict_fn):
        raise ValueError(f"{prefix}Target.to_dict must be callable")
    payload = to_dict_fn()
    if not isinstance(payload, dict):
        raise ValueError(f"{prefix}Target.to_dict() must return a dict, got {type(payload).__name__}")
    if payload.get("kind") != kind:
        raise ValueError(f"{prefix}Target.to_dict()['kind'] ({payload.get('kind')!r}) must match Target.kind ({kind!r})")
    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{prefix}Target.to_dict() must be strictly JSON-serializable: {exc}") from exc
    return target


@dataclass(frozen=True)
class WebTarget:
    """Authenticated web portal target (HTTPS or loopback HTTP)."""

    login_url: str
    allowed_hosts: tuple[str, ...]
    kind: Literal["web"] = "web"

    def __post_init__(self) -> None:
        if self.kind != "web":
            raise ValueError(f"WebTarget.kind must be 'web', got {self.kind!r}")
        if not self.allowed_hosts:
            raise ValueError("WebTarget must declare non-empty allowed_hosts.")
        for h in self.allowed_hosts:
            if not is_valid_host(h):
                raise ValueError(f"WebTarget has invalid allowed_host: {h!r}")
        if (
            not self.login_url
            or self.login_url.startswith(("about:", "data:", "blob:"))
            or not allowed_document_url(self.login_url, hosts=self.allowed_hosts)
        ):
            raise ValueError(
                f"WebTarget login_url {self.login_url!r} is not an allowed HTTPS/loopback URL on {self.allowed_hosts!r}"
            )

    @property
    def display_label(self) -> str:
        return self.login_url

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "login_url": self.login_url,
            "allowed_hosts": list(self.allowed_hosts),
        }


# ---------------------------------------------------------------------------
# Declarative download triggers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Click:
    """Trigger a download by clicking a selector (optionally inside nested `frames`)."""

    selector: str
    timeout_ms: int = 10_000
    frames: tuple[str, ...] = ()
    force: bool = False
    nth: int = 0


@dataclass(frozen=True)
class Evaluate:
    """Trigger a download by evaluating a JS expression in the page main world."""

    expression: str
    arg: Any = None


DownloadTrigger = Click | Evaluate


# ---------------------------------------------------------------------------
# Async Page & Host protocols
# ---------------------------------------------------------------------------


class Locator(Protocol):
    def first(self) -> Locator: ...
    def nth(self, index: int) -> Locator: ...
    async def count(self) -> int: ...
    async def click(self, *, timeout_ms: int = 10_000, force: bool = False) -> None: ...
    async def fill(self, value: str, *, timeout_ms: int = 10_000) -> None: ...
    async def select_option(self, value: str, *, timeout_ms: int = 10_000) -> None: ...
    async def press(self, key: str, *, timeout_ms: int = 5_000) -> None: ...
    async def inner_text(self, *, timeout_ms: int = 5_000) -> str: ...
    async def get_attribute(self, name: str, *, timeout_ms: int = 5_000) -> str | None: ...


class FrameLocator(Protocol):
    def locator(self, selector: str) -> Locator: ...
    def frame_locator(self, selector: str) -> FrameLocator: ...


class Keyboard(Protocol):
    async def press(self, key: str) -> None: ...
    async def type(self, text: str) -> None: ...


@runtime_checkable
class Page(Protocol):
    @property
    def keyboard(self) -> Keyboard: ...
    async def url(self) -> str: ...
    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> None: ...
    async def evaluate(self, expression: str, arg: Any = None, *, timeout_s: float = 60.0) -> Any: ...
    def locator(self, selector: str) -> Locator: ...
    def frame_locator(self, selector: str) -> FrameLocator: ...
    async def wait_for_selector(self, selector: str, *, timeout_ms: int = 15_000) -> None: ...
    async def sleep(self, seconds: float) -> None: ...
    async def download(
        self,
        trigger: DownloadTrigger,
        *,
        suffixes: tuple[str, ...] = (),
        timeout_s: float = 30.0,
    ) -> Path: ...
    async def fetch_bytes(
        self,
        url: str,
        *,
        same_origin_only: bool = True,
        timeout_s: float = 45.0,
        max_bytes: int = 32 * 1024 * 1024,
    ) -> tuple[bytes, str]: ...


DEFAULT_LOGIN_TIMEOUT_S: float = 600.0

ConfirmationOutcome = Literal["cleared", "timed_out", "unsupported", "not_requested"]


class ConfirmationInputBlockedError(RuntimeError):
    """Raised when a session input or navigation method is called while a confirmation hand-back is active."""


@runtime_checkable
class LoginWaiter(Protocol):
    """Optional session protocol for host-driven login handoff or custom polling."""

    async def wait_for_login(
        self,
        check_logged_in: Callable[[], Awaitable[bool]],
        *,
        display_name: str,
        timeout_s: float,
        poll_interval: float,
        on_waiting: Callable[[], None],
        is_post_login_url: Callable[[str], bool] | None = None,
    ) -> bool: ...


@runtime_checkable
class ConfirmationWaiter(Protocol):
    """Optional session protocol for mid-run human confirmation hand-back."""

    async def wait_for_confirmation(
        self,
        check_cleared: Callable[[], Awaitable[bool]],
        *,
        artifact_id: str,
        reason: str,
        display_name: str,
        timeout_s: float,
        poll_interval: float,
        on_waiting: Callable[[], None],
    ) -> ConfirmationOutcome | bool: ...


TTarget = TypeVar("TTarget", contravariant=True)
TSessionOut = TypeVar("TSessionOut", covariant=True)
TSession = TypeVar("TSession", contravariant=True)


@runtime_checkable
class Host(Protocol[TTarget, TSessionOut]):
    name: str
    target_kind: str

    async def open(self, target: TTarget) -> TSessionOut: ...
    async def close(self) -> None: ...


@runtime_checkable
class HostPlugin(Protocol):
    """Pluggable session host factory registered via `statement_fetch.hosts` entry points."""

    id: str
    target_kind: str

    def validate_config(self, config: Mapping[str, str] | None = None) -> None: ...
    def create(self, config: Mapping[str, str] | None = None) -> Host[Any, Any]: ...
    def check_health(self, config: Mapping[str, str] | None = None) -> dict[str, Any]: ...


# ---------------------------------------------------------------------------
# Validation, specification, request, artifact, and result contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    kind: str = "other"
    rows: int = 0
    date_from: str = ""
    date_to: str = ""
    statement_from: str = ""
    statement_to: str = ""
    currency: str = ""
    error: str = ""
    restricted: bool = False


ValidatorFn = Callable[[Path], ValidationResult]


VALID_ARTIFACT_PERIOD_MODES = frozenset({"listing", "range", "single_period"})
VALID_ARTIFACT_CADENCES = frozenset({"daily", "monthly", "quarterly", "annual", "on_demand"})
VALID_ARTIFACT_CATEGORIES = frozenset({"statement", "data_export", "tax", "holdings", "advice", "other"})
VALID_ARTIFACT_GATES = frozenset({"", "confirmation", "paid"})
VALID_ARTIFACT_SCOPES = frozenset({"", "account", "multi", "one"})
_ARTIFACT_FORMAT_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,15}$")


@dataclass(frozen=True)
class ArtifactSpec:
    id: str
    default: bool = True
    description: str = ""
    validator: ValidatorFn | None = None
    aliases: tuple[str, ...] = ()
    period_mode: Literal["listing", "range", "single_period"] = "range"
    cadence: Literal["daily", "monthly", "quarterly", "annual", "on_demand"] = "monthly"
    max_lookback_days: int | None = None
    max_span_days: int | None = None
    content_addressed: bool = True
    archive: bool = False
    category: Literal["statement", "data_export", "tax", "holdings", "advice", "other"] = "other"
    format: str = ""
    gate: Literal["", "confirmation", "paid"] = ""
    title: str = ""

    def __post_init__(self) -> None:
        if self.period_mode not in VALID_ARTIFACT_PERIOD_MODES:
            raise ValueError(
                f"Invalid artifact period_mode {self.period_mode!r} for {self.id!r}; "
                f"expected one of {sorted(VALID_ARTIFACT_PERIOD_MODES)}"
            )
        if self.cadence not in VALID_ARTIFACT_CADENCES:
            raise ValueError(
                f"Invalid artifact cadence {self.cadence!r} for {self.id!r}; "
                f"expected one of {sorted(VALID_ARTIFACT_CADENCES)}"
            )
        if self.category not in VALID_ARTIFACT_CATEGORIES:
            raise ValueError(
                f"Invalid artifact category {self.category!r} for {self.id!r}; "
                f"expected one of {sorted(VALID_ARTIFACT_CATEGORIES)}"
            )
        if self.format != "" and (not isinstance(self.format, str) or not _ARTIFACT_FORMAT_RE.fullmatch(self.format)):
            raise ValueError(
                f"Invalid artifact format {self.format!r} for {self.id!r}; "
                "expected '' or lowercase token matching ^[a-z0-9][a-z0-9_]{0,15}$"
            )
        if self.gate not in VALID_ARTIFACT_GATES:
            raise ValueError(
                f"Invalid artifact gate {self.gate!r} for {self.id!r}; "
                f"expected one of {sorted(VALID_ARTIFACT_GATES)}"
            )


@dataclass(frozen=True)
class AccountInfo:
    id: str
    label: str = ""
    owner: str = ""
    kind: str = ""
    currency: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AccountsRequest:
    login_timeout_s: float = 600.0
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OptionSpec:
    name: str
    type: Literal["str", "bool", "int"] = "str"
    default: str | bool | int = ""
    choices: tuple[str, ...] = ()
    help: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip() or self.name != self.name.strip():
            raise ValueError(f"Invalid option name: {self.name!r}")
        if self.type not in ("str", "bool", "int"):
            raise ValueError(f"Unsupported option type {self.type!r} for option {self.name!r}")
        if self.type == "bool":
            if not isinstance(self.default, bool):
                raise ValueError(f"Bool option {self.name!r} default must be bool, got {self.default!r}")
        elif self.type == "int":
            if isinstance(self.default, bool) or not isinstance(self.default, int):
                raise ValueError(f"Int option {self.name!r} default must be int, got {self.default!r}")
        else:
            if not isinstance(self.default, str):
                raise ValueError(f"Str option {self.name!r} default must be str, got {self.default!r}")
            if self.choices and self.default and self.default not in self.choices:
                raise ValueError(f"Default {self.default!r} for option {self.name!r} not in choices {self.choices!r}")


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    display_name: str
    target: Target
    artifacts: tuple[ArtifactSpec, ...]
    options: tuple[OptionSpec, ...] = ()
    supports_accounts: bool = False
    session_type: type[Any] | None = None

    def __post_init__(self) -> None:
        if not self.id or not _PROVIDER_ID_RE.fullmatch(self.id):
            raise ValueError(f"Invalid provider id: {self.id!r}")
        validate_target(self.target, owner=f"Provider {self.id!r}")
        if self.session_type is not None:
            if not isinstance(self.session_type, type):
                raise ValueError(f"Provider {self.id!r} session_type must be a type or None, got {self.session_type!r}")
            if getattr(self.session_type, "_is_protocol", False) and not getattr(
                self.session_type, "_is_runtime_protocol", False
            ):
                raise ValueError(
                    f"Provider {self.id!r} session_type {self.session_type.__name__!r} is a Protocol "
                    "without @runtime_checkable."
                )
        if not self.artifacts:
            raise ValueError(f"Provider {self.id!r} must declare at least one ArtifactSpec.")
        seen_arts: set[str] = set()
        for art in self.artifacts:
            if not art.id or not _ARTIFACT_ID_RE.fullmatch(art.id):
                raise ValueError(f"Provider {self.id!r} has invalid artifact id: {art.id!r}")
            if art.id in seen_arts:
                raise ValueError(f"Provider {self.id!r} declares duplicate artifact id: {art.id!r}")
            seen_arts.add(art.id)
        seen_opts: set[str] = set()
        for opt in self.options:
            if opt.name in seen_opts:
                raise ValueError(f"Provider {self.id!r} declares duplicate option name: {opt.name!r}")
            seen_opts.add(opt.name)

    @property
    def target_kind(self) -> str:
        return self.target.kind

    @property
    def runner(self) -> str:
        return "browser" if self.target.kind == "web" else self.target.kind

    @property
    def login_url(self) -> str:
        return self.target.login_url if isinstance(self.target, WebTarget) else ""

    @property
    def allowed_hosts(self) -> tuple[str, ...]:
        return self.target.allowed_hosts if isinstance(self.target, WebTarget) else ()

    def default_artifact_ids(self) -> tuple[str, ...]:
        return tuple(a.id for a in self.artifacts if a.default) or tuple(a.id for a in self.artifacts)

    def artifact_map(self) -> dict[str, ArtifactSpec]:
        return {a.id: a for a in self.artifacts}

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-serializable capability metadata (excluding validator callables)."""
        payload: dict[str, Any] = {
            "id": self.id,
            "display_name": self.display_name,
            "target_kind": self.target.kind,
            "runner": self.runner,
            "display_label": self.target.display_label,
            "target": self.target.to_dict(),
            "artifacts": [
                {
                    "id": a.id,
                    "default": bool(a.default),
                    "description": a.description,
                    "title": a.title,
                    "aliases": list(a.aliases),
                    "period_mode": a.period_mode,
                    "cadence": a.cadence,
                    "category": a.category,
                    "format": a.format,
                    "gate": a.gate,
                    "max_lookback_days": a.max_lookback_days,
                    "max_span_days": a.max_span_days,
                    "content_addressed": bool(a.content_addressed),
                    "archive": bool(a.archive),
                }
                for a in self.artifacts
            ],
            "options": [
                {
                    "name": o.name,
                    "type": o.type,
                    "default": o.default,
                    "choices": list(o.choices),
                    "help": o.help,
                }
                for o in self.options
            ],
            "supports_accounts": bool(self.supports_accounts),
        }
        if isinstance(self.target, WebTarget):
            payload["login_url"] = self.target.login_url
            payload["allowed_hosts"] = list(self.target.allowed_hosts)
        return payload

    def resolve_artifacts(self, requested: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        """Resolve requested artifact tokens (supporting `all`/`*` and `ArtifactSpec.aliases`)."""
        tokens = [t.strip().lower() for t in requested if (t or "").strip()]
        if not tokens:
            return self.default_artifact_ids()
        by_id = self.artifact_map()
        alias_map: dict[str, list[str]] = {}
        for art in self.artifacts:
            for alias in art.aliases:
                alias_map.setdefault(alias.strip().lower(), []).append(art.id)
        resolved: list[str] = []
        unknown: list[str] = []
        for tok in tokens:
            if tok in ("all", "*"):
                for aid in by_id:
                    if aid not in resolved:
                        resolved.append(aid)
                continue
            if tok in by_id:
                if tok not in resolved:
                    resolved.append(tok)
                continue
            if tok in alias_map:
                for aid in alias_map[tok]:
                    if aid not in resolved:
                        resolved.append(aid)
                continue
            unknown.append(tok)
        if unknown:
            raise ValueError(
                f"Unknown artifact(s) for provider {self.id!r}: {', '.join(unknown)}. "
                f"Supported: {', '.join(by_id)} (or all)"
            )
        return tuple(resolved)


@dataclass(frozen=True)
class FetchRequest:
    """Parameters for a single provider fetch run.

    ``confirmation_handback`` defaults to ``False`` (off): when disabled, mid-run
    confirmations never reopen or wait on the session and record outcome
    ``"not_requested"`` in ``observed.confirmations`` so consumers can still
    detect that a confirmation was encountered.
    """

    period_start: date
    period_end: date
    explicit_range: bool = False
    artifacts: tuple[str, ...] = ()
    accounts: tuple[str, ...] = ()
    options: dict[str, Any] = field(default_factory=dict)
    login_timeout_s: float = DEFAULT_LOGIN_TIMEOUT_S
    confirmation_timeout_s: float = DEFAULT_LOGIN_TIMEOUT_S
    confirmation_handback: bool = False
    include_gated_history: bool = False
    skip_existing: bool = False
    existing_keys: tuple[str, ...] = ()
    # Seconds the runner gives `provider.fetch`. A fetch that overruns by more than a short grace is
    # stopped: its staged files are kept and unfinished artifacts are reported incomplete. None means
    # no limit. Providers that wait on a portal (for example for reports to generate) should stop
    # waiting in time to hand over what they have.
    time_budget_s: float | None = None


@dataclass(frozen=True)
class Artifact:
    artifact_id: str
    path: Path
    name: str
    sha256: str
    bytes: int
    provider: str
    kind: str
    period: str
    currency: str = ""
    valid: bool = True
    error: str = ""
    observed_start: str = ""
    observed_end: str = ""
    meta: dict[str, str] = field(default_factory=dict)
    content_addressed: bool | None = None
    rows: int | None = None
    title: str = ""
    doc_type: str = ""
    category: str = ""
    scope: Literal["", "account", "multi", "one"] = ""
    account_ref: str = ""
    mask: str = ""
    product: str = ""
    facts_missing: tuple[str, ...] = ()
    reused: bool = field(default=False, compare=False)
    restricted: bool = False

    def to_manifest_dict(self) -> dict[str, Any]:
        """Serialize artifact metadata using a portable path relative to `manifest.json`.

        Per-file runtime facts (`title`, `doc_type`, `category`, `scope`, `account_ref`, `mask`, `currency`, `product`)
        are emitted alongside legacy `rel`/`kind`, which remain for compatibility and are not used for placement.
        """
        out: dict[str, Any] = {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "path": self.name,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "provider": self.provider,
            "kind": self.kind,
            "period": self.period,
            "valid": self.valid,
        }
        for key in (
            "currency",
            "error",
            "observed_start",
            "observed_end",
            "title",
            "doc_type",
            "category",
            "scope",
            "account_ref",
            "mask",
            "product",
        ):
            val = getattr(self, key)
            if val:
                out[key] = val
        if self.reused:
            out["reused"] = True
        if self.restricted:
            out["restricted"] = True
        if self.facts_missing:
            out["facts_missing"] = list(self.facts_missing)
        if self.content_addressed is not None:
            out["content_addressed"] = self.content_addressed
        if self.rows is not None:
            out["rows"] = self.rows
        if self.meta:
            out["meta"] = dict(self.meta)
            rel = self.meta.get("rel")
            if rel:
                out["rel"] = rel
        return out


@dataclass(frozen=True)
class FetchResult:
    provider: str
    status: Literal[
        "ok",
        "empty",
        "partial",
        "login_timeout",
        "login_required",
        "window_closed",
        "host_busy",
        "error",
    ]
    stage_dir: Path | None
    manifest_path: Path | None
    artifacts: tuple[Artifact, ...] = ()
    skipped: tuple[dict[str, str], ...] = ()
    errors: tuple[str, ...] = ()
    timings_s: dict[str, float] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    coverage: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "empty")


@dataclass(frozen=True)
class SinkResult:
    """Set details["retain_stage"] to True when success still requires the staged originals."""

    sink_id: str
    ok: bool
    status: str
    delivered: tuple[str, ...] = ()
    failed: tuple[dict[str, str], ...] = ()
    skipped: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sink": self.sink_id,
            "ok": self.ok,
            "status": self.status,
            "delivered": list(self.delivered),
            "skipped": list(self.skipped),
            "failed": list(self.failed),
            "details": dict(self.details),
        }


# ---------------------------------------------------------------------------
# Provider & Sink protocols
# ---------------------------------------------------------------------------


@runtime_checkable
class Provider(Protocol[TSession]):
    spec: ProviderSpec

    async def is_logged_in(self, session: TSession) -> bool: ...
    async def fetch(self, session: TSession, req: FetchRequest, stage: Stage) -> None: ...
    async def logoff(self, session: TSession) -> None: ...


@runtime_checkable
class AccountsProvider(Provider[TSession], Protocol):
    async def accounts(self, session: TSession, req: AccountsRequest) -> list[AccountInfo]: ...


@runtime_checkable
class TargetResolvingProvider(Provider[TSession], Protocol):
    def resolve_target(self, req: FetchRequest | AccountsRequest) -> Target: ...


@runtime_checkable
class AccountValidatingProvider(Provider[TSession], Protocol):
    """Optional provider protocol for strict account-filter validation before session launch."""

    def validate_accounts(self, accounts: tuple[str, ...]) -> None: ...


WebProvider = Provider[Page]


@runtime_checkable
class Sink(Protocol):
    id: str

    def validate_config(self, config: Mapping[str, str] | None = None) -> None: ...
    def deliver(
        self,
        manifest_path: Path,
        *,
        config: Mapping[str, str] | None = None,
        dry_run: bool = False,
    ) -> SinkResult: ...


# ---------------------------------------------------------------------------
# Date range resolution
# ---------------------------------------------------------------------------


def _parse_date(raw: str, flag: str) -> date:
    text = (raw or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Invalid {flag} {raw!r}; expected YYYY-MM-DD or DD/MM/YYYY.")


def resolve_date_range(
    *,
    month_str: str = "",
    date_from_str: str = "",
    date_to_str: str = "",
    today: date | None = None,
) -> tuple[date, date, bool]:
    """Resolve CLI/service period arguments into `(period_start, period_end, is_explicit_range)`."""
    if month_str and (date_from_str or date_to_str):
        raise ValueError("Cannot combine --month with --from / --to.")
    if date_to_str and not date_from_str:
        raise ValueError("--to requires --from.")
    if date_from_str:
        start = _parse_date(date_from_str, "--from")
        end = _parse_date(date_to_str, "--to") if date_to_str else (today or date.today())
        if start > end:
            raise ValueError(f"--from ({start.isoformat()}) must be on or before --to ({end.isoformat()}).")
        return start, end, True
    if month_str:
        cleaned_month = month_str.strip()
        if not re.fullmatch(r"\d{4}-\d{2}", cleaned_month):
            raise ValueError(f"Invalid --month {month_str!r}; expected YYYY-MM.")
        y, m = int(cleaned_month[:4]), int(cleaned_month[5:7])
        if not (1 <= m <= 12):
            raise ValueError(f"Invalid --month {month_str!r}; month must be 01..12.")
        return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1]), False
    d = today or date.today()
    end = d.replace(day=1) - timedelta(days=1)
    return end.replace(day=1), end, False
