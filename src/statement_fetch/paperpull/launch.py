"""Exact launch planning for qualified local PaperPull installations.

This module only selects an exact archive source and plans ``(argv, cwd)`` for
an already-installed, version-pinned local PaperPull checkout at an explicit
absolute ``home`` directory supplied by the caller. It never reads environment
variables, installs packages, executes upstream apps, or leaks paths/secrets in
errors.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath


from statement_fetch.archives.files import read_file
from statement_fetch.archives.models import ArchiveSource
from statement_fetch.paperpull.catalog import CATALOG, UPSTREAM_VERSION

_SCRIPTS: dict[str, str] = {
    "chase": "chase_docs.py",
    "schwab": "schwab_docs.py",
    "amazon": "amazon_receipts.py",
}

QUALIFIED = frozenset(_SCRIPTS)

_MODE_FLAGS: dict[str, tuple[str, ...]] = {
    "pilot": ("--pilot",),
    "resume": ("--resume",),
    "all": ("--all", "--yes"),
}

_PRIMARY_ALIASES: frozenset[str] = frozenset({"default", "primary"})
_SAMPLE_SEGMENTS: frozenset[str] = frozenset({"example", "sample"})

_MAX_VERSION_BYTES = 128
_MAX_CONFIG_BYTES = 256 * 1024
_MAX_PATH_CHARS = 4096

_SAFE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_PASSTHROUGH_FILE_CODES = frozenset(
    {
        "outside_approved_roots",
        "link_in_path",
        "not_regular_file",
        "size_limit",
        "source_changed",
    }
)


class LaunchError(ValueError):
    """Privacy-safe launch-planning error carrying only a stable lower_snake_case code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _is_link_or_reparse(info: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & reparse_flag
    )


def _is_filesystem_root(path: Path) -> bool:
    return path.parent == path


def _validate_qualified_provider(provider: object) -> str:
    if not isinstance(provider, str) or provider not in CATALOG:
        raise LaunchError("unknown_provider")
    if CATALOG[provider].shell:
        raise LaunchError("shell_provider_unsupported")
    if provider not in QUALIFIED:
        raise LaunchError("provider_not_qualified")
    return provider


def _validate_profile(profile: object) -> str:
    if (
        not isinstance(profile, str)
        or not profile
        or ".." in profile
        or not _SAFE_PROFILE_RE.fullmatch(profile)
    ):
        raise LaunchError("invalid_profile")
    parts = [segment.casefold() for segment in profile.split(".")]
    if any(not part or part in _SAMPLE_SEGMENTS for part in parts):
        raise LaunchError("invalid_profile")
    return profile


def _validate_path_text(raw: object, *, error_code: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > _MAX_PATH_CHARS
        or _CONTROL_CHAR_RE.search(raw)
    ):
        raise LaunchError(error_code)
    return raw


def _assert_no_links_in_existing_ancestors(path: Path) -> None:
    """Reject any symlink or reparse point at *path* or any of its existing ancestors."""
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise LaunchError("path_unreadable") from None
        if _is_link_or_reparse(info):
            raise LaunchError("link_in_path")


def _directory(path: Path, missing: str, invalid: str) -> list[str]:
    """Require a plain directory. Limit inventory work even for a misconfigured root."""
    try:
        info = path.lstat()
        if _is_link_or_reparse(info):
            raise LaunchError("link_in_path")
        if not stat.S_ISDIR(info.st_mode):
            raise LaunchError(invalid)
        names: list[str] = []
        with os.scandir(path) as entries:
            for entry in entries:
                if len(names) >= 16384:
                    raise LaunchError("directory_limit")
                names.append(entry.name)
        return names
    except FileNotFoundError:
        raise LaunchError(missing) from None
    except OSError:
        raise LaunchError("path_unreadable") from None


def _exact(
    entries: Sequence[str], expected: str, missing: str = "", *, config: bool = False
) -> bool:
    matches = [name for name in entries if name.casefold() == expected.casefold()]
    if not matches:
        if missing:
            raise LaunchError(missing)
        return False
    if len(matches) > 1:
        raise LaunchError("ambiguous_config" if config else "ambiguous_path")
    if matches[0] != expected:
        raise LaunchError("config_case_mismatch" if config else "path_case_mismatch")
    return True


