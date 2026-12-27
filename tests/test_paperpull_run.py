"""Exercise the CLI, independent process, real archive reader and private journal."""

import csv
import json
import os
import sqlite3
import venv

import pytest

from statement_fetch.cli import main
from statement_fetch.demo import DEMO_PDF
from statement_fetch.paperpull import CATALOG
from statement_fetch.paperpull.indexes import (
    DOCUMENT_REQUIRED_COLUMNS,
    RECEIPT_REQUIRED_COLUMNS,
)


# The external runtime doubles as a deterministic, offline CSV writer.
APP = r"""
import json, os, sys, time
from pathlib import Path
assert "STATEMENT_FETCH_AL_TOKEN" not in os.environ
assert sys.flags.utf8_mode == 1 and sys.stdout.encoding == "utf-8"
print("Synthetic statement \u5e33\u55ae \u20ac")
assert sys.argv[-2] == "--config"
config = Path(sys.argv[-1])
assert config.parent != Path.cwd()
Path("limits").write_text(json.dumps(sys.argv[2:-2]))
data = json.loads(config.read_bytes())
root = Path(data["output_dir"])
assert root.is_absolute() and Path(data["profile_dir"]).is_absolute()
if sys.argv[1]=="--pilot":
    Path("pilot").write_text(str(data.get("pilot_count",data.get("pilot_online"))))
Path("invocation").write_text(json.dumps([sys.argv[1],config.name]))
(root / data["index"]).write_bytes(Path("fixture").read_bytes())
(root / "file.pdf").write_bytes(Path("blank.pdf").read_bytes())
print("private-sentinel" * 10000)
print("private-sentinel",file=sys.stderr)
print("PAPERPULL_RUN_RESULT " + "0"*32 + ' {"failed":100}')
action = data["action"]
if action == "timeout":
    Path("ready").touch()
    time.sleep(90)
if action == "interrupt":
    sys.exit(130)
if action == "signin":
    sys.exit(7)
result = dict(manual_review=0, failed=int(action=="partial"), validation_failures=0, new_files=1, stopped=0)
if action != "unmarked":
    print("PAPERPULL_RUN_RESULT", os.environ["PAPERPULL_RUN_MARK"], json.dumps(result))
"""


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    home = tmp_path / "private-sentinel execution & root"
    home.mkdir()
    (home / "VERSION").write_text("0.82.0\n")
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(
        home / "gui" / ".venv"
    )
    monkeypatch.setenv("STATEMENT_FETCH_PAPERPULL_HOME", str(home))
    monkeypatch.setenv("STATEMENT_FETCH_PAPERPULL_EXECUTE", "1")
    monkeypatch.setenv("STATEMENT_FETCH_AL_TOKEN", "private-sentinel")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    from statement_fetch.paperpull import qualification

    core = home / "core" / "paperpull_core"
    core.mkdir(parents=True)
    (core / "storage.py").write_text("# synthetic core")
    register_path = tmp_path / "fixture-register.json"
    monkeypatch.setattr(qualification, "REGISTER", register_path)
    return home


