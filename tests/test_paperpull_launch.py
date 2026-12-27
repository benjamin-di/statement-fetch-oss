"""Tests for exact launch planning of qualified local PaperPull apps."""
from __future__ import annotations

import json
import re
import stat
from pathlib import Path

import pytest

from statement_fetch.archives.models import ArchiveSource
from statement_fetch.paperpull import CATALOG, UPSTREAM_VERSION
from statement_fetch.paperpull import launch
from statement_fetch.paperpull.launch import QUALIFIED, LaunchError, plan, select_source

_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _assert_private_error(
    exc_info: pytest.ExceptionInfo[ValueError],
    expected_code: str,
    *forbidden: str,
) -> None:
    err = exc_info.value
    assert isinstance(err, ValueError)
    assert isinstance(err, LaunchError)
    assert err.code == expected_code
    assert str(err) == expected_code
    assert _CODE_RE.fullmatch(err.code)
    assert err.__cause__ is None
    rendered = f"{err} {err!r}"
    for secret in forbidden:
        assert secret not in rendered


def _make_executable(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)


def _build_home(
    tmp_path: Path,
    *,
    slug: str = "chase",
    script: str = "chase_docs.py",
    version: str = f"{UPSTREAM_VERSION}\n",
    configs: dict[str, object] | None = None,
    app_venv: bool = True,
    gui_venv: bool = False,
) -> tuple[Path, Path]:
    home = tmp_path / "paperpull-home"
    app_dir = home / "apps" / slug
    app_dir.mkdir(parents=True, exist_ok=True)
    (home / "VERSION").write_text(version, encoding="utf-8")
    (app_dir / script).write_text("# synthetic app script\n", encoding="utf-8")

    if app_venv:
        _make_executable(app_dir / ".venv" / "bin" / "python")
    if gui_venv:
        _make_executable(home / "gui" / ".venv" / "bin" / "python")

    if configs is None:
        configs = {"config.json": {"owner": "Pat Synthetic", "output_dir": "."}}
    for name, payload in configs.items():
        if isinstance(payload, str):
            (app_dir / name).write_text(payload, encoding="utf-8")
        else:
            (app_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    return home, app_dir


def _make_source(
    provider: str,
    profile: str,
    output_dir: Path,
    *,
    filename: str | None = None,
) -> ArchiveSource:
    idx_name = filename if filename is not None else CATALOG[provider].filename
    return ArchiveSource(
        id=provider if profile == "default" else f"{provider}-{profile}",
        provider=provider,
        profile=profile,
        index=output_dir / idx_name,
        roots=(output_dir,),
    )


# ---------------------------------------------------------------------------
# select_source contract
# ---------------------------------------------------------------------------


def test_qualified_constant_and_select_source_exact_unique(tmp_path: Path) -> None:
    assert QUALIFIED == frozenset({"chase", "schwab", "amazon"})

    chase_default = _make_source("chase", "default", tmp_path / "chase-a")
    chase_spouse = _make_source("chase", "spouse", tmp_path / "chase-b")
    schwab_primary = _make_source("schwab", "primary", tmp_path / "schwab-a")
    amazon_default = _make_source("amazon", "default", tmp_path / "amazon-a")
    sources = [chase_default, chase_spouse, schwab_primary, amazon_default]

    assert select_source(sources, "schwab", None) == schwab_primary
    assert select_source(sources, "schwab", "primary") == schwab_primary
    assert select_source(sources, "amazon", None) == amazon_default
    assert select_source(sources, "chase", "default") == chase_default
    assert select_source(sources, "chase", "spouse") == chase_spouse


def test_select_source_rejects_fuzzy_case_shells_unqualified_and_ambiguity(tmp_path: Path) -> None:
    chase_default = _make_source("chase", "default", tmp_path / "chase-a")
    chase_spouse = _make_source("chase", "spouse", tmp_path / "chase-b")
    chase_dup = _make_source("chase", "spouse", tmp_path / "chase-c")
    citi_src = _make_source("citi", "default", tmp_path / "citi")
    sources = [chase_default, chase_spouse, citi_src]

    # Ambiguous when profile is omitted and two profiles exist.
    with pytest.raises(ValueError) as exc_info:
        select_source(sources, "chase", None)
    _assert_private_error(exc_info, "ambiguous_source")

    # Duplicate exact (provider, profile) rejected.
    with pytest.raises(ValueError) as exc_info:
        select_source([chase_spouse, chase_dup], "chase", "spouse")
    _assert_private_error(exc_info, "ambiguous_source")

    # Exact case required for provider and profile.
    with pytest.raises(ValueError) as exc_info:
        select_source(sources, "Chase", "default")
    _assert_private_error(exc_info, "unknown_provider")

    with pytest.raises(ValueError) as exc_info:
        select_source(sources, "chase", "Spouse")
    _assert_private_error(exc_info, "source_not_found")

    # No fuzzy matching.
    with pytest.raises(ValueError) as exc_info:
        select_source(sources, "chas", None)
    _assert_private_error(exc_info, "unknown_provider")

    # Shell provider rejected.
    with pytest.raises(ValueError) as exc_info:
        select_source(sources, "cibc", None)
    _assert_private_error(exc_info, "shell_provider_unsupported")

    # Non-qualified real provider rejected.
    with pytest.raises(ValueError) as exc_info:
        select_source(sources, "citi", None)
    _assert_private_error(exc_info, "provider_not_qualified")

    # Unsafe or sample profile names rejected.
    for bad_profile in ("", "../evil", "example", "sample", "spouse.example", "a\nb"):
        with pytest.raises(ValueError) as exc_info:
            select_source(sources, "chase", bad_profile)
        _assert_private_error(exc_info, "invalid_profile")

    # Invalid sources container rejected.
    with pytest.raises(ValueError) as exc_info:
        select_source("not-a-list", "chase", None)  # type: ignore[arg-type]
    _assert_private_error(exc_info, "invalid_sources")


# ---------------------------------------------------------------------------
# plan happy paths (all 3 qualified providers, modes, profiles, venvs)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slug", "script"),
    [
        ("chase", "chase_docs.py"),
        ("schwab", "schwab_docs.py"),
        ("amazon", "amazon_receipts.py"),
    ],
)
@pytest.mark.parametrize(
    ("mode", "expected_mode_flags"),
    [
        ("pilot", ("--pilot",)),
        ("resume", ("--resume",)),
        ("all", ("--all", "--yes")),
    ],
)
def test_plan_qualified_providers_and_modes(
    tmp_path: Path,
    slug: str,
    script: str,
    mode: str,
    expected_mode_flags: tuple[str, ...],
) -> None:
    home, app_dir = _build_home(tmp_path, slug=slug, script=script)
    source = _make_source(slug, "default", app_dir)

    argv, cwd = plan(source, home, mode)

    assert cwd == app_dir
    assert argv == (
        str(app_dir / ".venv" / "bin" / "python"),
        "-E",
        "-X",
        "utf8",
        "-s",
        str(app_dir / script),
        *expected_mode_flags,
        "--config",
        str(app_dir / "config.json"),
    )
    if mode != "all":
        assert "--yes" not in argv


