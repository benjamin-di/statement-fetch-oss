"""Android host plugin (`AgentDeviceHost`, `AgentDeviceHostPlugin`).

Pure-stdlib async subprocess wrapper over `agent-device` + `adb`.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import errno
import json
import logging
import os
import posixpath
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    _fcntl = None  # type: ignore[assignment]

from ._contracts import (
    DownloadRefusedError,
    ConfirmationInputBlockedError,
    DownloadTimeoutError,
    HostBusyError,
    Provider,
    SessionClosedError,
)
from ._diagnostics import DiagnosticRecorder, redact_multiline_snapshot, redact_text, summarize_ui_snapshot
from ._staging import sanitize_filename

# Set while a diagnostic probe runs: its successful commands are not recorded as steps, so
# repeated wait samples cannot evict the navigation trail from the bounded step ring.
# A ContextVar (not a session flag) keeps concurrently running tasks, e.g. a share-sheet
# watcher tapping during a wait, recorded as usual.
_QUIET_DIAGNOSTIC_CMDS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "statement_fetch_quiet_diagnostic_cmds", default=False
)

log = logging.getLogger("statement-fetch.agent-device")

_STATEMENT_SINK_DIR = "/sdcard/Download/StatementSink"
DEFAULT_PHONE_DOWNLOAD_DIRS: tuple[str, ...] = (
    _STATEMENT_SINK_DIR,
    "/sdcard/Download",
    "/sdcard/Documents",
)
_PARTIAL_SUFFIXES = frozenset({".crdownload", ".tmp", ".part", ".download", ".pending"})
_DEFAULT_LOGIN_POLL_INTERVAL = 2.5
_REQUIRED_PACKAGES_ENV = "STATEMENT_FETCH_ANDROID_REQUIRED_PACKAGES"
_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ANDROID_PACKAGE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+$")
_LOGCAT_TS_RE = re.compile(r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$")
_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z][A-Za-z0-9]{0,9}$")
_LOGCAT_SYSTEM_TAGS: tuple[str, ...] = (
    "ActivityTaskManager",
    "DownloadManager",
    "StatementSink",
    "IntentResolver",
    "NotificationManager",
)
_LOGCAT_MAX_LINES = 400
_DEBUG_LOGCAT_TIMEOUT_S = 4.0
_DEBUG_STORAGE_TIMEOUT_S = 2.5
# Framework activities such as ResolverActivity use the literal package "android".
_FOCUS_PKG_RE = re.compile(
    r"(?:mCurrentFocus|mFocusedApp|mResumedActivity|topResumedActivity)=.*?"
    r"\b(android|[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)+)/([A-Za-z0-9_.$]*)"
)


@dataclass(frozen=True)
class AndroidTarget:
    """Android application target (implements public `Target` protocol)."""

    package: str
    activity: str = ""
    expected_packages: tuple[str, ...] = ()
    kind: Literal["android"] = "android"
    # Refuse to launch while a scrcpy mirror streams (some apps hang on splash under a virtual display).
    refuse_active_mirror: bool = False

    def __post_init__(self) -> None:
        if self.kind != "android":
            raise ValueError(f"AndroidTarget.kind must be 'android', got {self.kind!r}")
        if not isinstance(self.package, str) or not _ANDROID_PACKAGE_RE.fullmatch(self.package):
            raise ValueError(f"Invalid Android package name: {self.package!r}")
        if not isinstance(self.activity, str) or (
            self.activity
            and (self.activity != self.activity.strip() or any(ord(c) < 32 or c.isspace() for c in self.activity))
        ):
            raise ValueError(f"Invalid Android activity name: {self.activity!r}")
        for pkg in self.expected_packages:
            if not isinstance(pkg, str) or (pkg != "android" and not _ANDROID_PACKAGE_RE.fullmatch(pkg)):
                raise ValueError(f"Invalid Android expected_package name: {pkg!r}")

    @property
    def display_label(self) -> str:
        return self.package

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "package": self.package,
            "activity": self.activity,
            "expected_packages": list(self.expected_packages),
            "refuse_active_mirror": self.refuse_active_mirror,
        }


@runtime_checkable
class AndroidDevice(Protocol):
    """Async Android device session protocol."""

    async def current_package(self) -> str: ...
    async def current_activity(self) -> str: ...
    async def snapshot(self) -> str: ...
    async def tap(
        self,
        selector: str,
        *,
        timeout_ms: int = 10_000,
        count: int = 1,
        interval_ms: int | None = None,
    ) -> None: ...
    async def tap_point(self, x: int, y: int) -> None: ...
    async def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None: ...
    async def screenshot(self) -> bytes: ...
    async def active_mirror_present(self) -> bool: ...
    async def fill(self, selector: str, value: str, *, timeout_ms: int = 10_000) -> None: ...
    async def scroll(self, direction: str = "down", amount: int = 1) -> None: ...
    async def back(self) -> None: ...
    async def reopen_app(self) -> None: ...
    async def open_deep_link(self, url: str) -> None: ...
    async def wait_for(self, text_or_selector: str, *, timeout_ms: int = 15_000) -> None: ...
    async def sleep(self, seconds: float) -> None: ...
    async def pull_download(
        self,
        trigger: Callable[[], Awaitable[Any]],
        *,
        suffixes: tuple[str, ...] = (),
        timeout_s: float = 30.0,
        cleanup: bool = True,
        refusal_check: Callable[[str], str | None] | None = None,
    ) -> Path: ...


AndroidProvider = Provider[AndroidDevice]


_DEEP_LINK_RE = re.compile(r"([a-z][a-z0-9+.-]{1,31})://[A-Za-z0-9._~!$&'()*+,;=:@/?%-]{1,512}")
_DEEP_LINK_DENIED_SCHEMES = frozenset({"http", "https", "file", "content", "intent", "javascript", "data"})


def _default_lock_dir() -> tuple[Path, bool]:
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        uid_dir = Path(f"/run/user/{getuid()}")
        if uid_dir.is_dir() and os.access(uid_dir, os.W_OK):
            return uid_dir, False
    return Path(tempfile.gettempdir()), True


def _safe_lock_name(serial: str, *, include_uid: bool = False) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", (serial or "default").strip()) or "default"
    getuid = getattr(os, "getuid", None)
    if include_uid and callable(getuid):
        return f"sf-android-{getuid()}-{cleaned}.lock"
    return f"sf-android-{cleaned}.lock"


def _parse_devices_json(raw: str) -> list[dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        for key in ("devices", "items"):
            val = data.get(key)
            if isinstance(val, list):
                return [d for d in val if isinstance(d, dict)]
        inner = data.get("data")
        if isinstance(inner, dict) and isinstance(inner.get("devices"), list):
            return [d for d in inner["devices"] if isinstance(d, dict)]
    return []


def _device_serial(entry: dict[str, Any]) -> str:
    for key in ("serial", "id", "udid", "deviceId"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _device_claimed_by(entry: dict[str, Any]) -> str:
    for key in ("claimedBy", "claimed_by", "session"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict) and val:
            for subkey in ("session", "id", "owner", "workspace"):
                subval = val.get(subkey)
                if isinstance(subval, str) and subval.strip():
                    return subval.strip()
            return "active-session"
    return ""


def _is_android_entry(entry: dict[str, Any]) -> bool:
    platform = str(entry.get("platform") or "").strip().lower()
    return not platform or platform == "android"


def _find_device_entry(devices: list[dict[str, Any]], serial: str) -> dict[str, Any] | None:
    android_devices = [entry for entry in devices if _is_android_entry(entry)]
    if serial:
        for entry in android_devices:
            if _device_serial(entry) == serial:
                return entry
        return None
    return android_devices[0] if android_devices else None


def _parse_sessions_json(raw: str) -> list[dict[str, Any] | str]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(data, list):
        return [s for s in data if isinstance(s, (dict, str))]
    if isinstance(data, dict):
        for key in ("sessions", "items"):
            val = data.get(key)
            if isinstance(val, list):
                return [s for s in val if isinstance(s, (dict, str))]
        inner = data.get("data")
        if isinstance(inner, list):
            return [s for s in inner if isinstance(s, (dict, str))]
        if isinstance(inner, dict):
            for key in ("sessions", "items"):
                val = inner.get(key)
                if isinstance(val, list):
                    return [s for s in val if isinstance(s, (dict, str))]
    return []


def _session_entry_name(entry: dict[str, Any] | str) -> str:
    if isinstance(entry, str):
        return entry.strip()
    for key in ("name", "session", "id", "sessionId"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _session_entry_serial(entry: dict[str, Any] | str) -> str:
    if not isinstance(entry, dict):
        return ""
    for key in ("serial", "deviceSerial", "deviceId", "udid"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            sub = _device_serial(val)
            if sub:
                return sub
    dev_val = entry.get("device")
    if isinstance(dev_val, dict):
        sub = _device_serial(dev_val)
        if sub:
            return sub
    # Real `agent-device session list --json` emits {"name": ..., "device": "<model>", "id": "<adb-serial>"}.
    has_explicit_name = any(
        isinstance(entry.get(k), str) and str(entry.get(k)).strip() for k in ("name", "session", "sessionId")
    )
    if has_explicit_name:
        id_val = entry.get("id")
        if isinstance(id_val, str) and id_val.strip():
            return id_val.strip()
    if isinstance(dev_val, str) and dev_val.strip() and "id" not in entry:
        return dev_val.strip()
    return ""


def _redact_phone_path(remote_path: str, phone_dirs: tuple[str, ...]) -> str:
    """Redact sensitive tokens/IBANs/long digits in a phone path while preserving directory + extension."""
    norm_path = posixpath.normpath(remote_path)
    matched_dir = ""
    for folder in sorted(phone_dirs, key=lambda d: len(posixpath.normpath(d)), reverse=True):
        norm_dir = posixpath.normpath(folder).rstrip("/")
        if norm_dir and norm_path.startswith(norm_dir + "/"):
            matched_dir = norm_dir
            break
    if not matched_dir:
        base = posixpath.basename(norm_path)
        stem, ext = posixpath.splitext(base)
        if ext and _SAFE_EXT_RE.fullmatch(ext):
            return f"{redact_text(stem, max_len=120)}{ext}"
        return redact_text(base, max_len=120)
    rel = posixpath.relpath(norm_path, matched_dir)
    redacted_segs: list[str] = []
    for seg in rel.split("/"):
        stem, ext = posixpath.splitext(seg)
        if ext and _SAFE_EXT_RE.fullmatch(ext):
            redacted_segs.append(f"{redact_text(stem, max_len=120)}{ext}")
        else:
            redacted_segs.append(redact_text(seg, max_len=120))
    return f"{matched_dir}/{'/'.join(redacted_segs)}"


def _is_screen_awake(dumpsys_power: str) -> bool:
    text = dumpsys_power or ""
    if re.search(r"mWakefulness\s*=\s*Awake", text, re.IGNORECASE):
        return True
    if re.search(r"Display Power:\s*state\s*=\s*ON", text, re.IGNORECASE):
        return True
    if re.search(r"mScreenOn\s*=\s*true", text, re.IGNORECASE):
        return True
    return False


def _has_active_scrcpy_display(dumpsys_display: str) -> bool:
    """Return True when `adb shell dumpsys display` reports an active scrcpy virtual display.

    An idle `scrcpy.Server` process or an empty `VirtualDisplayAdapter` section does NOT count.
    """
    text = dumpsys_display or ""
    if "scrcpy" not in text.lower():
        return False
    in_scrcpy_block = False
    block_off = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        low = line.lower()
        if "displaydeviceinfo{" in low or "displayinfo{" in low:
            if "scrcpy" in low and ("virtual" in low or "type virtual" in low):
                if re.search(r"\bstate\s*=?\s*off\b", low):
                    continue
                return True
        if "virtualdisplaydevice" in low:
            in_scrcpy_block = "scrcpy" in low
            block_off = False
            continue
        if in_scrcpy_block:
            if not line or re.match(r"^[A-Z][A-Za-z0-9]+Adapter\b", line):
                if not block_off:
                    return True
                in_scrcpy_block = False
                block_off = False
                continue
            if re.search(r"\b(?:mdisplaystate|mstate|state)\s*=\s*off\b", low):
                block_off = True
            elif re.search(r"\b(?:mdisplaystate|mstate|state)\s*=\s*on\b", low):
                return True
        elif "mname=scrcpy" in low or ('uniqueid="virtual:' in low and "scrcpy" in low):
            in_scrcpy_block = True
            block_off = False
    if in_scrcpy_block and not block_off:
        return True
    return False


def _validate_non_negative_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Invalid {field_name} (expected non-negative int): {value!r}")
    return value


async def _run_subprocess_async(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    label = " ".join(Path(cmd[0]).name if i == 0 else part for i, part in enumerate(cmd[:3]))
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=max(1.0, float(timeout_s)))
    except (asyncio.TimeoutError, TimeoutError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        raise TimeoutError(f"Command timed out after {timeout_s}s: {label}") from None
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _run_subprocess_sync(cmd: list[str], *, timeout_s: float = 15.0) -> tuple[int, str, str]:
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=max(1.0, float(timeout_s)),
        check=False,
    )
    return int(res.returncode), res.stdout or "", res.stderr or ""


class AgentDeviceSession:
    """Async `AndroidDevice` implementation backed by `agent-device` + `adb`."""

    def __init__(
        self,
        *,
        session_id: str,
        serial: str,
        download_dir: Path,
        adb_exe: str = "adb",
        agent_device_exe: str = "agent-device",
        phone_download_dirs: tuple[str, ...] = DEFAULT_PHONE_DOWNLOAD_DIRS,
        poll_interval: float = 0.25,
        login_poll_interval: float = _DEFAULT_LOGIN_POLL_INTERVAL,
        allowed_packages: frozenset[str] = frozenset(),
        package: str = "",
        activity: str | None = None,
        diagnostics: DiagnosticRecorder | None = None,
        debug_dir: Path | None = None,
    ) -> None:
        self.session_id = session_id
        self.serial = serial
        self.package = package
        self.activity = activity
        self.allowed_packages = frozenset(allowed_packages)
        self._download_dir = Path(download_dir)
        self._download_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._adb_exe = adb_exe
        self._agent_device_exe = agent_device_exe
        self._phone_download_dirs = tuple(phone_download_dirs) or DEFAULT_PHONE_DOWNLOAD_DIRS
        self._statement_sink_only = "io.github.statementfetch.sink" in self.allowed_packages
        self._pending_statement: tuple[Path, str] | None = None
        self._poll_interval = max(0.02, float(poll_interval))
        self._login_poll_interval = max(0.05, float(login_poll_interval))
        self._dl_seq = 0
        self._shot_seq = 0
        self._diagnostics: DiagnosticRecorder | None = diagnostics
        self._debug_dir: Path | None = Path(debug_dir) if debug_dir is not None else None
        self._ad_lock = asyncio.Lock()
        self.download_probe_interval_s: float = 1.5
        self.download_probe_dense_window_s: float = 20.0
        self.download_probe_sparse_interval_s: float = 10.0
        self._download_probe_timeout_s: float = 5.0
        self._debug_snapshots: deque[tuple[str, str]] = deque(maxlen=6)
        self._debug_screenshots: deque[tuple[str, bytes]] = deque(maxlen=4)
        self._started_wall_time: str = datetime.now().strftime("%m-%d %H:%M:%S.000")
        self._initial_phone_files: dict[str, set[str]] | None = None
        self._handback_active: bool = False

    def _check_input_allowed(self, action: str = "input") -> None:
        if self._handback_active:
            raise ConfirmationInputBlockedError(f"Refused {action} while confirmation hand-back is active.")

    def attach_diagnostics(self, recorder: DiagnosticRecorder | None) -> None:
        self._diagnostics = recorder

    def debug_snapshots(self) -> dict[str, str]:
        """Return the last 6 raw UI probe snapshots captured during download waits."""
        out: dict[str, str] = {}
        for idx, (label, text) in enumerate(self._debug_snapshots, start=1):
            key = label if label not in out else f"{label}-{idx}"
            out[key] = text
        return out

    def debug_screenshots(self) -> dict[str, bytes]:
        """Return the last 4 host-local fallback screenshots captured by the flight recorder."""
        out: dict[str, bytes] = {}
        for idx, (label, raw) in enumerate(self._debug_screenshots, start=1):
            key = label if label not in out else f"{label}-{idx}"
            out[key] = raw
        return out

    def _save_host_local_screenshot(self, label: str, png_bytes: bytes) -> None:
        """Persist a screenshot ONLY into the configured host-local debug dir (0o600, never uploaded)."""
        if self._diagnostics is None or self._debug_dir is None or not png_bytes:
            return
        target_dir = self._debug_dir
        if target_dir.is_symlink():
            return
        try:
            target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(target_dir, 0o700)
            safe_label = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("._-")[:48] or "shot"
            dest = target_dir / f"{safe_label}.png"
            tmp = target_dir / f".{safe_label}.{os.getpid()}.{secrets.token_hex(4)}.part"
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(tmp), flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(png_bytes)
                os.chmod(tmp, 0o600)
                tmp.replace(dest)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        except Exception as exc:
            log.debug("failed to save host-local debug screenshot %s: %s", label, exc)

    async def _list_one_phone_dir(self, folder: str, *, timeout_s: float) -> tuple[str, set[str] | None]:
        q_folder = shlex.quote(folder)
        try:
            rc, out, _err = await _run_subprocess_async(
                self._adb_cmd("shell", f"if [ -d {q_folder} ]; then find {q_folder} -maxdepth 2 -type f; fi"),
                timeout_s=timeout_s,
            )
        except Exception as exc:
            log.debug("android storage listing failed for %s: %s", folder, exc)
            return folder, None
        if rc != 0:
            log.debug("android storage listing rc=%d for %s", rc, folder)
            return folder, None
        files: set[str] = set()
        for line in out.splitlines():
            p = line.strip()
            if p.startswith("/") and self._is_within_phone_dir(p, folder):
                files.add(posixpath.normpath(p))
        return folder, files

    async def _list_phone_download_dirs(
        self,
        *,
        timeout_s: float = _DEBUG_STORAGE_TIMEOUT_S,
    ) -> dict[str, set[str]] | None:
        """Best-effort concurrent per-directory listing of phone download directories; returns None if all fail."""
        results = await asyncio.gather(
            *(self._list_one_phone_dir(folder, timeout_s=timeout_s) for folder in self._phone_download_dirs),
            return_exceptions=True,
        )
        per_dir: dict[str, set[str]] = {}
        any_ok = False
        for item in results:
            if isinstance(item, BaseException):
                continue
            folder, files = item
            if files is not None:
                any_ok = True
                per_dir[folder] = files
        return per_dir if any_ok else None

    async def _capture_flight_recorder_baseline(self) -> None:
        """Best-effort capture of device wall clock and initial download directory listing."""
        try:
            rc, out, _err = await _run_subprocess_async(
                self._adb_cmd("shell", "date '+%m-%d %H:%M:%S.000'"),
                timeout_s=4.0,
            )
            ts = (out or "").strip()
            if rc == 0 and _LOGCAT_TS_RE.fullmatch(ts):
                self._started_wall_time = ts
        except Exception as exc:
            log.debug("android baseline clock capture failed: %s", exc)
        try:
            listed = await self._list_phone_download_dirs(timeout_s=4.0)
            if listed is not None:
                self._initial_phone_files = dict(listed)
        except Exception as exc:
            log.debug("android baseline storage capture failed: %s", exc)

    async def _capture_logcat_artifact(self) -> str | None:
        try:
            rc, out, _err = await _run_subprocess_async(
                self._adb_cmd("logcat", "-d", "-t", self._started_wall_time, "-v", "threadtime"),
                timeout_s=_DEBUG_LOGCAT_TIMEOUT_S,
            )
            if rc == 0 and out:
                dotted_pkgs = [pkg for pkg in sorted(self.allowed_packages) if "." in pkg]
                match_terms = (*dotted_pkgs, *_LOGCAT_SYSTEM_TAGS)
                matched = [line for line in out.splitlines() if any(term in line for term in match_terms)]
                if matched:
                    redacted = redact_multiline_snapshot(
                        "\n".join(matched[-_LOGCAT_MAX_LINES:]),
                        max_lines=_LOGCAT_MAX_LINES,
                    )
                    if redacted:
                        return redacted
        except Exception as exc:
            log.debug("android debug_artifacts logcat capture failed: %s", exc)
        return None

    async def _capture_storage_diff_artifact(self) -> str | None:
        if self._initial_phone_files is None:
            return None
        try:
            current_by_dir = await self._list_phone_download_dirs(timeout_s=_DEBUG_STORAGE_TIMEOUT_S)
            if current_by_dir is not None:
                shared_dirs = [d for d in self._phone_download_dirs if d in self._initial_phone_files and d in current_by_dir]
                if not shared_dirs:
                    return None
                initial_all: set[str] = set()
                current_all: set[str] = set()
                for folder in shared_dirs:
                    initial_all.update(self._initial_phone_files[folder])
                    current_all.update(current_by_dir[folder])
                added = sorted(
                    _redact_phone_path(p, self._phone_download_dirs) for p in sorted(current_all - initial_all)
                )
                removed = sorted(
                    _redact_phone_path(p, self._phone_download_dirs) for p in sorted(initial_all - current_all)
                )
                payload = {
                    "dirs": shared_dirs,
                    "added": added,
                    "removed": removed,
                    "current_count": len(current_all),
                }
                return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        except Exception as exc:
            log.debug("android debug_artifacts storage diff failed: %s", exc)
        return None

    async def debug_artifacts(self) -> dict[str, str]:
        """Collect bounded, redacted host-local debug artifacts concurrently (`logcat.txt`, `storage-diff.json`)."""
        logcat_res, storage_res = await asyncio.gather(
            self._capture_logcat_artifact(),
            self._capture_storage_diff_artifact(),
            return_exceptions=True,
        )
        artifacts: dict[str, str] = {}
        if isinstance(logcat_res, str) and logcat_res:
            artifacts["logcat.txt"] = logcat_res
        if isinstance(storage_res, str) and storage_res:
            artifacts["storage-diff.json"] = storage_res
        return artifacts

    def _adb_cmd(self, *args: str) -> list[str]:
        cmd = [self._adb_exe]
        if self.serial:
            cmd.extend(["-s", self.serial])
        cmd.extend(args)
        return cmd

    def _ad_cmd(self, *args: str) -> list[str]:
        cmd = [self._agent_device_exe, *args, "--session", self.session_id]
        if self.serial:
            cmd.extend(["--serial", self.serial])
        return cmd

    async def _run_checked(
        self,
        cmd: list[str],
        *,
        timeout_s: float = 30.0,
        diag_label: str = "",
    ) -> str:
        label = diag_label or " ".join(Path(cmd[0]).name if i == 0 else part for i, part in enumerate(cmd[:3]))
        t0 = time.monotonic()
        try:
            rc, out, err = await _run_subprocess_async(cmd, timeout_s=timeout_s)
        except TimeoutError:
            ms = round((time.monotonic() - t0) * 1000)
            msg = f"Command timed out after {timeout_s}s: {label}"
            log.warning("android cmd %s raised TimeoutError (%dms)", label, ms)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "android_cmd",
                    detail=f"{label} (TimeoutError: {redact_text(msg, max_len=80)})",
                    ok=False,
                    duration_ms=ms,
                )
            raise TimeoutError(msg) from None
        except Exception as exc:
            ms = round((time.monotonic() - t0) * 1000)
            log.warning("android cmd %s raised %s (%dms)", label, exc.__class__.__name__, ms)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "android_cmd",
                    detail=f"{label} ({exc.__class__.__name__}: {redact_text(str(exc), max_len=80)})",
                    ok=False,
                    duration_ms=ms,
                )
            raise
        ms = round((time.monotonic() - t0) * 1000)
        if rc != 0:
            detail = (err or out).strip() or f"exit code {rc}"
            log.warning("android cmd %s failed rc=%d (%dms): %s", label, rc, ms, redact_text(detail, max_len=120))
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "android_cmd",
                    detail=f"{label} rc={rc}: {redact_text(detail, max_len=80)}",
                    ok=False,
                    duration_ms=ms,
                )
            raise RuntimeError(f"Command failed ({label}): {detail}")
        log.debug("android cmd %s ok (%dms)", label, ms)
        if self._diagnostics is not None and not _QUIET_DIAGNOSTIC_CMDS.get():
            self._diagnostics.record("android_cmd", detail=label, duration_ms=ms)
        return out

    async def _run_ad_checked(
        self,
        *args: str,
        timeout_s: float = 30.0,
        diag_label: str = "",
    ) -> str:
        async with self._ad_lock:
            return await self._run_checked(self._ad_cmd(*args), timeout_s=timeout_s, diag_label=diag_label)

    async def _query_focus(self) -> tuple[str, str]:
        for args in (
            ("shell", "dumpsys", "window", "displays"),
            ("shell", "dumpsys", "activity", "activities"),
            ("shell", "dumpsys", "window", "windows"),
        ):
            rc, out, _err = await _run_subprocess_async(
                self._adb_cmd(*args),
                timeout_s=15.0,
            )
            if rc == 0:
                m = _FOCUS_PKG_RE.search(out)
                if m:
                    return m.group(1), m.group(2)
        return "", ""

    async def _current_focus(self) -> str:
        pkg, activity = await self._query_focus()
        if pkg and activity:
            return f"{pkg}/{activity}"
        return pkg

    async def current_package(self) -> str:
        t0 = time.monotonic()
        pkg, _activity = await self._query_focus()
        ms = round((time.monotonic() - t0) * 1000)
        log.debug("android current_package=%r (%dms)", pkg, ms)
        if self._diagnostics is not None and not _QUIET_DIAGNOSTIC_CMDS.get():
            self._diagnostics.record("current_package", detail=pkg or "(none)", duration_ms=ms)
        return pkg

    async def current_activity(self) -> str:
        t0 = time.monotonic()
        _pkg, raw_activity = await self._query_focus()
        activity = raw_activity.rsplit("/", 1)[-1] if raw_activity else ""
        ms = round((time.monotonic() - t0) * 1000)
        log.debug("android current_activity=%r (%dms)", activity, ms)
        if self._diagnostics is not None and not _QUIET_DIAGNOSTIC_CMDS.get():
            self._diagnostics.record("current_activity", detail=activity or "(none)", duration_ms=ms)
        return activity

    async def active_mirror_present(self) -> bool:
        """Return True when `adb shell dumpsys display` shows an active scrcpy virtual display."""
        rc, out, _err = await _run_subprocess_async(
            self._adb_cmd("shell", "dumpsys", "display"),
            timeout_s=15.0,
        )
        if rc != 0:
            return False
        return _has_active_scrcpy_display(out)

    async def wait_for_login(
        self,
        check_logged_in: Callable[[], Awaitable[bool]],
        *,
        display_name: str,
        timeout_s: float,
        poll_interval: float,
        on_waiting: Callable[[], None],
        is_post_login_url: Callable[[str], bool] | None = None,
    ) -> bool:
        """Throttled Android login waiter satisfying `LoginWaiter`.

        Polls at `max(poll_interval, self._login_poll_interval)` (default ~2.5s) and checks
        `current_package()` before invoking `check_logged_in()` so UIAutomator `snapshot()`
        does not thrash while the user enters their passcode over the camera live view.
        """
        _ = (display_name, is_post_login_url)
        effective_interval = max(float(poll_interval or 0.0), self._login_poll_interval)
        deadline = time.monotonic() + max(0.5, float(timeout_s))

        async def _probe_once(remaining_s: float) -> bool:
            if self.allowed_packages:
                pkg = await asyncio.wait_for(self.current_package(), timeout=min(15.0, max(0.5, remaining_s)))
                if pkg not in self.allowed_packages:
                    log.debug("login poll skipped snapshot: foreground package %r not in allowed_packages", pkg)
                    return False
            return bool(await asyncio.wait_for(check_logged_in(), timeout=min(15.0, max(0.5, remaining_s))))

        try:
            if await _probe_once(deadline - time.monotonic()):
                return True
        except (asyncio.CancelledError, SessionClosedError):
            raise
        except (asyncio.TimeoutError, Exception) as exc:
            log.debug("initial Android is_logged_in probe error: %s", exc)

        on_waiting()
        warned_errors: set[str] = set()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(effective_interval, max(0.05, remaining)))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                if await _probe_once(remaining):
                    return True
            except (asyncio.CancelledError, SessionClosedError):
                raise
            except (asyncio.TimeoutError, Exception) as exc:
                err_desc = f"{exc.__class__.__name__}: {exc}" if str(exc) else exc.__class__.__name__
                if err_desc not in warned_errors:
                    warned_errors.add(err_desc)
                    log.warning("is_logged_in raised %s during Android login poll", err_desc)
                else:
                    log.debug("transient is_logged_in error during Android login poll: %s", exc)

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
    ) -> bool:
        """Throttled Android confirmation waiter satisfying `ConfirmationWaiter`."""
        _ = (artifact_id, reason, display_name)
        effective_interval = max(float(poll_interval or 0.0), self._login_poll_interval)
        deadline = time.monotonic() + max(0.0, float(timeout_s))

        async def _probe_once(remaining_s: float) -> bool:
            if self.allowed_packages:
                pkg = await asyncio.wait_for(self.current_package(), timeout=min(15.0, max(0.5, remaining_s)))
                if pkg not in self.allowed_packages:
                    log.debug("confirmation poll skipped snapshot: foreground package %r not in allowed_packages", pkg)
                    return False
            return bool(await asyncio.wait_for(check_cleared(), timeout=min(15.0, max(0.5, remaining_s))))

        self._handback_active = True
        on_waiting()
        try:
            while True:
                remaining = deadline - time.monotonic()
                try:
                    if await _probe_once(max(0.5, remaining)):
                        return True
                except (asyncio.CancelledError, SessionClosedError, ConfirmationInputBlockedError):
                    raise
                except (asyncio.TimeoutError, Exception) as exc:
                    log.debug("transient check_cleared error during Android confirmation poll: %s", exc)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                await asyncio.sleep(min(effective_interval, max(0.05, remaining)))
        finally:
            self._handback_active = False

    async def assert_expected_package(self) -> str:
        """Verify the foreground Android package is in `allowed_packages` (when configured)."""
        pkg = await self.current_package()
        if self.allowed_packages and pkg not in self.allowed_packages:
            raise RuntimeError(
                f"Unexpected foreground Android package {pkg!r}; allowed: {', '.join(sorted(self.allowed_packages))}"
            )
        return pkg

    async def snapshot(self) -> str:
        return await self._run_ad_checked("snapshot", "--force-full", timeout_s=30.0)

    async def diagnostic_snapshot(self, *, timeout_s: float | None = None) -> tuple[str, str | None]:
        """Read foreground focus first and capture `snapshot()` only if the foreground package is allowed.

        Successful commands issued here are not recorded as diagnostic steps (failures still are).
        """
        token = _QUIET_DIAGNOSTIC_CMDS.set(True)
        try:
            return await self._diagnostic_snapshot(timeout_s=timeout_s)
        finally:
            _QUIET_DIAGNOSTIC_CMDS.reset(token)

    async def _diagnostic_snapshot(self, *, timeout_s: float | None) -> tuple[str, str | None]:
        # `timeout_s` is the budget for the whole call (focus read plus snapshot), not for each step.
        deadline = time.monotonic() + max(0.05, timeout_s) if timeout_s is not None else None
        focus_timeout = min(timeout_s, 3.0) if timeout_s is not None else 5.0
        pkg, activity = await asyncio.wait_for(self._query_focus(), timeout=max(0.05, focus_timeout))
        focus = f"{pkg}/{activity}" if (pkg and activity) else pkg
        if self.allowed_packages and pkg not in self.allowed_packages:
            log.debug("diagnostic_snapshot skipped snapshot: foreground package %r not in allowed_packages", pkg)
            return focus, None
        try:
            if deadline is not None:
                budget = deadline - time.monotonic()
                if budget <= 0.05:
                    return focus, None
                ui = await asyncio.wait_for(self.snapshot(), timeout=budget)
            else:
                ui = await self.snapshot()
        except Exception as exc:
            log.debug("diagnostic_snapshot ui capture failed: %s", exc)
            ui = None
        if ui is not None and ui.strip():
            return focus, ui
        # Accessibility snapshot failed or returned empty: fall back to a host-local screenshot.
        try:
            if deadline is not None:
                budget = deadline - time.monotonic()
                if budget <= 0.05:
                    return focus, None
                png = await asyncio.wait_for(self.screenshot(), timeout=budget)
            else:
                png = await self.screenshot()
            if png:
                self._shot_seq += 1
                shot_label = f"diagnostic-fallback-{self._shot_seq}"
                self._debug_screenshots.append((shot_label, png))
                self._save_host_local_screenshot(shot_label, png)
                if self._diagnostics is not None:
                    self._diagnostics.record(
                        "diagnostic_screenshot_fallback",
                        detail=f"focus={focus or '(none)'} bytes={len(png)}",
                    )
        except Exception as exc:
            log.debug("diagnostic_snapshot screenshot fallback failed: %s", exc)
        return focus, None

    @staticmethod
    def _validate_cli_arg(value: str, *, field_name: str) -> str:
        if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
            raise ValueError(f"Invalid {field_name}: {value!r}")
        if value.startswith("-"):
            raise ValueError(f"Refused CLI flag-like {field_name}: {value!r}")
        return value

    async def tap(
        self,
        selector: str,
        *,
        timeout_ms: int = 10_000,
        count: int = 1,
        interval_ms: int | None = None,
    ) -> None:
        self._check_input_allowed("tap")
        safe_selector = self._validate_cli_arg(selector, field_name="selector")
        repeat = int(count)
        if repeat < 1:
            raise ValueError(f"Invalid tap count: {count!r}")
        args: list[str] = ["click", safe_selector]
        extra_s = 0.0
        if repeat > 1:
            args.extend(["--count", str(repeat)])
            if interval_ms is not None:
                iv = int(interval_ms)
                if iv < 0:
                    raise ValueError(f"Invalid tap interval_ms: {interval_ms!r}")
                args.extend(["--interval-ms", str(iv)])
                extra_s = (repeat * iv) / 1000.0
        timeout_s = max(5.0, timeout_ms / 1000.0 + 5.0 + extra_s)
        diag_label = f"agent-device click {safe_selector} x{repeat}" if repeat > 1 else ""
        await self._run_ad_checked(*args, timeout_s=timeout_s, diag_label=diag_label)

    async def tap_point(self, x: int, y: int) -> None:
        self._check_input_allowed("tap_point")
        xi = _validate_non_negative_int(x, field_name="x")
        yi = _validate_non_negative_int(y, field_name="y")
        await self._run_ad_checked(
            "click",
            str(xi),
            str(yi),
            timeout_s=15.0,
            diag_label=f"agent-device click {xi} {yi}",
        )

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        self._check_input_allowed("swipe")
        x1i = _validate_non_negative_int(x1, field_name="x1")
        y1i = _validate_non_negative_int(y1, field_name="y1")
        x2i = _validate_non_negative_int(x2, field_name="x2")
        y2i = _validate_non_negative_int(y2, field_name="y2")
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms <= 0:
            raise ValueError(f"Invalid duration_ms (expected positive int): {duration_ms!r}")
        dx = x2i - x1i
        dy = y2i - y1i
        timeout_s = max(15.0, duration_ms / 1000.0 + 10.0)
        await self._run_ad_checked(
            "gesture",
            "pan",
            str(x1i),
            str(y1i),
            str(dx),
            str(dy),
            str(duration_ms),
            timeout_s=timeout_s,
            diag_label=f"agent-device gesture pan {x1i} {y1i} {dx} {dy} {duration_ms}",
        )

    async def screenshot(self) -> bytes:
        """Capture PNG bytes via `agent-device screenshot <tmpfile>` (0600 perms; temp file deleted)."""
        self._download_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp_path = self._download_dir / f".sf-shot-{os.getpid()}-{secrets.token_hex(6)}.png"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp_path), flags, 0o600)
        os.close(fd)
        try:
            os.chmod(tmp_path, 0o600)
            await self._run_ad_checked(
                "screenshot",
                str(tmp_path),
                timeout_s=20.0,
                diag_label="agent-device screenshot",
            )
            os.chmod(tmp_path, 0o600)
            data = tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)
        return data

    async def fill(self, selector: str, value: str, *, timeout_ms: int = 10_000) -> None:
        self._check_input_allowed("fill")
        safe_selector = self._validate_cli_arg(selector, field_name="selector")
        if not isinstance(value, str) or any(ord(c) < 32 for c in value):
            raise ValueError("Invalid fill value")
        if value.startswith("--") or (value.startswith("-") and len(value) > 1 and value[1].isalpha()):
            raise ValueError("Refused CLI flag-like fill value")
        timeout_s = max(5.0, timeout_ms / 1000.0 + 5.0)
        await self._run_ad_checked(
            "fill",
            safe_selector,
            value,
            timeout_s=timeout_s,
            diag_label=f"agent-device fill {safe_selector}",
        )

    async def scroll(self, direction: str = "down", amount: int = 1) -> None:
        self._check_input_allowed("scroll")
        dir_clean = (direction or "down").strip().lower()
        if dir_clean not in ("up", "down", "left", "right"):
            raise ValueError(f"Invalid scroll direction: {direction!r}")
        steps = max(1, int(amount))
        for _ in range(steps):
            await self._run_ad_checked("scroll", dir_clean, timeout_s=20.0)

    async def back(self) -> None:
        self._check_input_allowed("back")
        await self._run_ad_checked("back", timeout_s=15.0)

    async def reopen_app(self) -> None:
        """Bring the target package back to the foreground in the current session."""
        self._check_input_allowed("reopen_app")
        if not self.package:
            raise RuntimeError("Cannot reopen app: no target package configured on Android session")
        args: list[str] = ["open", self.package, "--platform", "android"]
        if self.activity:
            args.extend(["--activity", self.activity])
        await self._run_ad_checked(*args, timeout_s=30.0, diag_label=f"agent-device open {self.package}")

    async def open_deep_link(self, url: str) -> None:
        """Open an app deep link (`scheme://...`) in the current session.

        Only custom schemes are accepted (never http/https/file/content/intent), so a provider can
        jump straight to a screen its own app registers; the caller verifies the foreground app.
        """
        self._check_input_allowed("open_deep_link")
        safe_url = self._validate_cli_arg(url, field_name="deep link")
        m = _DEEP_LINK_RE.fullmatch(safe_url)
        if m is None or m.group(1).lower() in _DEEP_LINK_DENIED_SCHEMES:
            raise ValueError(f"Refused deep link: {url!r}")
        await self._run_ad_checked(
            "open", safe_url, "--platform", "android",
            timeout_s=30.0, diag_label=f"agent-device open {m.group(1)}://",
        )

    async def wait_for(self, text_or_selector: str, *, timeout_ms: int = 15_000) -> None:
        deadline = time.monotonic() + max(0.1, timeout_ms / 1000.0)
        while True:
            snap = await self.snapshot()
            if text_or_selector in snap:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for {text_or_selector!r} after {timeout_ms}ms")
            await asyncio.sleep(min(self._poll_interval, max(0.02, remaining)))

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, float(seconds)))

    def _is_within_phone_dir(self, remote_path: str, folder: str) -> bool:
        norm_dir = posixpath.normpath(folder).rstrip("/")
        norm_path = posixpath.normpath(remote_path)
        return bool(norm_dir) and norm_path.startswith(norm_dir + "/")

    async def _snapshot_phone_files(self) -> set[str]:
        found: set[str] = set()
        # Keep the optional debug storage diff independent of collection scope.
        folders = (_STATEMENT_SINK_DIR,) if self._statement_sink_only else self._phone_download_dirs
        for folder in folders:
            q_folder = shlex.quote(folder)
            flags = "-maxdepth 1 -type f -print0" if self._statement_sink_only else "-maxdepth 2 -type f"
            rc, out, err = await _run_subprocess_async(
                self._adb_cmd("shell", f"if [ -d {q_folder} ]; then find {q_folder} {flags}; fi"),
                timeout_s=15.0,
            )
            if rc != 0:
                detail = (err or out).strip() or f"exit code {rc}"
                raise RuntimeError(f"adb snapshot failed for {folder}: {detail}")
            paths = out.split("\0") if self._statement_sink_only else out.splitlines()
            for line in paths:
                if self._statement_sink_only and posixpath.dirname(line) != _STATEMENT_SINK_DIR:
                    continue
                p = line if self._statement_sink_only else line.strip()
                if p.startswith("/") and self._is_within_phone_dir(p, folder):
                    found.add(posixpath.normpath(p))
        return found

    async def confirm_statement_sink(self, path: Path, digest: str) -> None:
        """Remove only the phone copy whose bytes were accepted by the stage."""
        self._check_input_allowed("confirm_statement_sink")
        pending, self._pending_statement = self._pending_statement, None
        if pending is None or pending[0] != path:
            return
        remote = shlex.quote(pending[1])
        try:
            rc, output, _ = await _run_subprocess_async(
                self._adb_cmd("shell", f"sha256sum {remote}"), timeout_s=10.0,
            )
            if not rc and output.split()[:1] == [digest]:
                rc, _, _ = await _run_subprocess_async(
                    self._adb_cmd("shell", f"rm -f -- {remote}"), timeout_s=10.0,
                )
                if not rc:
                    return
        except (OSError, TimeoutError):
            pass
        log.warning("Statement Sink cleanup could not verify or remove the staged phone copy")

    def _sink_candidates(self, paths: set[str], suffixes: tuple[str, ...]) -> set[str]:
        matches = {p for p in paths if self._is_completed_candidate(p, suffixes)}
        if len(matches) > 1:
            raise DownloadRefusedError("ambiguous_delivery")
        return matches

    async def _phone_file_size(self, remote_path: str) -> int:
        rc, out, _err = await _run_subprocess_async(
            self._adb_cmd("shell", f"stat -c %s -- {shlex.quote(remote_path)} 2>/dev/null"),
            timeout_s=10.0,
        )
        if rc != 0:
            return 0
        try:
            return int(out.strip().splitlines()[0])
        except (ValueError, IndexError):
            return 0

    @staticmethod
    def _is_partial_or_hidden(remote_path: str) -> bool:
        base = posixpath.basename(remote_path)
        if not base or base.startswith("."):
            return True
        low = base.lower()
        return any(low.endswith(ps) for ps in _PARTIAL_SUFFIXES)

    @staticmethod
    def _is_completed_candidate(remote_path: str, suffixes: tuple[str, ...]) -> bool:
        if AgentDeviceSession._is_partial_or_hidden(remote_path):
            return False
        base = posixpath.basename(remote_path)
        low = base.lower()
        if suffixes and not any(low.endswith(s.lower()) for s in suffixes):
            return False
        return True

    async def _sample_download_ui(self, label: str) -> tuple[tuple[str, str], dict[str, Any], str | None] | None:
        """Best-effort bounded UI + focus sample during a download wait (never raises, records nothing).

        Returns ``(key, summary, raw_snapshot)`` where ``key`` is ``(focus, fp)``, or ``None`` when
        neither focus nor a snapshot could be read.
        """
        timeout_s = max(0.05, float(self._download_probe_timeout_s))
        snap: str | None = None
        focus = ""
        try:
            focus, snap = await self.diagnostic_snapshot(timeout_s=timeout_s)
        except Exception as exc:
            log.debug("android download UI probe %s failed: %s", label, exc)
        if not snap and not focus:
            return None
        summary: dict[str, Any] = summarize_ui_snapshot(snap) if snap else {"fp": "", "nodes": 0, "roles": {}}
        if focus:
            summary["focus"] = focus
        return (focus, str(summary.get("fp", ""))), summary, snap

    async def pull_download(
        self,
        trigger: Callable[[], Awaitable[Any]],
        *,
        suffixes: tuple[str, ...] = (),
        timeout_s: float = 30.0,
        cleanup: bool = True,
        refusal_check: Callable[[str], str | None] | None = None,
    ) -> Path:
        self._check_input_allowed("pull_download")
        self._pending_statement = None
        before = await self._snapshot_phone_files()
        await trigger()

        wait_start = time.monotonic()
        deadline = wait_start + max(0.1, float(timeout_s))
        dense_interval_s = max(0.01, float(self.download_probe_interval_s))
        dense_window_s = max(0.0, float(self.download_probe_dense_window_s))
        sparse_interval_s = max(0.01, float(self.download_probe_sparse_interval_s))
        next_probe_at = wait_start + (dense_interval_s if dense_window_s > 0.0 else sparse_interval_s)
        ui_samples = 0
        # Distinct screens seen during this wait, buffered: they are committed to the recorder and the
        # raw debug snapshots only if the wait times out, so later healthy downloads in the same run
        # cannot evict the evidence of a failed one.
        pending_probes: list[tuple[str, dict[str, Any], str | None, float]] = []
        last_key: tuple[str, str] | None = None
        last_label: str | None = None
        chosen_remote: str | None = None
        last_sizes: dict[str, int] = {}
        seen_unexpected: set[str] = set()

        while True:
            current = await self._snapshot_phone_files()
            new_paths = sorted(current - before)
            if self._statement_sink_only:
                self._sink_candidates(current - before, suffixes)
            active_candidates: set[str] = set()
            in_progress = False
            for candidate in new_paths:
                if self._is_partial_or_hidden(candidate):
                    in_progress = True
                    continue
                if not self._is_completed_candidate(candidate, suffixes):
                    base_name = posixpath.basename(candidate)
                    if base_name and base_name not in seen_unexpected:
                        seen_unexpected.add(base_name)
                        redacted_name = redact_text(base_name, max_len=80)
                        log.warning(
                            "pull_download ignored unexpected file %s (expected suffixes=%r)",
                            redacted_name,
                            suffixes,
                        )
                        if self._diagnostics is not None:
                            self._diagnostics.record(
                                "pull_download.unexpected",
                                detail=f"{redacted_name} (expected {suffixes or 'any'})",
                                ok=False,
                            )
                    continue
                if any(f"{candidate}{ps}" in current for ps in _PARTIAL_SUFFIXES):
                    in_progress = True
                    continue
                active_candidates.add(candidate)
                in_progress = True
                size = await self._phone_file_size(candidate)
                prev_size = last_sizes.get(candidate)
                if size > 0 and prev_size == size:
                    chosen_remote = candidate
                    break
                last_sizes[candidate] = size
            for stale in list(last_sizes):
                if stale not in active_candidates:
                    last_sizes.pop(stale, None)
            if chosen_remote is not None:
                break
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                ui_samples += 1
                sampled_at = time.monotonic()
                sample = await self._sample_download_ui("timeout")
                timeout_unchanged = False
                if sample is not None:
                    key, summary, snap = sample
                    if last_key is not None and key == last_key:
                        timeout_unchanged = True
                    else:
                        pending_probes.append(("timeout", summary, snap, sampled_at))
                for p_label, p_summary, p_snap, p_at in pending_probes:
                    if p_snap:
                        self._debug_snapshots.append((p_label, p_snap))
                    if self._diagnostics is not None:
                        self._diagnostics.add_ui_probe(p_label, p_summary, captured_at=p_at)
                if self._diagnostics is not None:
                    self._diagnostics.record(
                        "pull_download.ui_samples",
                        detail=f"samples={ui_samples} distinct={len(pending_probes)}",
                    )
                    if timeout_unchanged:
                        self._diagnostics.record("ui_probe", detail=f"timeout unchanged since {last_label or 'previous'}")
                    self._diagnostics.record(
                        "pull_download",
                        detail=f"timeout ({suffixes or 'any'}, unexpected={len(seen_unexpected)})",
                        ok=False,
                    )
                raise DownloadTimeoutError(
                    f"Timed out waiting for Android download ({suffixes or 'any'}) after {timeout_s}s"
                )
            if not in_progress and now >= next_probe_at:
                if remaining > self._download_probe_timeout_s + 1.0:
                    elapsed = max(0.0, now - wait_start)
                    label = f"wait+{elapsed:.1f}s"
                    ui_samples += 1
                    sampled_at = time.monotonic()
                    sample = await self._sample_download_ui(label)
                    if sample is not None:
                        key, summary, snap = sample
                        if key != last_key:
                            pending_probes.append((label, summary, snap, sampled_at))
                            last_key = key
                            last_label = label
                        if refusal_check is not None and snap:
                            refusal_reason: str | None = None
                            try:
                                refusal_reason = refusal_check(snap)
                            except Exception as exc:
                                log.debug("android download refusal_check failed: %s", exc)
                            if refusal_reason:
                                for p_label, p_summary, p_snap, p_at in pending_probes:
                                    if p_snap:
                                        self._debug_snapshots.append((p_label, p_snap))
                                    if self._diagnostics is not None:
                                        self._diagnostics.add_ui_probe(p_label, p_summary, captured_at=p_at)
                                if self._diagnostics is not None:
                                    self._diagnostics.record(
                                        "pull_download.ui_samples",
                                        detail=f"samples={ui_samples} distinct={len(pending_probes)}",
                                    )
                                    self._diagnostics.record(
                                        "pull_download",
                                        detail=f"refused ({refusal_reason})",
                                        ok=False,
                                    )
                                raise DownloadRefusedError(refusal_reason)
                    now_after = time.monotonic()
                    elapsed_after = now_after - wait_start
                    interval_s = dense_interval_s if elapsed_after < dense_window_s else sparse_interval_s
                    next_probe_at = now_after + interval_s
                    remaining = deadline - now_after
                    if remaining <= 0:
                        continue
            await asyncio.sleep(min(self._poll_interval, max(0.02, remaining)))

        if self._diagnostics is not None and ui_samples > 0:
            self._diagnostics.record(
                "pull_download.ui_samples",
                detail=f"samples={ui_samples} distinct={len(pending_probes)}",
            )

        self._dl_seq += 1
        raw_name = posixpath.basename(chosen_remote) or f"download-{self._dl_seq}.bin"
        try:
            safe_name = sanitize_filename(raw_name)
        except ValueError:
            safe_name = f"download-{self._dl_seq}.bin"
        dest = self._download_dir / f"{self._dl_seq:03d}-{safe_name}"

        await self._run_checked(
            self._adb_cmd("pull", chosen_remote, str(dest)),
            timeout_s=max(15.0, float(timeout_s)),
            diag_label=f"adb pull {Path(safe_name).suffix or 'file'}",
        )
        if dest.is_file():
            os.chmod(dest, 0o600)
            if self._statement_sink_only:
                # A second export may have appeared while adb was pulling the first.
                after = await self._snapshot_phone_files()
                if self._sink_candidates(after - before, suffixes) != {chosen_remote}:
                    raise DownloadRefusedError("delivery_changed")
                self._pending_statement = (dest, chosen_remote)
            elif cleanup and chosen_remote not in before:
                # Delete ONLY the chosen pulled file after pull succeeds (never pre-existing or unrelated files).
                if any(self._is_within_phone_dir(chosen_remote, d) for d in self._phone_download_dirs):
                    with contextlib.suppress(Exception):
                        await _run_subprocess_async(
                            self._adb_cmd("shell", f"rm -f -- {shlex.quote(chosen_remote)}"),
                            timeout_s=10.0,
                        )
        return dest


class AgentDeviceHost:
    """Android host using `agent-device` + `adb` with non-blocking flock exclusion."""

    name = "agent-device"
    target_kind = "android"

    def __init__(
        self,
        *,
        serial: str = "",
        lock_dir: Path | str | None = None,
        adb_exe: str = "adb",
        agent_device_exe: str = "agent-device",
        phone_download_dirs: tuple[str, ...] = DEFAULT_PHONE_DOWNLOAD_DIRS,
        poll_interval: float = 0.25,
        session: str = "",
    ) -> None:
        self._serial = (serial or "").strip()
        self._lock_dir = Path(lock_dir) if lock_dir is not None else None
        self._adb_exe = (adb_exe or "adb").strip() or "adb"
        self._agent_device_exe = (agent_device_exe or "agent-device").strip() or "agent-device"
        self._phone_download_dirs = tuple(phone_download_dirs) or DEFAULT_PHONE_DOWNLOAD_DIRS
        self._poll_interval = max(0.02, float(poll_interval))
        self._attach_session = str(session) if session else ""
        if self._attach_session and not _SESSION_RE.fullmatch(self._attach_session):
            raise ValueError(f"Invalid Android session name: {self._attach_session!r}")
        self._lock_fd: int | None = None
        self._lock_path: Path | None = None
        self._session_id: str | None = None
        self._owns_session: bool = True
        self._active_serial: str = ""
        self._dl_dir: Path | None = None
        self._diagnostics: DiagnosticRecorder | None = None

    def attach_diagnostics(self, recorder: DiagnosticRecorder | None) -> None:
        self._diagnostics = recorder

    async def active_mirror_present(self) -> bool:
        """Return True when `adb shell dumpsys display` shows an active scrcpy virtual display."""
        serial = self._active_serial or self._serial
        cmd = [self._adb_exe]
        if serial:
            cmd.extend(["-s", serial])
        cmd.extend(["shell", "dumpsys", "display"])
        rc, out, _err = await _run_subprocess_async(cmd, timeout_s=15.0)
        if rc != 0:
            return False
        return _has_active_scrcpy_display(out)

    async def __aenter__(self) -> AgentDeviceHost:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _acquire_lock(self, serial: str) -> None:
        if _fcntl is None:
            raise RuntimeError("AgentDeviceHost file locking requires POSIX fcntl (unsupported on Windows).")
        if self._lock_dir is not None:
            base_dir, is_tmp_fallback = self._lock_dir, False
        else:
            base_dir, is_tmp_fallback = _default_lock_dir()
        base_dir.mkdir(parents=True, exist_ok=True)
        lock_path = base_dir / _safe_lock_name(serial, include_uid=is_tmp_fallback)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, f"Refusing non-regular lock file: {lock_path}")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise PermissionError(f"Lock file {lock_path} is not owned by current uid")
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise HostBusyError(
                    f"Android device {serial or 'default'!r} is already locked by another session ({lock_path})."
                ) from exc
            raise
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd
        self._lock_path = lock_path

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            fd, self._lock_fd = self._lock_fd, None
            if _fcntl is not None:
                with contextlib.suppress(OSError):
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
        self._lock_path = None

    async def _preflight_devices(self) -> str:
        rc, out, err = await _run_subprocess_async(
            [self._agent_device_exe, "devices", "--json"],
            timeout_s=15.0,
        )
        if rc != 0:
            detail = (err or out).strip() or f"exit code {rc}"
            raise RuntimeError(f"agent-device devices --json failed: {detail}")
        devices = _parse_devices_json(out)
        entry = _find_device_entry(devices, self._serial)
        if entry is None:
            if self._serial:
                raise RuntimeError(f"Android device {self._serial!r} not found in agent-device devices.")
            raise RuntimeError("No Android device found in agent-device devices.")
        resolved_serial = self._serial or _device_serial(entry)
        claimed_by = _device_claimed_by(entry)
        if claimed_by and (not self._attach_session or claimed_by != self._attach_session):
            raise HostBusyError(
                f"Android device {resolved_serial or 'default'!r} is claimed by active session {claimed_by!r}."
            )
        return resolved_serial

    async def _verify_attach_session(self, resolved_serial: str) -> None:
        rc, out, err = await _run_subprocess_async(
            [self._agent_device_exe, "session", "list", "--json"],
            timeout_s=15.0,
        )
        if rc != 0:
            detail = (err or out).strip() or f"exit code {rc}"
            raise RuntimeError(f"agent-device session list --json failed: {detail}")
        sessions = _parse_sessions_json(out)
        matched: dict[str, Any] | str | None = None
        for entry in sessions:
            if _session_entry_name(entry) == self._attach_session:
                matched = entry
                break
        if matched is None:
            raise RuntimeError(
                f"Android attach session {self._attach_session!r} not found in agent-device session list."
            )
        if isinstance(matched, dict) and not _is_android_entry(matched):
            plat = str(matched.get("platform") or "").strip() or "unknown"
            raise RuntimeError(
                f"Android attach session {self._attach_session!r} is for non-Android platform {plat!r}."
            )
        entry_serial = _session_entry_serial(matched)
        if resolved_serial and entry_serial and entry_serial != resolved_serial:
            raise RuntimeError(
                f"Android attach session {self._attach_session!r} is bound to device {entry_serial!r}, "
                f"expected {resolved_serial!r}."
            )
        if isinstance(matched, dict) and resolved_serial and not entry_serial:
            raise RuntimeError(
                f"Android attach session {self._attach_session!r} did not report a device serial "
                f"(expected {resolved_serial!r})."
            )

    async def open(self, target: AndroidTarget) -> AndroidDevice:
        if not isinstance(target, AndroidTarget):
            raise ValueError(f"AgentDeviceHost requires AndroidTarget, got {target!r}")
        if self._session_id is not None or self._lock_fd is not None:
            raise RuntimeError("AgentDeviceHost is already open; call close() before reopening.")

        # Acquire lock up front when serial is known; if auto-detecting serial, preflight first then lock.
        t_open = time.monotonic()
        try:
            if self._serial:
                self._acquire_lock(self._serial)
            t_pre = time.monotonic()
            resolved_serial = await self._preflight_devices()
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "android_open.preflight",
                    detail="ok",
                    duration_ms=round((time.monotonic() - t_pre) * 1000),
                )
            if self._lock_fd is None:
                self._acquire_lock(resolved_serial)

            self._active_serial = resolved_serial
            if target.refuse_active_mirror and await self.active_mirror_present():
                raise RuntimeError(
                    f"Refusing to open {target.package}: an active scrcpy mirror is streaming from the device; "
                    "close the mirror viewer and use the camera live view."
                )
            self._dl_dir = Path(tempfile.mkdtemp(prefix="sf-android-dl-"))
            os.chmod(self._dl_dir, 0o700)

            if self._attach_session:
                await self._verify_attach_session(resolved_serial)
                self._owns_session = False
                self._session_id = self._attach_session
                session = AgentDeviceSession(
                    session_id=self._attach_session,
                    serial=resolved_serial,
                    download_dir=self._dl_dir,
                    adb_exe=self._adb_exe,
                    agent_device_exe=self._agent_device_exe,
                    phone_download_dirs=self._phone_download_dirs,
                    poll_interval=self._poll_interval,
                    allowed_packages=frozenset({target.package, *target.expected_packages}),
                    package=target.package,
                    activity=target.activity,
                    diagnostics=self._diagnostics,
                )
                await session.assert_expected_package()
                await session._capture_flight_recorder_baseline()
                return session

            session_id = f"sf-{secrets.token_hex(6)}"
            self._owns_session = True

            adb_base = [self._adb_exe, "-s", resolved_serial] if resolved_serial else [self._adb_exe]
            for wake_args in (
                ("shell", "input", "keyevent", "KEYCODE_WAKEUP"),
                ("shell", "wm", "dismiss-keyguard"),
            ):
                try:
                    await _run_subprocess_async([*adb_base, *wake_args], timeout_s=5.0)
                except Exception as exc:
                    log.debug("android wake step %s failed: %s", wake_args[-1], exc)
                    if self._diagnostics is not None:
                        self._diagnostics.record(
                            "android_open.wake",
                            detail=f"{wake_args[-1]}: {exc.__class__.__name__}",
                            ok=False,
                        )

            open_cmd = [
                self._agent_device_exe,
                "open",
                target.package,
                "--platform",
                "android",
                "--session",
                session_id,
            ]
            if target.activity:
                open_cmd.extend(["--activity", target.activity])
            if resolved_serial:
                open_cmd.extend(["--serial", resolved_serial])
            t_launch = time.monotonic()
            rc, out, err = await _run_subprocess_async(open_cmd, timeout_s=30.0)
            launch_ms = round((time.monotonic() - t_launch) * 1000)
            if rc != 0:
                detail = (err or out).strip() or f"exit code {rc}"
                if self._diagnostics is not None:
                    self._diagnostics.record(
                        "android_open.launch",
                        detail=f"{target.package} rc={rc}: {redact_text(detail, max_len=80)}",
                        ok=False,
                        duration_ms=launch_ms,
                    )
                raise RuntimeError(f"agent-device open {target.package!r} failed: {detail}")
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "android_open.launch",
                    detail=target.package,
                    duration_ms=launch_ms,
                )
            self._session_id = session_id
            session = AgentDeviceSession(
                session_id=session_id,
                serial=resolved_serial,
                download_dir=self._dl_dir,
                adb_exe=self._adb_exe,
                agent_device_exe=self._agent_device_exe,
                phone_download_dirs=self._phone_download_dirs,
                poll_interval=self._poll_interval,
                allowed_packages=frozenset({target.package, *target.expected_packages}),
                package=target.package,
                activity=target.activity,
                diagnostics=self._diagnostics,
            )
            await session._capture_flight_recorder_baseline()
            return session
        except Exception as exc:
            if self._diagnostics is not None:
                self._diagnostics.record(
                    "android_open",
                    detail=f"{target.package} ({exc.__class__.__name__}: {redact_text(str(exc), max_len=80)})",
                    ok=False,
                    duration_ms=round((time.monotonic() - t_open) * 1000),
                )
            await self.close()
            raise
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        try:
            if self._session_id is not None and self._owns_session:
                sid, self._session_id = self._session_id, None
                close_cmd = [self._agent_device_exe, "close", "--session", sid]
                if self._active_serial:
                    close_cmd.extend(["--serial", self._active_serial])
                with contextlib.suppress(Exception):
                    await _run_subprocess_async(close_cmd, timeout_s=10.0)
        finally:
            self._session_id = None
            self._owns_session = True
            self._active_serial = ""
            self._release_lock()
            if self._dl_dir is not None:
                dl_dir, self._dl_dir = self._dl_dir, None
                shutil.rmtree(dl_dir, ignore_errors=True)


class AgentDeviceHostPlugin:
    """`HostPlugin` for Android devices via `agent-device` + `adb`."""

    id = "agent-device"
    target_kind = "android"
    _ALLOWED_KEYS = frozenset({"serial", "lock_dir", "adb_exe", "agent_device_exe", "session"})

    def validate_config(self, config: Mapping[str, str] | None = None) -> None:
        cfg = dict(config or {})
        unknown = sorted(set(cfg) - self._ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"Unknown host option(s) for {self.id!r}: {', '.join(unknown)}")
        for k, v in cfg.items():
            if any(ord(c) < 32 for c in str(v)):
                raise ValueError(f"Invalid control character in host option {k!r}.")
        serial = (cfg.get("serial") or "").strip()
        if serial and not _SERIAL_RE.fullmatch(serial):
            raise ValueError(f"Invalid Android device serial: {serial!r}")
        raw_session = cfg.get("session")
        if raw_session is not None and str(raw_session) != "":
            session_str = str(raw_session)
            if not _SESSION_RE.fullmatch(session_str):
                raise ValueError(f"Invalid Android session name: {session_str!r}")

    def create(self, config: Mapping[str, str] | None = None) -> AgentDeviceHost:
        self.validate_config(config)
        cfg = dict(config or {})
        lock_raw = (cfg.get("lock_dir") or "").strip()
        return AgentDeviceHost(
            serial=(cfg.get("serial") or "").strip(),
            lock_dir=Path(lock_raw) if lock_raw else None,
            adb_exe=(cfg.get("adb_exe") or "adb").strip() or "adb",
            agent_device_exe=(cfg.get("agent_device_exe") or "agent-device").strip() or "agent-device",
            session=str(cfg.get("session") or ""),
        )

    def check_health(
        self,
        config: Mapping[str, str] | None = None,
        *,
        required_packages: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        self.validate_config(config)
        cfg = dict(config or {})
        serial = (cfg.get("serial") or "").strip()
        adb_exe = (cfg.get("adb_exe") or "adb").strip() or "adb"
        ad_exe = (cfg.get("agent_device_exe") or "agent-device").strip() or "agent-device"

        adb_path = adb_exe if Path(adb_exe).is_file() else shutil.which(adb_exe)
        if not adb_path:
            return {"ok": False, "error": f"adb executable not found: {adb_exe!r}"}
        ad_path = ad_exe if Path(ad_exe).is_file() else shutil.which(ad_exe)
        if not ad_path:
            return {"ok": False, "adb": adb_path, "error": f"agent-device executable not found: {ad_exe!r}"}

        rc_dev, out_dev, err_dev = _run_subprocess_sync([ad_path, "devices", "--json"])
        if rc_dev != 0:
            return {
                "ok": False,
                "adb": adb_path,
                "agent_device": ad_path,
                "error": f"agent-device devices --json failed: {(err_dev or out_dev).strip() or f'exit {rc_dev}'}",
            }
        devices = _parse_devices_json(out_dev)
        entry = _find_device_entry(devices, serial)
        if entry is None:
            return {
                "ok": False,
                "adb": adb_path,
                "agent_device": ad_path,
                "serial": serial,
                "error": f"No matching Android device found via agent-device (serial={serial or 'any'}).",
            }
        resolved_serial = serial or _device_serial(entry)
        claimed_by = _device_claimed_by(entry)
        attach_session = str(cfg.get("session") or "")
        if claimed_by and (not attach_session or claimed_by != attach_session):
            return {
                "ok": False,
                "adb": adb_path,
                "agent_device": ad_path,
                "serial": resolved_serial,
                "claimed_by": claimed_by,
                "error": f"Android device {resolved_serial!r} is claimed by session {claimed_by!r}.",
            }

        adb_base = [adb_path, "-s", resolved_serial] if resolved_serial else [adb_path]
        rc_state, out_state, err_state = _run_subprocess_sync([*adb_base, "get-state"])
        state = out_state.strip()
        if rc_state != 0 or state != "device":
            return {
                "ok": False,
                "adb": adb_path,
                "agent_device": ad_path,
                "serial": resolved_serial,
                "state": state,
                "error": f"ADB device not online (state={state or (err_state or 'unknown').strip()}).",
            }

        rc_pwr, out_pwr, err_pwr = _run_subprocess_sync([*adb_base, "shell", "dumpsys", "power"])
        if rc_pwr != 0:
            return {
                "ok": False,
                "adb": adb_path,
                "agent_device": ad_path,
                "serial": resolved_serial,
                "error": f"Failed to query device power state: {(err_pwr or out_pwr).strip()}",
            }
        awake = _is_screen_awake(out_pwr)

        req_pkgs: tuple[str, ...] = tuple(p.strip() for p in required_packages if p and p.strip())
        if not req_pkgs:
            env_pkgs = os.environ.get(_REQUIRED_PACKAGES_ENV, "").strip()
            if env_pkgs:
                req_pkgs = tuple(p.strip() for p in env_pkgs.split(",") if p.strip())
        for pkg in req_pkgs:
            if not _ANDROID_PACKAGE_RE.fullmatch(pkg):
                return {
                    "ok": False,
                    "adb": adb_path,
                    "agent_device": ad_path,
                    "serial": resolved_serial,
                    "awake": awake,
                    "error": f"Invalid required Android package name: {pkg!r}",
                }

        result: dict[str, Any] = {
            "ok": True,
            "adb": adb_path,
            "agent_device": ad_path,
            "serial": resolved_serial,
            "awake": awake,
        }
        if req_pkgs:
            shell_checks = "; ".join(
                f"if pm path {shlex.quote(pkg)} >/dev/null 2>&1; then echo OK:{pkg}; else echo MISSING:{pkg}; fi"
                for pkg in req_pkgs
            )
            rc_pm, out_pm, err_pm = _run_subprocess_sync([*adb_base, "shell", shell_checks], timeout_s=10.0)
            if rc_pm != 0:
                result["ok"] = False
                result["error"] = f"Failed to check required Android packages: {(err_pm or out_pm).strip()}"
                return result
            installed: list[str] = []
            missing: list[str] = []
            seen_status: dict[str, bool] = {}
            for line in out_pm.splitlines():
                s = line.strip()
                if s.startswith("OK:"):
                    seen_status[s[3:]] = True
                elif s.startswith("MISSING:"):
                    seen_status[s[8:]] = False
            for pkg in req_pkgs:
                if seen_status.get(pkg) is True:
                    installed.append(pkg)
                else:
                    missing.append(pkg)
            result["required_packages"] = list(req_pkgs)
            result["installed_packages"] = installed
            result["missing_packages"] = missing
            if missing:
                result["ok"] = False
                result["error"] = f"Missing required Android package(s): {', '.join(missing)}"
        return result