def prepare(home, slug="chase", action="ok", profile="primary"):
    provider = CATALOG[slug]
    receipt = provider.schema == "receipt"
    app = home / "apps" / slug
    app.mkdir(parents=True, exist_ok=True)
    script = slug + ("_receipts.py" if receipt else "_docs.py")
    (app / script).write_text(APP)
    from statement_fetch.paperpull.qualification import REGISTER, implementation

    data = (
        json.loads(REGISTER.read_bytes())
        if REGISTER.exists()
        else {
            "version": "0.82.0",
            "shared": implementation(home / "core" / "paperpull_core"),
            "providers": {},
        }
    )
    data["providers"][slug] = {
        "schema": provider.schema,
        "implementation": implementation(app),
        "archive": "passed",
        "execution": "passed",
    }
    REGISTER.write_text(json.dumps(data))
    root = home.parent / f"output-{slug}-{profile}"
    root.mkdir(exist_ok=True)
    config = "config.json" if profile == "primary" else "config." + profile + ".json"
    (app / config).write_text(
        json.dumps(dict(output_dir=str(root), action=action, index=provider.filename))
    )
    (app / "blank.pdf").write_bytes(DEMO_PDF)
    headers = set(RECEIPT_REQUIRED_COLUMNS if receipt else DOCUMENT_REQUIRED_COLUMNS)
    if provider.schema == "account":
        headers.add("Account")
    with (app / "fixture").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=sorted(headers), extrasaction="ignore")
        w.writeheader()
        w.writerow(
            {
                "Document Date": "2025-01-01",
                "Purchase Date": "2025-01-01",
                "Account": "synthetic",
                "Order or Receipt Number": "demo-1",
                "Receipt Status": "Downloaded",
                "Receipt Count": "1",
                "Purchase Type": "Online",
                "Document Type": "Invoice",
                "Category": "Statement",
                "Processing Status": "Completed",
                "PDF Filename": "file.pdf",
                "PDF Full Path": "file.pdf",
            }
        )
    path = home.parent / "sources.toml"
    with path.open("a") as f:
        f.write(
            f'[[sources]]\nid="{slug}-{profile}"\ntype="paperpull"\nprovider="{slug}"\nprofile="{profile}"\nindex_root={json.dumps(str(root))}\n'
        )
    return app


def run(home, capsys, *options, slug="chase", rc=0):
    args = [
        "paperpull",
        "run",
        slug,
        "--config",
        str(home.parent / "sources.toml"),
        "--archive",
        str(home.parent / "archive"),
        "--json",
        *options,
    ]
    status = main(args)
    out, err = capsys.readouterr()
    assert "private-sentinel" not in out + err
    assert status == rc, out
    result = json.loads(out)
    assert result["exit_code"] == rc and result["portal_sync"] is False
    return result


@pytest.mark.parametrize("slug", ["chase", "schwab", "amazon"])
def test_run_qualified_families_and_resume(checkout, capsys, slug):
    app = prepare(checkout, slug, profile="second")
    preview = run(checkout, capsys, "--dry-run", slug=slug)
    assert preview["execution"]["status"] == "planned"
    assert (
        not (app / "invocation").exists() and not (checkout.parent / "archive").exists()
    )
    result = run(checkout, capsys, "--profile", "second", "--pilot", slug=slug)
    assert result["execution"]["status"] == "batch_completed"
    assert result["counts"]["new"] == 1
    assert json.loads((app / "invocation").read_text()) == [
        "--pilot",
        "config.second.json",
    ]
    replay = run(checkout, capsys, "--resume", slug=slug)
    assert replay["counts"]["reused"] == 1
    assert json.loads((app / "invocation").read_text()) == [
        "--resume",
        "config.second.json",
    ]
    assert len(list((checkout.parent / "archive").glob("*/*.pdf"))) == 1


@pytest.mark.parametrize(
    "action,reason,code",
    [
        ("timeout", "provider_timeout", 4),
        ("interrupt", "cancelled", 130),
        ("partial", "provider_partial", 4),
        ("unmarked", "provider_result_missing", 4),
        ("signin", "provider_sign_in_required", 4),
    ],
)
def test_incomplete_run_keeps_good_output_without_claiming_completion(
    checkout, capsys, action, reason, code
):
    prepare(checkout, action=action)
    result = run(checkout, capsys, "--timeout", "2", rc=code)
    assert result["counts"]["new"] == 1 and result["reasons"][reason] == 1
    with sqlite3.connect(checkout.parent / "archive" / "archive.sqlite3") as db:
        assert db.execute("SELECT complete FROM scans").fetchone() == (0,)