def test_plan_primary_and_default_aliases_named_profile_and_relative_output(
    tmp_path: Path,
) -> None:
    out_primary = tmp_path / "paperpull-home" / "out" / "chase-primary"
    out_spouse = tmp_path / "paperpull-home" / "out" / "chase-spouse"
    out_primary.mkdir(parents=True)
    # Leave out_spouse non-existent to verify pre-first-run planning works cleanly.

    home, app_dir = _build_home(
        tmp_path,
        slug="chase",
        script="chase_docs.py",
        configs={
            "config.json": {"owner": "Pat", "output_dir": "../../out/chase-primary"},
            "config.spouse.json": {"owner": "Alex", "output_dir": "../../out/chase-spouse"},
            # Example/sample files pointing at the same output must be ignored.
            "config.example.json": {"owner": "Ex", "output_dir": "../../out/chase-primary"},
            "config.spouse.sample.json": {"owner": "Sample", "output_dir": "../../out/chase-spouse"},
        },
    )

    for alias in ("default", "primary"):
        src = _make_source("chase", alias, out_primary)
        argv, cwd = plan(src, home, "pilot")
        assert cwd == app_dir
        assert argv[-2:] == ("--config", str(app_dir / "config.json"))

    spouse_src = _make_source("chase", "spouse", out_spouse)
    argv, cwd = plan(spouse_src, home, "resume")
    assert cwd == app_dir
    assert argv[-2:] == ("--config", str(app_dir / "config.spouse.json"))


