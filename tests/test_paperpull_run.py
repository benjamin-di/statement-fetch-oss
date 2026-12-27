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
assert sys.argv[2] == "--config"
config = Path(sys.argv[3])
data = json.loads(config.read_bytes())
root = Path(data["output_dir"])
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
    return home


def prepare(home, slug="chase", action="ok", profile="primary"):
    provider = CATALOG[slug]
    receipt = provider.schema == "receipt"
    app = home / "apps" / slug
    app.mkdir(parents=True, exist_ok=True)
    script = slug + ("_receipts.py" if receipt else "_docs.py")
    (app / script).write_text(APP)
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
    assert result["execution"]["status"] == "completed"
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
            f'index_root={json.dumps(str(checkout.parent / "synthetic-unused"))}\n'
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
