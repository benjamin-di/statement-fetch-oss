"""Core public protocols, dataclasses, typed errors, and date-range parsing for `statement-fetch`."""
from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from ._staging import Stage

API_VERSION = 1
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


class DownloadMismatchError(RuntimeError):
    """Raised when a downloaded file does not match the expected suffix or constraints."""


class WindowClosedError(RuntimeError):
    """Raised when the browser window is closed before sign-in completes."""


class LoginTimeoutError(TimeoutError):
    """Raised when human login does not complete within `login_timeout_s`."""


class DuplicatePluginError(RuntimeError):
    """Raised when two plugins register the same provider or sink ID."""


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


@runtime_checkable
class Host(Protocol):
    name: str

    async def open(self, url: str, *, allowed_hosts: tuple[str, ...]) -> Page: ...
    async def close(self) -> None: ...


@runtime_checkable
class HostPlugin(Protocol):
    """Pluggable browser host factory registered via `statement_fetch.hosts` entry points."""

    id: str

    def validate_config(self, config: Mapping[str, str] | None = None) -> None: ...
    def create(self, config: Mapping[str, str] | None = None) -> Host: ...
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
    currency: str = ""
    error: str = ""


ValidatorFn = Callable[[Path], ValidationResult]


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
    login_url: str
    allowed_hosts: tuple[str, ...]
    artifacts: tuple[ArtifactSpec, ...]
    options: tuple[OptionSpec, ...] = ()
    supports_accounts: bool = False

    def __post_init__(self) -> None:
        if not self.id or not _PROVIDER_ID_RE.fullmatch(self.id):
            raise ValueError(f"Invalid provider id: {self.id!r}")
        if not self.allowed_hosts:
            raise ValueError(f"Provider {self.id!r} must declare non-empty allowed_hosts.")
        for h in self.allowed_hosts:
            if not is_valid_host(h):
                raise ValueError(f"Provider {self.id!r} has invalid allowed_host: {h!r}")
        if not self.login_url or self.login_url.startswith(("about:", "data:", "blob:")) or not allowed_document_url(
            self.login_url, hosts=self.allowed_hosts
        ):
            raise ValueError(
                f"Provider {self.id!r} login_url {self.login_url!r} is not an allowed HTTPS/loopback URL on {self.allowed_hosts!r}"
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

    def default_artifact_ids(self) -> tuple[str, ...]:
        return tuple(a.id for a in self.artifacts if a.default) or tuple(a.id for a in self.artifacts)

    def artifact_map(self) -> dict[str, ArtifactSpec]:
        return {a.id: a for a in self.artifacts}

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-serializable capability metadata (excluding validator callables)."""
        return {
            "id": self.id,
            "display_name": self.display_name,
            "login_url": self.login_url,
            "allowed_hosts": list(self.allowed_hosts),
            "artifacts": [
                {
                    "id": a.id,
                    "default": bool(a.default),
                    "description": a.description,
                    "aliases": list(a.aliases),
                    "period_mode": a.period_mode,
                    "cadence": a.cadence,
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
    period_start: date
    period_end: date
    explicit_range: bool = False
    artifacts: tuple[str, ...] = ()
    accounts: tuple[str, ...] = ()
    options: dict[str, Any] = field(default_factory=dict)
    login_timeout_s: float = 600.0
    skip_existing: bool = False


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

    def to_manifest_dict(self) -> dict[str, Any]:
        """Serialize artifact metadata using a portable path relative to `manifest.json`."""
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
        for key in ("currency", "error", "observed_start", "observed_end"):
            val = getattr(self, key)
            if val:
                out[key] = val
        if self.meta:
            out["meta"] = dict(self.meta)
        return out


@dataclass(frozen=True)
class FetchResult:
    provider: str
    status: Literal["ok", "empty", "partial", "login_timeout", "window_closed", "error"]
    stage_dir: Path | None
    manifest_path: Path | None
    artifacts: tuple[Artifact, ...] = ()
    skipped: tuple[dict[str, str], ...] = ()
    errors: tuple[str, ...] = ()
    timings_s: dict[str, float] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "empty")


@dataclass(frozen=True)
class SinkResult:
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
class Provider(Protocol):
    spec: ProviderSpec

    async def is_logged_in(self, page: Page) -> bool: ...
    async def fetch(self, page: Page, req: FetchRequest, stage: Stage) -> None: ...
    async def logoff(self, page: Page) -> None: ...


@runtime_checkable
class AccountsProvider(Provider, Protocol):
    async def accounts(self, page: Page, req: AccountsRequest) -> list[AccountInfo]: ...


@runtime_checkable
class TargetResolvingProvider(Provider, Protocol):
    def resolve_target(self, req: FetchRequest | AccountsRequest) -> tuple[str, tuple[str, ...]]: ...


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