def test_plan_interpreter_selection_symlinks_gui_fallback_and_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Normal POSIX venv bin/python symlink is allowed and argv[0] preserves venv path.
    real_py = tmp_path / "real-python"
    _make_executable(real_py)
    home, app_dir = _build_home(tmp_path, app_venv=False, gui_venv=True)
    bin_dir = app_dir / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    venv_py = bin_dir / "python"
    venv_py.symlink_to(real_py)

    src = _make_source("chase", "default", app_dir)
    argv, _ = plan(src, home, "pilot")
    assert argv[0] == str(venv_py)
    assert argv[0] != str(real_py)

    # 2. Fallback to app/.venv/bin/python3 when bin/python is absent.
    venv_py.unlink()
    py3 = bin_dir / "python3"
    _make_executable(py3)
    argv, _ = plan(src, home, "pilot")
    assert argv[0] == str(py3)

    # 3. Fallback to home/gui/.venv/bin/python when app/.venv is absent.
    py3.unlink()
    bin_dir.rmdir()
    (app_dir / ".venv").rmdir()
    argv, _ = plan(src, home, "pilot")
    assert argv[0] == str(home / "gui" / ".venv" / "bin" / "python")

    # 4. Windows layout uses Scripts/python.exe and rejects symlinked python.exe.
    monkeypatch.setattr(launch.sys, "platform", "win32")
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "interpreter_not_found", str(home))

    win_py = app_dir / ".venv" / "Scripts" / "python.exe"
    win_py.parent.mkdir(parents=True)
    win_py.write_bytes(b"MZ")
    argv, _ = plan(src, home, "pilot")
    assert argv[0] == str(win_py)

    win_py.unlink()
    win_py.symlink_to(real_py)
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(home))


# ---------------------------------------------------------------------------
# Fail-closed validation: VERSION, modes, venv links, configs, collisions
# ---------------------------------------------------------------------------