def _read_bounded(
    path: Path,
    root: Path,
    *,
    limit: int,
    missing_code: str,
    unreadable_code: str,
) -> bytes:
    try:
        return read_file(path, (root,), limit)
    except FileNotFoundError:
        raise LaunchError(missing_code) from None
    except ValueError as exc:
        code = str(exc)
        if code in _PASSTHROUGH_FILE_CODES:
            raise LaunchError(code) from None
        raise LaunchError(unreadable_code) from None
    except OSError:
        raise LaunchError(unreadable_code) from None


def _validate_home(home: object) -> Path:
    if not isinstance(home, Path):
        raise LaunchError("invalid_home")
    _validate_path_text(str(home), error_code="invalid_home")
    if not home.is_absolute() or ".." in home.parts or _is_filesystem_root(home):
        raise LaunchError("invalid_home")
    _assert_no_links_in_existing_ancestors(home)
    return home


def _verify_pinned_version(home: Path, home_entries: Sequence[str]) -> None:
    _exact(home_entries, "VERSION", "version_not_found")
    version_path = home / "VERSION"
    raw = _read_bounded(
        version_path,
        home,
        limit=_MAX_VERSION_BYTES,
        missing_code="version_not_found",
        unreadable_code="version_unreadable",
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise LaunchError("version_unreadable") from None
    if text.rstrip("\r\n") != UPSTREAM_VERSION:
        raise LaunchError("unsupported_version")


def _validate_source_index(source: ArchiveSource) -> Path:
    index = source.index
    if not isinstance(index, Path):
        raise LaunchError("invalid_index_path")
    _validate_path_text(str(index), error_code="invalid_index_path")
    if (
        not index.is_absolute()
        or ".." in index.parts
        or _is_filesystem_root(index)
        or _is_filesystem_root(index.parent)
    ):
        raise LaunchError("invalid_index_path")
    expected_filename = CATALOG[source.provider].filename
    if index.name != expected_filename:
        raise LaunchError("provider_index_mismatch")
    _assert_no_links_in_existing_ancestors(index)
    if (index.parent.exists() and not index.parent.is_dir()) or (
        index.exists() and not index.is_file()
    ):
        raise LaunchError("invalid_index_path")
    return index


def _resolve_output_dir(raw: object, *, app_dir: Path) -> Path:
    text = _validate_path_text(raw, error_code="invalid_output_dir")
    if not text.strip() or text.startswith("~"):
        raise LaunchError("invalid_output_dir")
    win = PureWindowsPath(text)
    if text.startswith(("\\", "//")) or (win.drive and os.name != "nt"):
        raise LaunchError("invalid_output_dir")

    raw_path = Path(text)
    if win.drive and not raw_path.is_absolute():
        raise LaunchError("invalid_output_dir")
    # Inspect components before collapsing '..', since a symlink followed
    # by a parent traversal can change which directory is actually used.
    path = app_dir / raw_path
    _assert_no_links_in_existing_ancestors(path)
    resolved = path.resolve()
    if _is_filesystem_root(resolved) or (resolved.exists() and not resolved.is_dir()):
        raise LaunchError("invalid_output_dir")
    return resolved


def _read_config_output_dir(config_path: Path, *, app_dir: Path) -> Path:
    raw = _read_bounded(
        config_path,
        app_dir,
        limit=_MAX_CONFIG_BYTES,
        missing_code="config_not_found",
        unreadable_code="config_unreadable",
    )
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise LaunchError("invalid_json") from None
    if not isinstance(data, dict):
        raise LaunchError("invalid_config")
    return _resolve_output_dir(data.get("output_dir"), app_dir=app_dir)


def _is_active_config_filename(name: str) -> bool:
    folded = name.casefold()
    if folded == "config.json":
        return True
    if not (folded.startswith("config.") and folded.endswith(".json")):
        return False
    stem = folded[len("config.") : -len(".json")]
    if not stem:
        return False
    parts = stem.split(".")
    if any(not part or part in _SAMPLE_SEGMENTS for part in parts):
        return False
    return True


def _same_dir(left: Path, right: Path) -> bool:
    if left == right:
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _select_and_validate_config(
    *,
    app_dir: Path,
    app_entries: Sequence[str],
    profile: str,
    expected_output_dir: Path,
) -> Path:
    if profile in _PRIMARY_ALIASES:
        for entry in app_entries:
            if entry.casefold() in {"config.default.json", "config.primary.json"}:
                raise LaunchError("conflicting_profile_alias")
        target_name = "config.json"
    else:
        if profile.casefold() in _PRIMARY_ALIASES:
            raise LaunchError("conflicting_profile_alias")
        target_name = f"config.{profile}.json"

    _exact(app_entries, target_name, "config_not_found", config=True)

    config_path = app_dir / target_name
    selected_output = _read_config_output_dir(config_path, app_dir=app_dir)
    if not _same_dir(selected_output, expected_output_dir):
        raise LaunchError("output_dir_mismatch")

    # Prevent wrong-profile binding when a sibling config targets the same output_dir.
    configs = [entry for entry in app_entries if _is_active_config_filename(entry)]
    if len(configs) > 128:
        raise LaunchError("profile_limit")
    for entry in configs:
        if entry == target_name:
            continue
        sibling_output = _read_config_output_dir(app_dir / entry, app_dir=app_dir)
        if _same_dir(sibling_output, selected_output):
            raise LaunchError("shared_output_dir")

    return config_path


def _interpreter(
    home: Path, app: Path, home_names: list[str], app_names: list[str]
) -> Path:
    windows = sys.platform == "win32"
    folder = "Scripts" if windows else "bin"
    for parent in (app, home / "gui"):
        names = app_names
        if parent != app:
            if not _exact(home_names, "gui"):
                continue
            names = _directory(parent, "interpreter_not_found", "invalid_venv")
        if not _exact(names, ".venv"):
            continue
        env = parent / ".venv"
        if not _exact(_directory(env, "interpreter_not_found", "invalid_venv"), folder):
            continue
        bin_dir = env / folder
        binaries = _directory(bin_dir, "interpreter_not_found", "invalid_venv")
        for name in ("python.exe",) if windows else ("python", "python3"):
            if not _exact(binaries, name):
                continue
            exe = bin_dir / name
            if windows and _is_link_or_reparse(exe.lstat()):
                raise LaunchError("link_in_path")
            if not exe.is_file() or (not windows and not os.access(exe, os.X_OK)):
                raise LaunchError("invalid_interpreter")
            # Preserve the POSIX venv path, even for a bin/python symlink.
            return exe
    raise LaunchError("interpreter_not_found")


def select_source(
    sources: list[ArchiveSource],
    provider: str,
    profile: str | None,
) -> ArchiveSource:
    """Select one exact qualified archive source by provider and optional profile."""
    if not isinstance(sources, Sequence) or isinstance(sources, (str, bytes)):
        raise LaunchError("invalid_sources")
    for item in sources:
        if not isinstance(item, ArchiveSource):
            raise LaunchError("invalid_sources")

    valid_provider = _validate_qualified_provider(provider)
    primary = [
        s for s in sources if s.provider == provider and s.profile in _PRIMARY_ALIASES
    ]
    if len({s.profile for s in primary}) > 1:
        raise LaunchError("conflicting_profile_alias")
    valid_profile: str | None = None
    if profile is not None:
        valid_profile = _validate_profile(profile)

    matches = [
        src
        for src in sources
        if src.provider == valid_provider
        and (valid_profile is None or src.profile == valid_profile)
    ]
    if not matches:
        raise LaunchError("source_not_found")
    if len(matches) > 1:
        raise LaunchError("ambiguous_source")

    selected = matches[0]
    _validate_profile(selected.profile)
    # progress.json belongs to one output directory, even across provider slugs.
    if any(
        s is not selected and _same_dir(s.index.parent, selected.index.parent)
        for s in sources
    ):
        raise LaunchError("shared_output_dir")
    return selected


def plan(
    source: ArchiveSource,
    home: Path,
    mode: str,
) -> tuple[tuple[str, ...], Path]:
    """Build exact ``(argv, cwd)`` for one qualified PaperPull app invocation."""
    if not isinstance(source, ArchiveSource):
        raise LaunchError("invalid_source")
    provider = _validate_qualified_provider(source.provider)
    profile = _validate_profile(source.profile)
    index_path = _validate_source_index(source)

    if not isinstance(mode, str) or mode not in _MODE_FLAGS:
        raise LaunchError("invalid_mode")

    valid_home = _validate_home(home)
    home_entries = _directory(valid_home, "home_not_found", "invalid_home")
    _verify_pinned_version(valid_home, home_entries)
    _exact(home_entries, "apps", "apps_dir_not_found")
    apps = valid_home / "apps"
    _exact(
        _directory(apps, "apps_dir_not_found", "invalid_app_dir"),
        provider,
        "app_dir_not_found",
    )
    app_dir = apps / provider
    app_entries = _directory(app_dir, "app_dir_not_found", "invalid_app_dir")
    script_name = _SCRIPTS[provider]
    _exact(app_entries, script_name, "script_not_found")
    script_path = app_dir / script_name
    if _is_link_or_reparse(script_path.lstat()):
        raise LaunchError("link_in_path")
    if not script_path.is_file():
        raise LaunchError("not_regular_file")
    python_path = _interpreter(valid_home, app_dir, home_entries, app_entries)

    config_path = _select_and_validate_config(
        app_dir=app_dir,
        app_entries=app_entries,
        profile=profile,
        expected_output_dir=index_path.parent,
    )

    argv: tuple[str, ...] = (
        str(python_path),
        "-E",
        "-X",
        "utf8",
        "-s",
        str(script_path),
        *_MODE_FLAGS[mode],
        "--config",
        str(config_path),
    )
    return argv, app_dir


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]
    app: Path
    config: bytes = field(repr=False)
    paths: tuple[Path, ...]
    port: int
    budget: int | None