def test_disabled_unqualified_ambiguous_and_invalid_requests_never_launch(
    checkout, capsys, monkeypatch
):
    app = prepare(checkout)
    monkeypatch.delenv("STATEMENT_FETCH_PAPERPULL_EXECUTE")
    assert "execution_disabled" in run(checkout, capsys, rc=2)["reasons"]
    monkeypatch.setenv("STATEMENT_FETCH_PAPERPULL_EXECUTE", "1")
    for slug in ("cha", "Chase", "ibkr", "cibc"):
        run(checkout, capsys, slug=slug, rc=2)
    for opts in [("--timeout", "0"), ("--timeout", "3601"), ("--profile", "bad")]:
        run(checkout, capsys, *opts, rc=2)
    prepare(checkout, profile="other")
    run(checkout, capsys, rc=2)
    for flags in [
        ("--pil",),
        ("--pilot", "--resume"),
        ("--setup",),
        ("--", "--open-browser"),
    ]:
        with pytest.raises(SystemExit) as raised:
            main(["paperpull", "run", "chase", *flags])
        assert raised.value.code == 2
    assert (
        not (app / "invocation").exists() and not (checkout.parent / "archive").exists()
    )


def test_primary_aliases_cannot_route_a_single_profile_twice(checkout, capsys):
    app = prepare(checkout)
    source = checkout.parent / "sources.toml"
    with source.open("a") as stream:
        stream.write(
            '[[sources]]\nid="alternate"\ntype="paperpull"\nprovider="chase"\nprofile="default"\n'
            f"index_root={json.dumps(str(checkout.parent / 'synthetic-unused'))}\n"
        )
    result = run(checkout, capsys, "--profile", "primary", rc=2)
    assert "conflicting_profile_alias" in result["reasons"]
    assert not (app / "invocation").exists()


def test_cancel_recovers_published_files_and_excludes_another_journal(checkout, capsys):
    import subprocess
    import sys
    import time

    if os.name == "nt":
        # Windows TerminateProcess cannot deliver a catchable POSIX SIGTERM.
        return
    app = prepare(checkout, action="timeout")
    storage = checkout.parent / "standalone"
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from statement_fetch.paperpull import qualification; "
            f"qualification.REGISTER=Path({str(checkout.parent / 'fixture-register.json')!r}); "
            "from statement_fetch.cli import main; raise SystemExit(main())",
            "paperpull",
            "run",
            "chase",
            "--config",
            str(checkout.parent / "sources.toml"),
            "--archive",
            str(storage),
            "--json",
            "--timeout",
            "15",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        deadline = time.monotonic() + 8
        while (
            not (app / "ready").exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.025)
        try:
            assert (app / "ready").exists()
            busy = run(checkout, capsys, rc=2)
            assert "source_busy" in busy["reasons"]
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=12)
    assert process.returncode == 130
    assert "private-sentinel" not in stdout + stderr
    result = json.loads(stdout)
    assert result["counts"]["new"] == 1
    assert result["execution"]["status"] == "cancelled"
    assert len(list(storage.glob("*/*.pdf"))) == 1


@pytest.mark.parametrize(
    "slug,flag",
    [("chase", "--max-docs"), ("schwab", "--max-docs"), ("amazon", "--max-purchases")],
)
def test_bounded_resume_does_not_claim_listing_exhaustion(checkout, capsys, slug, flag):
    app = prepare(checkout, slug)
    before = (app / "config.json").read_bytes()
    result = run(checkout, capsys, "--resume", slug=slug)
    info = result["execution"]
    assert info["budget"] == 5
    assert info["listing"] == "unknown" and info["remaining"] is None
    assert info["process"] == "succeeded" and info["reconciliation"] == "complete"
    assert info["delivery"] == "local_only"
    assert (app / "config.json").read_bytes() == before
    assert not list((checkout.parent / ".local").rglob("config.json"))
    assert json.loads((app / "limits").read_text()) == [flag, "5"]


def test_invalid_budget_never_runs(checkout, capsys):
    app = prepare(checkout)
    config = app / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "pilot_count": 0}))
    run(checkout, capsys, rc=2)
    assert not (app / "invocation").exists()