def test_plan_rejects_bad_version_and_home_and_mode(tmp_path: Path) -> None:
    home, app_dir = _build_home(tmp_path)
    src = _make_source("chase", "default", app_dir)

    # Invalid mode.
    for bad_mode in ("ALL", "--pilot", "login", "setup", "discover", ""):
        with pytest.raises(ValueError) as exc_info:
            plan(src, home, bad_mode)
        _assert_private_error(exc_info, "invalid_mode", str(home))

    # Relative home and filesystem root rejected.
    with pytest.raises(ValueError) as exc_info:
        plan(src, Path("relative/home"), "pilot")
    _assert_private_error(exc_info, "invalid_home")

    with pytest.raises(ValueError) as exc_info:
        plan(src, Path("/"), "pilot")
    _assert_private_error(exc_info, "invalid_home")

    # Symlinked home rejected.
    link_home = tmp_path / "home-link"
    link_home.symlink_to(home)
    with pytest.raises(ValueError) as exc_info:
        plan(src, link_home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(link_home))

    # Wrong VERSION content.
    (home / "VERSION").write_text("0.81.0\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "unsupported_version", str(home))

    # Oversized VERSION file.
    (home / "VERSION").write_text("0.82.0" + (" " * 256), encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "size_limit", str(home))

    # Symlinked VERSION file.
    outside_ver = tmp_path / "ver.txt"
    outside_ver.write_text(f"{UPSTREAM_VERSION}\n", encoding="utf-8")
    (home / "VERSION").unlink()
    (home / "VERSION").symlink_to(outside_ver)
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(outside_ver))

    # Wrong-case VERSION filename.
    (home / "VERSION").unlink()
    (home / "version").write_text(f"{UPSTREAM_VERSION}\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "path_case_mismatch", str(home))


def test_plan_rejects_no_path_fallback_and_unsafe_venv_links(tmp_path: Path) -> None:
    home, app_dir = _build_home(tmp_path, app_venv=False, gui_venv=False)
    src = _make_source("chase", "default", app_dir)

    # No app/.venv and no gui/.venv -> never fall back to PATH or sys.executable.
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "interpreter_not_found", str(home))

    # Symlinked .venv directory rejected even if gui/.venv exists.
    _make_executable(home / "gui" / ".venv" / "bin" / "python")
    external_venv = tmp_path / "ext-venv"
    _make_executable(external_venv / "bin" / "python")
    (app_dir / ".venv").symlink_to(external_venv)
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(external_venv))

    # Symlinked bin directory rejected.
    (app_dir / ".venv").unlink()
    (app_dir / ".venv").mkdir()
    (app_dir / ".venv" / "bin").symlink_to(external_venv / "bin")
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(external_venv))

    # Dangling bin/python symlink rejected.
    (app_dir / ".venv" / "bin").unlink()
    (app_dir / ".venv" / "bin").mkdir()
    (app_dir / ".venv" / "bin" / "python").symlink_to(tmp_path / "does-not-exist")
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "invalid_interpreter", str(home))

    # Non-executable bin/python rejected.
    (app_dir / ".venv" / "bin" / "python").unlink()
    non_exec = app_dir / ".venv" / "bin" / "python"
    non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    non_exec.chmod(stat.S_IRUSR | stat.S_IWUSR)
    with pytest.raises(ValueError) as exc_info:
        plan(src, home, "pilot")
    _assert_private_error(exc_info, "invalid_interpreter", str(home))


