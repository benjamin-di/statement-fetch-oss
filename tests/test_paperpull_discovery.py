"""Tests for static PaperPull catalog, discovery, TOML loading, and drift audit."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from statement_fetch.archives.files import resolve_file
from statement_fetch.paperpull import (
    CATALOG,
    CATALOG_BY_FILENAME,
    UPSTREAM_VERSION,
    Provider,
    get_provider,
    slug_for_filename,
)
from statement_fetch.paperpull.discovery import DiscoveryError, discover, load_sources

REPO_ROOT = Path(__file__).resolve().parents[1]
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_EXPECTED_SHELLS = frozenset({
    "cibc",
    "mbna",
    "officedepot",
    "progressive",
    "rocketmortgage",
    "samsclub",
})


def _assert_private_error(
    exc_info: pytest.ExceptionInfo[DiscoveryError],
    expected_code: str,
    *forbidden: str,
) -> None:
    err = exc_info.value
    assert isinstance(err, ValueError)
    assert err.code == expected_code
    assert str(err) == expected_code
    assert _CODE_RE.fullmatch(err.code)
    assert err.__cause__ is None
    rendered = f"{err} {err!r}"
    for secret in forbidden:
        assert secret not in rendered


# ---------------------------------------------------------------------------
# Catalog invariants
# ---------------------------------------------------------------------------


def test_catalog_counts_schemas_and_shell_exclusions() -> None:
    assert UPSTREAM_VERSION == "0.82.0"
    assert len(CATALOG) == 125
    assert len(CATALOG_BY_FILENAME) == 125

    implemented = {slug: prov for slug, prov in CATALOG.items() if not prov.shell}
    shells = {slug: prov for slug, prov in CATALOG.items() if prov.shell}
    assert len(implemented) == 119
    assert len(shells) == 6
    assert frozenset(shells) == _EXPECTED_SHELLS

    schemas = {s: sum(1 for p in CATALOG.values() if p.schema == s) for s in ("document", "account", "receipt")}
    assert schemas == {"document": 107, "account": 4, "receipt": 14}
    assert {s for s, p in CATALOG.items() if p.schema == "account"} == {
        "capitalone",
        "ibkr",
        "schwab",
        "vanguard",
    }

    maturities = {m: sum(1 for p in CATALOG.values() if p.maturity == m) for m in ("tested", "untested", "shell")}
    assert maturities == {"tested": 102, "untested": 17, "shell": 6}

    chase = get_provider("chase")
    assert chase == Provider(
        name="Chase",
        filename="Chase Document Index.csv",
        schema="document",
        shell=False,
        maturity="tested",
    )
    assert get_provider("Chase") is None
    assert slug_for_filename("Amazon Receipt Index.csv") == "amazon"
    assert slug_for_filename("Unknown Document Index.csv") is None


def test_discover_installation_profiles_relocations_and_ignores_examples(tmp_path: Path) -> None:
    install = tmp_path / "paperpull"
    chase_app = install / "apps" / "chase"
    chase_app.mkdir(parents=True)
    # Example file must be ignored.
    (chase_app / "config.example.json").write_text(
        json.dumps({"output_dir": "/etc", "owner": "Example Owner"}),
        encoding="utf-8",
    )
    # Shell app with only example config must be ignored (unconfigured).
    cibc_app = install / "apps" / "cibc"
    cibc_app.mkdir(parents=True)
    (cibc_app / "config.example.json").write_text(
        json.dumps({"output_dir": "."}),
        encoding="utf-8",
    )

    personal_out = install / "out" / "chase-personal"
    spouse_out = install / "out" / "chase-spouse"
    relocated = install / "relocated-docs"
    external_docs = tmp_path / "external-approved-docs"
    for d in (personal_out, spouse_out, relocated, external_docs):
        d.mkdir(parents=True)

    (personal_out / "documents-folders.json").write_text(
        json.dumps([str(relocated)]),
        encoding="utf-8",
    )
    (chase_app / "config.json").write_text(
        json.dumps({
            "owner": "Pat Synthetic",
            "output_dir": str(personal_out),
            "documents_dir": str(external_docs),
        }),
        encoding="utf-8",
    )
    (chase_app / "config.spouse.json").write_text(
        json.dumps({
            "owner": "Alex Synthetic",
            "output_dir": str(spouse_out),
        }),
        encoding="utf-8",
    )

    # Without approving external_docs, discovery must refuse external exfiltration.
    with pytest.raises(DiscoveryError) as exc_info:
        discover(install)
    _assert_private_error(exc_info, "path_outside_root", str(external_docs), "Pat Synthetic")

    # With explicit approval of external_docs, both profiles are discovered cleanly.
    sources = discover(install, approved_roots=(external_docs,))
    assert [(s.id, s.provider, s.profile) for s in sources] == [
        ("chase", "chase", "default"),
        ("chase-spouse", "chase", "spouse"),
    ]
    assert sources[0].index == personal_out / "Chase Document Index.csv"
    assert set(sources[0].roots) == {personal_out, relocated, external_docs}
    assert sources[1].index == spouse_out / "Chase Document Index.csv"
    assert sources[1].roots == (spouse_out,)


def test_discover_installation_rejects_shell_unknown_and_shared_index(tmp_path: Path) -> None:
    # Configured shell is rejected.
    shell_install = tmp_path / "shell-install"
    cibc_app = shell_install / "apps" / "cibc"
    cibc_app.mkdir(parents=True)
    (cibc_app / "config.json").write_text(json.dumps({"output_dir": "."}), encoding="utf-8")
    with pytest.raises(DiscoveryError) as exc_info:
        discover(shell_install)
    _assert_private_error(exc_info, "shell_provider_unsupported", str(shell_install))

    # Unknown configured provider is rejected.
    unknown_install = tmp_path / "unknown-install"
    mystery = unknown_install / "apps" / "not-a-provider"
    mystery.mkdir(parents=True)
    (mystery / "config.json").write_text(json.dumps({"output_dir": "."}), encoding="utf-8")
    with pytest.raises(DiscoveryError) as exc_info:
        discover(unknown_install)
    _assert_private_error(exc_info, "unknown_provider", str(unknown_install))

    # Two profiles pointing to the same output_dir share an ambiguous index.
    shared_install = tmp_path / "shared-install"
    ally_app = shared_install / "apps" / "ally"
    ally_app.mkdir(parents=True)
    (ally_app / "config.json").write_text(json.dumps({"output_dir": "."}), encoding="utf-8")
    (ally_app / "config.joint.json").write_text(json.dumps({"output_dir": "."}), encoding="utf-8")
    with pytest.raises(DiscoveryError) as exc_info:
        discover(shared_install)
    _assert_private_error(exc_info, "shared_index", str(shared_install))


def test_discover_historical_roots_and_explicit_index(tmp_path: Path) -> None:
    hist = tmp_path / "historical"
    chase_a = hist / "personal"
    chase_b = hist / "spouse"
    amazon_dir = hist / "amazon"
    schwab_dir = hist / "schwab"
    for d in (chase_a, chase_b, amazon_dir, schwab_dir):
        d.mkdir(parents=True)

    (chase_a / "Chase Document Index.csv").write_text("header\n", encoding="utf-8")
    (chase_b / "Chase Document Index.csv").write_text("header\n", encoding="utf-8")
    (amazon_dir / "Amazon Receipt Index.csv").write_text("header\n", encoding="utf-8")
    (schwab_dir / "Charles Schwab Document Index.csv").write_text("header\n", encoding="utf-8")
    # Unknown CSV must never auto-route.
    (hist / "Random Export.csv").write_text("header\n", encoding="utf-8")

    sources = discover(hist)
    assert [(s.id, s.provider, s.profile) for s in sources] == [
        ("amazon", "amazon", "default"),
        ("chase-personal", "chase", "personal"),
        ("chase-spouse", "chase", "spouse"),
        ("schwab", "schwab", "default"),
    ]

    # Explicit index file matches by exact resolved name.
    explicit = discover(amazon_dir / "Amazon Receipt Index.csv")
    assert len(explicit) == 1
    assert explicit[0].provider == "amazon"
    assert explicit[0].index == amazon_dir / "Amazon Receipt Index.csv"

    # Unknown explicit index file is rejected.
    with pytest.raises(DiscoveryError) as exc_info:
        discover(hist / "Random Export.csv")
    _assert_private_error(exc_info, "unknown_index_file", str(hist))

    # Ambiguous historical directory with two provider CSVs is rejected.
    ambig = tmp_path / "ambig"
    ambig.mkdir()
    (ambig / "Chase Document Index.csv").write_text("h\n", encoding="utf-8")
    (ambig / "Ally Document Index.csv").write_text("h\n", encoding="utf-8")
    with pytest.raises(DiscoveryError) as exc_info:
        discover(ambig)
    _assert_private_error(exc_info, "ambiguous_index_directory", str(ambig))


def test_discover_blocks_malicious_bounds_traversal_and_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside-secret"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret-data", encoding="utf-8")

    # 1. Traversal via output_dir = "../../outside-secret"
    inst1 = tmp_path / "inst-traversal"
    app1 = inst1 / "apps" / "chase"
    app1.mkdir(parents=True)
    (app1 / "config.json").write_text(
        json.dumps({"output_dir": "../../../outside-secret", "owner": "LeakOwner"}),
        encoding="utf-8",
    )
    with pytest.raises(DiscoveryError) as exc_info:
        discover(inst1)
    _assert_private_error(exc_info, "path_outside_root", str(outside), "LeakOwner")

    # 2. Tilde home escape via documents_dir = "~/Documents"
    inst2 = tmp_path / "inst-tilde"
    app2 = inst2 / "apps" / "chase"
    app2.mkdir(parents=True)
    (app2 / "config.json").write_text(
        json.dumps({"output_dir": ".", "documents_dir": "~/Documents"}),
        encoding="utf-8",
    )
    with pytest.raises(DiscoveryError) as exc_info:
        discover(inst2)
    _assert_private_error(exc_info, "path_outside_root", "Documents")

    # 3. Malicious relocation in documents-folders.json pointing outside root
    inst3 = tmp_path / "inst-reloc"
    app3 = inst3 / "apps" / "chase"
    app3.mkdir(parents=True)
    (app3 / "config.json").write_text(json.dumps({"output_dir": "."}), encoding="utf-8")
    (app3 / "documents-folders.json").write_text(json.dumps([str(outside)]), encoding="utf-8")
    with pytest.raises(DiscoveryError) as exc_info:
        discover(inst3)
    _assert_private_error(exc_info, "path_outside_root", str(outside))

    # 4. Symlink config.json escaping root
    inst4 = tmp_path / "inst-symlink-cfg"
    app4 = inst4 / "apps" / "chase"
    app4.mkdir(parents=True)
    (outside / "evil.json").write_text(json.dumps({"output_dir": "."}), encoding="utf-8")
    (app4 / "config.json").symlink_to(outside / "evil.json")
    with pytest.raises(DiscoveryError) as exc_info:
        discover(inst4)
    _assert_private_error(exc_info, "link_in_path", str(outside))

    # 5. Symlinked index CSV inside historical root
    hist_sym = tmp_path / "hist-symlink"
    hist_sym.mkdir()
    (outside / "fake.csv").write_text("h\n", encoding="utf-8")
    (hist_sym / "Chase Document Index.csv").symlink_to(outside / "fake.csv")
    with pytest.raises(DiscoveryError) as exc_info:
        discover(hist_sym)
    _assert_private_error(exc_info, "path_outside_root", str(outside))


# ---------------------------------------------------------------------------
# Private TOML loader (load_sources)
# ---------------------------------------------------------------------------


def test_load_sources_valid_toml_and_path_map_resolution(tmp_path: Path) -> None:
    chase_root = tmp_path / "archive" / "chase"
    chase_docs = tmp_path / "archive" / "chase-docs"
    amazon_root = tmp_path / "archive" / "amazon"
    for d in (chase_root, chase_docs, amazon_root):
        d.mkdir(parents=True)
    (chase_root / "Chase Document Index.csv").write_text("h\n", encoding="utf-8")
    (amazon_root / "Amazon Receipt Index.csv").write_text("h\n", encoding="utf-8")

    cfg = tmp_path / "sources.toml"
    cfg.write_text(
        f"""