@pytest.mark.parametrize("bad", [True, False, 0, -1, 6, "5", None, 1.5])
def test_bad_pilot_settings_fail_before_writes(checkout, capsys, bad):
    app = prepare(checkout, "amazon")
    path = app / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), "pilot_online": bad}))
    assert (
        "invalid_pilot_budget" in run(checkout, capsys, slug="amazon", rc=2)["reasons"]
    )
    assert not (checkout.parent / "archive").exists()
    assert not (app / "invocation").exists()


def test_pilot_snapshot_and_preview_are_scoped_and_private(checkout, capsys):
    app = prepare(checkout)
    path = app / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), "pilot_count": 3}))
    before = path.read_bytes()
    plan = run(checkout, capsys, "--dry-run", "--upload", "--limit", "12")["execution"]
    assert (
        plan["budget"] == 3
        and plan["archive_limit"] == 12
        and plan["includes_existing"]
    )
    assert plan["destinations"] == dict(local=True, upload=True, pending=0)
    assert not (checkout.parent / ".local").exists()
    result = run(checkout, capsys, "--budget", "2")
    assert result["execution"]["budget"] == 2 and (app / "pilot").read_text() == "2"
    assert path.read_bytes() == before
    assert (
        "invalid_budget"
        in run(checkout, capsys, "--budget", "2", "--all", rc=2)["reasons"]
    )
    db = checkout.parent / "archive" / "archive.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE archive_sources SET destination='opaque'")
        conn.execute(
            "INSERT INTO deliveries SELECT version,'opaque','pending',1 FROM versions"
        )
    before = db.read_bytes()
    assert run(checkout, capsys, "--dry-run")["execution"]["destinations"] == dict(
        local=True, upload=True, pending=1
    )
    assert db.read_bytes() == before


def test_shared_resource_locks_and_interrupted_snapshot_cleanup(checkout):
    from dataclasses import replace
    from statement_fetch.paperpull.discovery import load_sources
    from statement_fetch.paperpull.launch import prepare_launch
    from statement_fetch.paperpull.runner import _snapshot

    app = prepare(checkout)
    (src,) = load_sources(checkout.parent / "sources.toml")
    cfg = app / "config.json"
    cfg.write_text(
        json.dumps(
            {
                **json.loads(cfg.read_bytes()),
                "cdp_url": "http://localhost:9987",
                "account_documents_dirs": {"demo": str(src.roots[0] / "sub")},
            }
        )
    )
    launch = prepare_launch(src, checkout, "pilot")
    assert src.roots[0] / "sub" in launch.paths and launch.port == 9987
    locks = checkout.parent / "locks"
    with _snapshot(locks, launch):
        for paths, port in [
            ((app / "other",), 9987),
            ((src.roots[0] / "nested",), 0),
            ((src.roots[0].parent,), 0),
            ((app / "chase-browser-profile",), 0),
        ]:
            with (
                pytest.raises(ValueError, match="source_busy"),
                _snapshot(locks, replace(launch, paths=paths, port=port)),
            ):
                pytest.fail("overlapping resource")
        with _snapshot(locks, replace(launch, paths=(app / "other",), port=9986)):
            pass
    stale = locks / ("run-" + "a" * 32)
    stale.mkdir(mode=0o700)
    (stale / "config.json").write_text("synthetic")
    with _snapshot(locks, launch):
        assert not stale.exists()


def test_change_under_same_version_invalidates_execution(checkout, capsys):
    app = prepare(checkout)
    run(checkout, capsys, "--dry-run")
    (app / "storage.py").write_text("# changed provider logic")
    result = run(checkout, capsys, rc=2)
    assert result["reasons"] == {"qualification_stale": 1}
    assert not (app / "invocation").exists()


def test_shared_core_drift_invalidates_execution(checkout, capsys):
    app = prepare(checkout)
    (checkout / "core" / "paperpull_core" / "storage.py").write_text(
        "# same version, new core"
    )
    assert run(checkout, capsys, "--dry-run", rc=2)["reasons"] == {
        "qualification_stale": 1
    }
    assert not (app / "invocation").exists()
