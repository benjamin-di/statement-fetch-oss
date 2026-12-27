"""Read-only discovery and private TOML loading for PaperPull archive sources.

All runtime file reads go through ``statement_fetch.archives.files.read_file``
so regular-file checks, containment, and size bounds are enforced consistently.
Errors report stable ``lower_snake_case`` codes only and never include absolute
paths, owner data, config contents, or secrets.
"""
from __future__ import annotations

import json
import os
import re
import stat
import tomllib
from collections.abc import Sequence
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from statement_fetch.archives.files import read_file
from statement_fetch.archives.models import ArchiveSource
from statement_fetch.paperpull.catalog import CATALOG, CATALOG_BY_FILENAME

_MAX_CONFIG_BYTES = 256 * 1024
_MAX_SCAN_DEPTH = 4
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_ALLOWED_SOURCE_KEYS = frozenset({
    "id",
    "persistent_id",
    "type",
    "provider",
    "profile",
    "index_root",
    "index",
    "document_roots",
    "path_maps",
})

_SKIP_DIR_NAMES = frozenset({
    "logs",
    "backups",
    "diagnostics",
    "manual review",
    "browser-profile",
    ".git",
    "__pycache__",
})

_RELOCATION_FILES = (
    "documents-folders.json",
    "documents-folders-flat.json",
)