[[sources]]
id = "chase-main"
type = "paperpull"
provider = "chase"
profile = "household"
index_root = {str(chase_root)!r}
document_roots = [{str(chase_docs)!r}]

[[sources.path_maps]]
from = "C:\\\\Users\\\\old\\\\Chase"
to = {str(chase_docs)!r}

[[sources]]
id = "amazon-archive"
type = "paperpull"
provider = "amazon"
index = {str(amazon_root / "Amazon Receipt Index.csv")!r}
""",
        encoding="utf-8",
    )

    sources = load_sources(cfg)
    assert [s.id for s in sources] == ["amazon-archive", "chase-main"]

    chase = sources[1]
    assert chase.provider == "chase"
    assert chase.profile == "household"
    assert chase.index == chase_root / "Chase Document Index.csv"
    assert set(chase.roots) == {chase_root, chase_docs}
    resolved = resolve_file(chase, r"C:\Users\old\Chase\Statements\2026-01.pdf")
    assert resolved == chase_docs / "Statements" / "2026-01.pdf"


def test_load_sources_rejects_shells_duplicates_overlaps_and_unapproved_targets(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    unapproved = tmp_path / "unapproved"
    for d in (d1, d2, unapproved):
        d.mkdir()

    def _run_toml(text: str) -> pytest.ExceptionInfo[DiscoveryError]:
        cfg = tmp_path / "bad.toml"
        cfg.write_text(text, encoding="utf-8")
        with pytest.raises(DiscoveryError) as exc_info:
            load_sources(cfg)
        return exc_info

    # Shell provider rejected.
    exc = _run_toml(f"""