def test_plan_rejects_conflicting_aliases_case_collisions_and_sibling_shared_output(
    tmp_path: Path,
) -> None:
    out_a = tmp_path / "out-a"
    out_b = tmp_path / "out-b"
    out_a.mkdir()
    out_b.mkdir()

    # 1. Conflicting alias: config.primary.json alongside config.json.
    home1, _ = _build_home(
        tmp_path / "case1",
        configs={
            "config.json": {"output_dir": str(out_a)},
            "config.primary.json": {"output_dir": str(out_b)},
        },
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", out_a), home1, "pilot")
    _assert_private_error(exc_info, "conflicting_profile_alias", str(home1))

    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "primary", out_a), home1, "pilot")
    _assert_private_error(exc_info, "conflicting_profile_alias", str(home1))

    # 2. Case-variant alias profile name "Primary" rejected.
    home2, _ = _build_home(
        tmp_path / "case2",
        configs={"config.Primary.json": {"output_dir": str(out_a)}},
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "Primary", out_a), home2, "pilot")
    _assert_private_error(exc_info, "conflicting_profile_alias", str(home2))

    # 3. Case mismatch on config filename (e.g. case-insensitive FS risk).
    home3, _ = _build_home(
        tmp_path / "case3",
        configs={"config.Spouse.json": {"output_dir": str(out_a)}},
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "spouse", out_a), home3, "pilot")
    _assert_private_error(exc_info, "config_case_mismatch", str(home3))

    # 4. Case-insensitive collision: config.spouse.json and config.Spouse.json.
    home4, _ = _build_home(
        tmp_path / "case4",
        configs={
            "config.spouse.json": {"output_dir": str(out_a)},
            "config.Spouse.json": {"output_dir": str(out_b)},
        },
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "spouse", out_a), home4, "pilot")
    _assert_private_error(exc_info, "ambiguous_config", str(home4))

    # 5. Sibling config pointing at the same output_dir (even via different relative spelling).
    home5, app5 = _build_home(
        tmp_path / "case5",
        configs={
            "config.json": {"owner": "OwnerA", "output_dir": "."},
            "config.spouse.json": {"owner": "OwnerB", "output_dir": "../chase"},
        },
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", app5), home5, "pilot")
    _assert_private_error(exc_info, "shared_output_dir", str(app5), "OwnerA", "OwnerB")

    # 6. Symlinked sibling config fails closed.
    home6, app6 = _build_home(
        tmp_path / "case6",
        configs={"config.json": {"output_dir": str(out_a)}},
    )
    (app6 / "config.spouse.json").symlink_to(app6 / "config.json")
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", out_a), home6, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(app6))


def test_plan_rejects_output_mismatch_wrong_catalog_filename_and_output_links(
    tmp_path: Path,
) -> None:
    out_a = tmp_path / "out-a"
    out_b = tmp_path / "out-b"
    out_a.mkdir()
    out_b.mkdir()
    home, app_dir = _build_home(
        tmp_path,
        configs={"config.json": {"owner": "SecretOwner", "output_dir": str(out_a)}},
    )

    # output_dir does not match source.index.parent.
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", out_b), home, "pilot")
    _assert_private_error(exc_info, "output_dir_mismatch", str(out_a), str(out_b), "SecretOwner")

    # Wrong catalog filename for provider.
    wrong_name_src = _make_source(
        "chase",
        "default",
        out_a,
        filename="Amazon Receipt Index.csv",
    )
    with pytest.raises(ValueError) as exc_info:
        plan(wrong_name_src, home, "pilot")
    _assert_private_error(exc_info, "provider_index_mismatch", str(out_a))

    # Symlink component traversed in output_dir (even with .. cancellation).
    link_sub = app_dir / "linksub"
    link_sub.symlink_to(out_b)
    (app_dir / "config.json").write_text(
        json.dumps({"output_dir": "linksub/.."}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", app_dir), home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(app_dir))

    # Tilde output_dir rejected.
    (app_dir / "config.json").write_text(
        json.dumps({"output_dir": "~/Statements/Chase"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", app_dir), home, "pilot")
    _assert_private_error(exc_info, "invalid_output_dir", "Statements")

    # Symlinked script rejected.
    (app_dir / "config.json").write_text(
        json.dumps({"output_dir": str(out_a)}),
        encoding="utf-8",
    )
    real_script = tmp_path / "other_script.py"
    real_script.write_text("# external\n", encoding="utf-8")
    (app_dir / "chase_docs.py").unlink()
    (app_dir / "chase_docs.py").symlink_to(real_script)
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", out_a), home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(real_script))


def test_plan_bounded_config_bom_and_source_index_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_a = tmp_path / "out-a"
    out_a.mkdir()
    home, app_dir = _build_home(tmp_path)

    # UTF-8 BOM config (matching upstream utf-8-sig) is accepted.
    (app_dir / "config.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"output_dir": str(out_a)}).encode("utf-8")
    )
    monkeypatch.setenv("APPS_ROOT", str(tmp_path / "ignored-env-root"))
    monkeypatch.setenv("PAPERPULL_HOME", str(tmp_path / "ignored-env-home"))
    argv, cwd = plan(_make_source("chase", "default", out_a), home, "pilot")
    assert cwd == app_dir
    assert argv[-2:] == ("--config", str(app_dir / "config.json"))

    # Oversized config (>256 KiB) rejected.
    (app_dir / "config.json").write_text(
        json.dumps({"output_dir": str(out_a), "pad": "x" * (260 * 1024)}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", out_a), home, "pilot")
    _assert_private_error(exc_info, "size_limit", str(app_dir))

    # Missing output_dir rejected (never defaults to ~/Downloads).
    (app_dir / "config.json").write_text(json.dumps({"owner": "NoOut"}), encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", out_a), home, "pilot")
    _assert_private_error(exc_info, "invalid_output_dir", "NoOut")

    # Symlinked source.index rejected.
    (app_dir / "config.json").write_text(json.dumps({"output_dir": str(out_a)}), encoding="utf-8")
    real_csv = tmp_path / "real.csv"
    real_csv.write_text("h\n", encoding="utf-8")
    idx_link = out_a / CATALOG["chase"].filename
    idx_link.symlink_to(real_csv)
    with pytest.raises(ValueError) as exc_info:
        plan(_make_source("chase", "default", out_a), home, "pilot")
    _assert_private_error(exc_info, "link_in_path", str(real_csv))