def _unique_config(items: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(items)
    if len(obj) != len(items):
        raise LaunchError("ambiguous_config")
    return obj


def prepare_launch(
    source: ArchiveSource, home: Path, mode: str, budget: int | None = None
) -> Launch:
    """Bind the exact validated configuration to one invocation and its locks."""
    argv, app = plan(source, home, mode)
    raw = _read_bounded(
        Path(argv[-1]),
        app,
        limit=_MAX_CONFIG_BYTES,
        missing_code="config_not_found",
        unreadable_code="config_unreadable",
    )
    try:
        config = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_config)
        if not isinstance(config, dict):
            raise LaunchError("invalid_config")
        json.dumps(config, allow_nan=False)
    except (ValueError, RecursionError):
        raise LaunchError("invalid_config") from None
    amazon = source.provider == "amazon"
    pilot = "pilot_online" if amazon else "pilot_count"
    requested = config.get(pilot, 5)
    if type(requested) is not int or not 1 <= requested <= 5:
        raise LaunchError("invalid_pilot_budget")
    if budget is not None and (
        type(budget) is not int or not 1 <= budget <= 5 or mode == "all"
    ):
        raise LaunchError("invalid_budget")
    if mode == "pilot":
        budget = requested if budget is None else budget
        config[pilot] = budget
    elif mode == "resume":
        budget = 5 if budget is None else budget
        flag = "--max-purchases" if amazon else "--max-docs"
        argv = (*argv[:-2], flag, str(budget), *argv[-2:])
    output = _resolve_output_dir(config.get("output_dir"), app_dir=app)
    if not _same_dir(output, source.index.parent):
        raise LaunchError("output_dir_mismatch")
    profile = _resolve_output_dir(
        config.get("profile_dir", source.provider + "-browser-profile"), app_dir=app
    )
    config.update(output_dir=str(output), profile_dir=str(profile))
    paths = {output, profile}
    for brand in (
        "chromium",
        "microsoftedge",
        "googlechrome",
        "brave",
        "vivaldi",
        "opera",
    ):
        other = profile.with_name(profile.name + "-" + brand)
        _assert_no_links_in_existing_ancestors(other)
        paths.add(other)

    def documents(value: object) -> str:
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise LaunchError("invalid_documents_dir")
        path = _resolve_output_dir(value, app_dir=app)
        if not any(path.is_relative_to(root.resolve()) for root in source.roots):
            raise LaunchError("outside_approved_roots")
        paths.add(path)
        return str(path)

    if config.get("documents_dir") not in (None, ""):
        config["documents_dir"] = documents(config["documents_dir"])
    if "account_documents_dirs" in config:
        folders = config["account_documents_dirs"]
        if not isinstance(folders, dict):
            raise LaunchError("invalid_documents_dir")
        config["account_documents_dirs"] = {
            account: documents(path) for account, path in folders.items()
        }
    port = 0
    endpoint = config.get("cdp_url", "")
    if endpoint != "":
        if not isinstance(endpoint, str):
            raise LaunchError("invalid_cdp_url")
        match = re.fullmatch(
            r"http://(?:127\.0\.0\.1|localhost|\[::1\]):([1-9][0-9]{0,4})/?",
            endpoint,
            re.IGNORECASE,
        )
        if not match or int(match[1]) > 65535:
            raise LaunchError("invalid_cdp_url")
        port = int(match[1])
    return Launch(
        argv,
        app,
        json.dumps(config, allow_nan=False).encode(),
        tuple(sorted(paths)),
        port,
        budget,
    )