[[sources]]
id = "cibc-1"
type = "paperpull"
provider = "cibc"
index_root = {str(d1)!r}
""")
    _assert_private_error(exc, "shell_provider_unsupported", str(d1))

    # Non-exact slug rejected.
    exc = _run_toml(f"""
[[sources]]
id = "chase-1"
type = "paperpull"
provider = "Chase"
index_root = {str(d1)!r}
""")
    _assert_private_error(exc, "unknown_provider", str(d1))

    # Duplicate ID rejected.
    exc = _run_toml(f"""
[[sources]]
id = "dup-id"
type = "paperpull"
provider = "chase"
index_root = {str(d1)!r}

[[sources]]
id = "dup-id"
type = "paperpull"
provider = "ally"
index_root = {str(d2)!r}
""")
    _assert_private_error(exc, "duplicate_source_id", "dup-id", str(d1))

    # Shared index rejected.
    exc = _run_toml(f"""
[[sources]]
id = "chase-a"
type = "paperpull"
provider = "chase"
profile = "a"
index_root = {str(d1)!r}

[[sources]]
id = "chase-b"
type = "paperpull"
provider = "chase"
profile = "b"
index = {str(d1 / "Chase Document Index.csv")!r}
""")
    _assert_private_error(exc, "shared_index", str(d1))

    # Duplicate (provider, profile) selector rejected.
    exc = _run_toml(f"""