class DiscoveryError(ValueError):
    """Privacy-safe discovery/config validation error with a stable error code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _is_filesystem_root(path: Path) -> bool:
    return path.parent == path


def _validate_text_path(raw: object, *, error_code: str = "invalid_path") -> str:
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or _CONTROL_CHAR_RE.search(raw):
        raise DiscoveryError(error_code)
    return raw


def _validate_source_id(raw: object) -> str:
    if not isinstance(raw, str) or ".." in raw or not _SAFE_ID_RE.fullmatch(raw):
        raise DiscoveryError("invalid_source_id")
    return raw


def _validate_profile(raw: object) -> str:
    if not isinstance(raw, str) or ".." in raw or not _SAFE_PROFILE_RE.fullmatch(raw):
        raise DiscoveryError("invalid_profile")
    return raw


def _validate_provider_slug(raw: object) -> str:
    if not isinstance(raw, str) or raw not in CATALOG:
        raise DiscoveryError("unknown_provider")
    if CATALOG[raw].shell:
        raise DiscoveryError("shell_provider_unsupported")
    return raw


def _has_symlink_component(path: Path, stop_at: Path | None = None) -> bool:
    """Return True if *path* or any existing parent down to *stop_at* is a symlink."""
    cur = path
    while True:
        try:
            info = cur.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return True
        else:
            if stat.S_ISLNK(info.st_mode):
                return True
        if stop_at is not None and cur == stop_at:
            return False
        if cur.parent == cur:
            return False
        cur = cur.parent


def _canonical_roots(roots: Sequence[Path]) -> tuple[Path, ...]:
    unique = {r.resolve() for r in roots}
    for r in unique:
        if not r.is_absolute() or _is_filesystem_root(r):
            raise DiscoveryError("invalid_root")
    return tuple(sorted(unique, key=lambda p: p.as_posix()))


def _ensure_within_roots(candidate: Path, approved_roots: tuple[Path, ...]) -> Path:
    resolved = candidate.resolve()
    if not resolved.is_absolute() or _is_filesystem_root(resolved):
        raise DiscoveryError("invalid_root")
    if not any(resolved.is_relative_to(root) for root in approved_roots):
        raise DiscoveryError("path_outside_root")
    # Reject symlinks inside the approved root subtree that could redirect reads.
    for root in approved_roots:
        if candidate.is_absolute() and candidate.is_relative_to(root):
            if _has_symlink_component(candidate, stop_at=root):
                raise DiscoveryError("link_in_path")
            break
    return resolved


def _resolve_untrusted_dir(
    raw: object,
    *,
    base_dir: Path,
    approved_roots: tuple[Path, ...],
) -> Path:
    text = _validate_text_path(raw, error_code="invalid_config_path")
    if text.startswith("~"):
        raise DiscoveryError("path_outside_root")
    # Reject Windows drive/UNC paths when running on POSIX untrusted configs.
    win = PureWindowsPath(text)
    if text.startswith(("\\", "//")) or (win.drive and os.name != "nt"):
        raise DiscoveryError("path_outside_root")
    p = Path(text)
    if not p.is_absolute():
        p = base_dir / p
    resolved = _ensure_within_roots(p, approved_roots)
    if resolved.exists() and not resolved.is_dir():
        raise DiscoveryError("invalid_config_path")
    return resolved


def _read_bounded_bytes(path: Path, roots: tuple[Path, ...]) -> bytes:
    try:
        return read_file(path, roots, _MAX_CONFIG_BYTES)
    except FileNotFoundError:
        raise DiscoveryError("config_not_found") from None
    except ValueError as exc:
        code = str(exc)
        if code in {
            "outside_approved_roots",
            "link_in_path",
            "not_regular_file",
            "size_limit",
            "source_changed",
        }:
            raise DiscoveryError(code) from None
        raise DiscoveryError("config_unreadable") from None
    except OSError:
        raise DiscoveryError("config_unreadable") from None


def _read_json_object(path: Path, roots: tuple[Path, ...]) -> dict[str, Any]:
    raw = _read_bounded_bytes(path, roots)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DiscoveryError("invalid_json") from None
    if not isinstance(data, dict):
        raise DiscoveryError("invalid_config")
    return data


def _read_relocation_roots(
    output_dir: Path,
    approved_roots: tuple[Path, ...],
) -> list[Path]:
    extra: list[Path] = []
    for filename in _RELOCATION_FILES:
        rel_file = output_dir / filename
        try:
            info = rel_file.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise DiscoveryError("config_unreadable") from None
        if stat.S_ISLNK(info.st_mode):
            raise DiscoveryError("link_in_path")
        if not stat.S_ISREG(info.st_mode):
            raise DiscoveryError("not_regular_file")
        raw = _read_bounded_bytes(rel_file, approved_roots)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise DiscoveryError("invalid_relocation_file") from None
        if not isinstance(data, list):
            raise DiscoveryError("invalid_relocation_file")
        for entry in data:
            extra.append(
                _resolve_untrusted_dir(
                    entry,
                    base_dir=output_dir,
                    approved_roots=approved_roots,
                )
            )
    return extra


def _config_profile_for_filename(name: str) -> str | None:
    """Return profile name for config.json or config.<NAME>.json, else None."""
    if name == "config.json":
        return "default"
    if not (name.startswith("config.") and name.endswith(".json")):
        return None
    stem = name[len("config.") : -len(".json")]
    if not stem:
        return None
    parts = [p.casefold() for p in stem.split(".")]
    if "example" in parts or "sample" in parts:
        return None
    return stem


def _derive_alias(slug: str, profile: str) -> str:
    if profile == "default":
        return _validate_source_id(slug)
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", profile.lower()).strip("-._")
    if not cleaned:
        raise DiscoveryError("invalid_profile")
    return _validate_source_id(f"{slug}-{cleaned}")


def _validate_sources(sources: Sequence[ArchiveSource]) -> list[ArchiveSource]:
    from statement_fetch.archives.acquisition import source_key

    seen_keys: set[str] = set()
    seen_ids: set[str] = set()
    seen_selectors: set[tuple[str, str]] = set()
    seen_indexes: set[Path] = set()

    for src in sources:
        _validate_source_id(src.id)
        _validate_provider_slug(src.provider)
        _validate_profile(src.profile)
        if src.id in seen_ids:
            raise DiscoveryError("duplicate_source_id")
        seen_ids.add(src.id)

        if source_key(src) in seen_keys:
            raise DiscoveryError("duplicate_source_id")
        seen_keys.add(source_key(src))
        selector = (src.provider, src.profile)
        if selector in seen_selectors:
            raise DiscoveryError("duplicate_selector")
        seen_selectors.add(selector)

        idx = src.index.resolve()
        if idx in seen_indexes:
            raise DiscoveryError("shared_index")
        seen_indexes.add(idx)

    return sorted(sources, key=lambda s: (s.id, s.provider, s.profile))


def _discover_installation(
    apps_dir: Path,
    approved_roots: tuple[Path, ...],
) -> list[ArchiveSource]:
    sources: list[ArchiveSource] = []
    for app_dir in sorted(apps_dir.iterdir(), key=lambda p: p.name):
        try:
            info = app_dir.lstat()
        except OSError:
            raise DiscoveryError("config_unreadable") from None
        if stat.S_ISLNK(info.st_mode):
            _ensure_within_roots(app_dir, approved_roots)
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue

        configs: list[tuple[str, Path]] = []
        for child in sorted(app_dir.iterdir(), key=lambda p: p.name):
            profile = _config_profile_for_filename(child.name)
            if profile is None:
                continue
            configs.append((profile, child))

        if not configs:
            continue

        slug = _validate_provider_slug(app_dir.name)
        provider = CATALOG[slug]

        # Ensure deterministic order: default config.json first, then named profiles.
        configs.sort(key=lambda item: (0 if item[0] == "default" else 1, item[0]))

        for profile, cfg_path in configs:
            _validate_profile(profile)
            data = _read_json_object(cfg_path, approved_roots)

            raw_output = data.get("output_dir", ".")
            if raw_output in (None, ""):
                raw_output = "."
            output_dir = _resolve_untrusted_dir(
                raw_output,
                base_dir=app_dir,
                approved_roots=approved_roots,
            )

            doc_roots: list[Path] = [output_dir]
            if "documents_dir" in data and data["documents_dir"] not in (None, ""):
                doc_roots.append(
                    _resolve_untrusted_dir(
                        data["documents_dir"],
                        base_dir=app_dir,
                        approved_roots=approved_roots,
                    )
                )

            if "account_documents_dirs" in data and data["account_documents_dirs"] is not None:
                acct_dirs = data["account_documents_dirs"]
                if not isinstance(acct_dirs, dict):
                    raise DiscoveryError("invalid_config")
                for _, raw_dir in sorted(acct_dirs.items(), key=lambda kv: str(kv[0])):
                    if raw_dir in (None, ""):
                        continue
                    doc_roots.append(
                        _resolve_untrusted_dir(
                            raw_dir,
                            base_dir=app_dir,
                            approved_roots=approved_roots,
                        )
                    )

            doc_roots.extend(_read_relocation_roots(output_dir, approved_roots))

            index_candidate = output_dir / provider.filename
            index_path = _ensure_within_roots(index_candidate, approved_roots)
            if index_path.exists() and not index_path.is_file():
                raise DiscoveryError("invalid_index_path")

            sources.append(
                ArchiveSource(
                    id=_derive_alias(slug, profile),
                    provider=slug,
                    profile=profile,
                    index=index_path,
                    roots=_canonical_roots(doc_roots),
                )
            )
    return sources


def _discover_historical(
    root: Path,
    approved_roots: tuple[Path, ...],
) -> list[ArchiveSource]:
    matches: list[tuple[str, Path, list[Path]]] = []

    def _scan(directory: Path, depth: int) -> None:
        if depth > _MAX_SCAN_DEPTH:
            return
        csv_hits: list[tuple[str, Path]] = []
        subdirs: list[Path] = []

        for child in sorted(directory.iterdir(), key=lambda p: p.name):
            try:
                info = child.lstat()
            except OSError as exc:
                raise DiscoveryError("config_unreadable") from exc
            if stat.S_ISLNK(info.st_mode):
                # Reject any symlink that escapes approved roots or points to a known index.
                target = _ensure_within_roots(child, approved_roots)
                if child.name in CATALOG_BY_FILENAME or target.name in CATALOG_BY_FILENAME:
                    raise DiscoveryError("link_in_path")
                continue
            if stat.S_ISDIR(info.st_mode):
                if child.name.casefold() not in _SKIP_DIR_NAMES:
                    subdirs.append(child)
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            slug = CATALOG_BY_FILENAME.get(child.name)
            if slug is not None:
                _validate_provider_slug(slug)
                csv_hits.append((slug, child))

        if len(csv_hits) > 1:
            raise DiscoveryError("ambiguous_index_directory")
        if len(csv_hits) == 1:
            slug, index_path = csv_hits[0]
            doc_roots = [directory, *_read_relocation_roots(directory, approved_roots)]
            matches.append((slug, index_path.resolve(), doc_roots))
            return

        for sub in subdirs:
            _scan(sub, depth + 1)

    _scan(root, 0)

    # Count occurrences per slug to assign profiles deterministically.
    counts: dict[str, int] = {}
    for slug, _, _ in matches:
        counts[slug] = counts.get(slug, 0) + 1

    sources: list[ArchiveSource] = []
    for slug, index_path, doc_roots in matches:
        if counts[slug] == 1:
            profile = "default"
        else:
            rel_parent = index_path.parent.relative_to(root)
            raw_profile = "-".join(rel_parent.parts) if rel_parent.parts else "root"
            cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_profile).strip("-._")
            profile = _validate_profile(cleaned)
        sources.append(
            ArchiveSource(
                id=_derive_alias(slug, profile),
                provider=slug,
                profile=profile,
                index=index_path,
                roots=_canonical_roots(doc_roots),
            )
        )
    return sources


def discover(
    root: Path,
    *,
    approved_roots: Sequence[Path] = (),
) -> list[ArchiveSource]:
    """Discover PaperPull archive sources under *root* without executing any app.

    Supports:
    - An explicit index file matching a provider's resolved filename.
    - A PaperPull installation root containing ``apps/<slug>/config*.json``
      (ignoring ``config.example.json`` and sample files).
    - A historical output root (or parent of historical output folders)
      containing provider index CSVs matching resolved catalog filenames.

    Any path referenced by discovered configs or relocation files must stay
    within *root* (or explicitly passed *approved_roots*).
    """
    if not isinstance(root, Path):
        raise DiscoveryError("invalid_root")
    try:
        info = root.lstat()
    except FileNotFoundError:
        raise DiscoveryError("root_not_found") from None
    except OSError:
        raise DiscoveryError("invalid_root") from None
    if stat.S_ISLNK(info.st_mode):
        raise DiscoveryError("link_in_path")

    resolved_root = root.resolve()
    extra_roots: list[Path] = []
    for ar in approved_roots:
        if not isinstance(ar, Path) or not ar.is_absolute():
            raise DiscoveryError("invalid_root")
        ar_resolved = ar.resolve()
        if _is_filesystem_root(ar_resolved):
            raise DiscoveryError("invalid_root")
        extra_roots.append(ar_resolved)

    if stat.S_ISREG(info.st_mode):
        base_root = resolved_root.parent
        trust_roots = _canonical_roots((base_root, *extra_roots))
        slug = CATALOG_BY_FILENAME.get(resolved_root.name)
        if slug is None:
            raise DiscoveryError("unknown_index_file")
        _validate_provider_slug(slug)
        doc_roots = [base_root, *_read_relocation_roots(base_root, trust_roots)]
        source = ArchiveSource(
            id=_derive_alias(slug, "default"),
            provider=slug,
            profile="default",
            index=resolved_root,
            roots=_canonical_roots(doc_roots),
        )
        return _validate_sources([source])

    if not stat.S_ISDIR(info.st_mode):
        raise DiscoveryError("invalid_root")

    trust_roots = _canonical_roots((resolved_root, *extra_roots))
    apps_dir = resolved_root / "apps"
    if apps_dir.exists():
        apps_info = apps_dir.lstat()
        if stat.S_ISLNK(apps_info.st_mode):
            raise DiscoveryError("link_in_path")
        if stat.S_ISDIR(apps_info.st_mode):
            sources = _discover_installation(apps_dir, trust_roots)
            return _validate_sources(sources)

    sources = _discover_historical(resolved_root, trust_roots)
    return _validate_sources(sources)


def _normalize_path_map_origin(raw_from: object) -> tuple[str, PurePath]:
    text = _validate_text_path(raw_from, error_code="invalid_path_map")
    win = PureWindowsPath(text)
    if text.startswith(("\\", "//")) or (win.drive and not win.is_absolute()):
        raise DiscoveryError("invalid_path_map")
    origin: PurePath = win if win.drive or "\\" in text else PurePosixPath(text)
    if not origin.is_absolute():
        raise DiscoveryError("invalid_path_map")
    parts = origin.parts[1:] if origin.anchor else origin.parts
    if not parts or any(p in {".", ".."} for p in parts):
        raise DiscoveryError("invalid_path_map")
    return str(origin), origin


def _parse_path_maps(
    raw_maps: object,
    approved_roots: tuple[Path, ...],
) -> tuple[tuple[str, Path], ...]:
    if raw_maps is None:
        return ()
    if not isinstance(raw_maps, list):
        raise DiscoveryError("invalid_path_map")

    parsed: list[tuple[str, PurePath, Path]] = []
    for entry in raw_maps:
        if not isinstance(entry, dict) or set(entry.keys()) != {"from", "to"}:
            raise DiscoveryError("invalid_path_map")
        canonical_from, origin_path = _normalize_path_map_origin(entry["from"])
        raw_to = _validate_text_path(entry["to"], error_code="invalid_path_map")
        to_path = Path(raw_to)
        if not to_path.is_absolute():
            raise DiscoveryError("invalid_path_map")
        resolved_to = to_path.resolve()
        if _is_filesystem_root(resolved_to):
            raise DiscoveryError("unapproved_path_map_target")
        if not any(resolved_to.is_relative_to(r) for r in approved_roots):
            raise DiscoveryError("unapproved_path_map_target")
        if _has_symlink_component(to_path):
            raise DiscoveryError("link_in_path")
        parsed.append((canonical_from, origin_path, resolved_to))

    # Reject duplicate or overlapping origin prefixes (same path family).
    for i, (_, origin_a, _) in enumerate(parsed):
        for _, origin_b, _ in parsed[i + 1 :]:
            if type(origin_a) is not type(origin_b):
                continue
            if origin_a.is_relative_to(origin_b) or origin_b.is_relative_to(origin_a):
                raise DiscoveryError("overlapping_path_map")

    parsed.sort(key=lambda item: item[0])
    return tuple((canonical_from, target) for canonical_from, _, target in parsed)


def _parse_absolute_dir(raw: object, *, error_code: str = "invalid_root") -> Path:
    text = _validate_text_path(raw, error_code=error_code)
    p = Path(text)
    if not p.is_absolute():
        raise DiscoveryError("relative_path_not_allowed")
    if ".." in p.parts:
        raise DiscoveryError("path_traversal_not_allowed")
    if _has_symlink_component(p):
        raise DiscoveryError("link_in_path")
    resolved = p.resolve()
    if _is_filesystem_root(resolved):
        raise DiscoveryError(error_code)
    return resolved


def load_sources(config: Path) -> list[ArchiveSource]:
    """Load and validate PaperPull archive sources from a private TOML file."""
    if not isinstance(config, Path):
        raise DiscoveryError("invalid_config")
    try:
        cfg_info = config.lstat()
    except FileNotFoundError:
        raise DiscoveryError("config_not_found") from None
    except OSError:
        raise DiscoveryError("config_unreadable") from None
    if stat.S_ISLNK(cfg_info.st_mode):
        raise DiscoveryError("link_in_path")
    resolved_cfg = config.resolve()
    raw_bytes = _read_bounded_bytes(resolved_cfg, (resolved_cfg.parent,))
    try:
        doc = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise DiscoveryError("invalid_toml") from None

    if not isinstance(doc, dict) or "sources" not in doc:
        raise DiscoveryError("invalid_config")
    raw_sources = doc["sources"]
    if not isinstance(raw_sources, list):
        raise DiscoveryError("invalid_config")

    sources: list[ArchiveSource] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            raise DiscoveryError("invalid_config")
        unknown_keys = set(item.keys()) - _ALLOWED_SOURCE_KEYS
        if unknown_keys:
            raise DiscoveryError("unknown_config_key")

        source_id = _validate_source_id(item.get("id"))
        source_type = item.get("type")
        if source_type != "paperpull":
            raise DiscoveryError("unsupported_source_type")
        provider_slug = _validate_provider_slug(item.get("provider"))
        provider = CATALOG[provider_slug]
        profile = _validate_profile(item.get("profile", "default"))

        persistent = item.get("persistent_id", "")
        if not isinstance(persistent, str) or (persistent and not re.fullmatch(r"[a-f0-9]{64}", persistent)):
            raise DiscoveryError("invalid_persistent_id")
        raw_index_root = item.get("index_root")
        raw_index = item.get("index")
        if raw_index_root is None and raw_index is None:
            raise DiscoveryError("missing_index_selector")

        index_root: Path | None = None
        if raw_index_root is not None:
            index_root = _parse_absolute_dir(raw_index_root, error_code="invalid_root")

        if raw_index is not None:
            index_text = _validate_text_path(raw_index, error_code="invalid_index_path")
            raw_idx_path = Path(index_text)
            if ".." in raw_idx_path.parts:
                raise DiscoveryError("path_traversal_not_allowed")
            if index_root is not None:
                candidate = raw_idx_path if raw_idx_path.is_absolute() else index_root / raw_idx_path
                if _has_symlink_component(candidate, stop_at=index_root):
                    raise DiscoveryError("link_in_path")
                index_path = candidate.resolve()
                if not index_path.is_relative_to(index_root):
                    raise DiscoveryError("path_outside_root")
            else:
                if not raw_idx_path.is_absolute():
                    raise DiscoveryError("relative_path_not_allowed")
                if _has_symlink_component(raw_idx_path):
                    raise DiscoveryError("link_in_path")
                index_path = raw_idx_path.resolve()
                if _is_filesystem_root(index_path.parent):
                    raise DiscoveryError("invalid_root")
                index_root = index_path.parent
        else:
            assert index_root is not None
            candidate = index_root / provider.filename
            if _has_symlink_component(candidate, stop_at=index_root):
                raise DiscoveryError("link_in_path")
            index_path = candidate.resolve()
            if not index_path.is_relative_to(index_root):
                raise DiscoveryError("path_outside_root")

        # Reject explicit index whose filename belongs to a different provider.
        matched_slug = CATALOG_BY_FILENAME.get(index_path.name)
        if matched_slug is not None and matched_slug != provider_slug:
            raise DiscoveryError("provider_index_mismatch")
        if index_path.exists() and not index_path.is_file():
            raise DiscoveryError("invalid_index_path")

        raw_doc_roots = item.get("document_roots", [])
        if not isinstance(raw_doc_roots, list):
            raise DiscoveryError("invalid_root")
        doc_roots: list[Path] = [index_root]
        for raw_dr in raw_doc_roots:
            doc_roots.append(_parse_absolute_dir(raw_dr, error_code="invalid_root"))

        approved_roots = _canonical_roots(doc_roots)
        path_maps = _parse_path_maps(item.get("path_maps"), approved_roots)

        sources.append(
            ArchiveSource(
                id=source_id,
                provider=provider_slug,
                profile=profile,
                index=index_path,
                roots=approved_roots,
                path_maps=path_maps,
                persistent_id=persistent,
            )
        )

    return _validate_sources(sources)