[[sources]]
id = "chase-a"
type = "paperpull"
provider = "chase"
profile = "same"
index_root = {str(d1)!r}

[[sources]]
id = "chase-b"
type = "paperpull"
provider = "chase"
profile = "same"
index_root = {str(d2)!r}
""")
    _assert_private_error(exc, "duplicate_selector", str(d1))

    # Unapproved path_map target rejected.
    exc = _run_toml(f"""
[[sources]]
id = "chase-map"
type = "paperpull"
provider = "chase"
index_root = {str(d1)!r}

[[sources.path_maps]]
from = "/old/chase"
to = {str(unapproved)!r}
""")
    _assert_private_error(exc, "unapproved_path_map_target", str(unapproved))

    # Overlapping path_map prefixes rejected.
    exc = _run_toml(f"""
[[sources]]
id = "chase-overlap"
type = "paperpull"
provider = "chase"
index_root = {str(d1)!r}

[[sources.path_maps]]
from = "/old/chase"
to = {str(d1)!r}

[[sources.path_maps]]
from = "/old/chase/2026"
to = {str(d1)!r}
""")
    _assert_private_error(exc, "overlapping_path_map", "/old/chase")

    # Provider/index filename mismatch rejected.
    exc = _run_toml(f"""
[[sources]]
id = "chase-wrong-csv"
type = "paperpull"
provider = "chase"
index = {str(d1 / "Ally Document Index.csv")!r}
""")
    _assert_private_error(exc, "provider_index_mismatch", str(d1))

    # Invalid TOML never leaks raw secrets/owner text.
    exc = _run_toml('owner = "Pat Secret-Owner"\ntoken = "tok-999"\n[broken')
    _assert_private_error(exc, "invalid_toml", "Pat Secret-Owner", "tok-999", str(tmp_path))
