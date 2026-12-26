"""Operator-facing acquisition checks with local synthetic records."""
from __future__ import annotations

import json
from pathlib import Path

from statement_fetch import api, cli, demo
from statement_fetch.providers.example_bank import ExampleBankProvider
from test_async_core_and_example import _FakeHost, _FakePage


def test_offline_archive_is_read_only_and_support_output_is_separate(tmp_path: Path, capsys):
    stage = api.Stage("example-bank", stage_dir=tmp_path)
    for name in ("missing", "changed", "ok", "link"):
        stage.add_bytes(demo.DEMO_PDF, filename=name + ".pdf", period="2026-11", artifact_id="pdf", kind="statement")
    stage.error("sensitive-canary account=abcdef")
    manifest = stage.write_manifest()
    (tmp_path / "missing.pdf").unlink()
    (tmp_path / "changed.pdf").write_bytes(b"changed")
    (tmp_path / "link.pdf").unlink()
    (tmp_path / "link.pdf").symlink_to(tmp_path / "ok.pdf")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert cli.main(["verify", str(tmp_path), "--json"]) == api.EXIT_PARTIAL
    report = json.loads(capsys.readouterr().out)
    assert {row["name"]: row["status"] for row in report["files"]} == {
        "missing.pdf": "missing", "changed.pdf": "modified", "link.pdf": "unsafe", "ok.pdf": "verified",
    }
    assert cli.main(["support", str(manifest), "--json"]) == api.EXIT_OK
    output = capsys.readouterr()
    assert json.loads(output.out)["counts"]["errors"] == 1
    assert all(s not in output.out + output.err for s in ("sensitive-canary", "ok.pdf", str(tmp_path), "abcdef"))
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_pilot_and_rotating_fetch_reach_provider(tmp_path: Path, capsys):
    class Browser:
        id = "test-host"
        target_kind = "web"

        def validate_config(self, config=None):
            pass

        def create(self, config=None):
            return _FakeHost(_FakePage(tmp_path))

        def check_health(self, config=None):
            return {"ok": True}

    registry = api.PluginRegistry()
    registry.register_provider(ExampleBankProvider())
    registry.register_host(Browser())

    def run(*flags):
        args = cli.build_subcommand_parser().parse_args([
            "fetch", "example-bank", "--host", "test-host", "--from", "2026-01-01", "--to", "2026-03-31",
            "--output-dir", str(tmp_path / "out"), "--json", *flags,
        ])
        assert cli._run_fetch(args, registry=registry) == api.EXIT_OK
        return json.loads(capsys.readouterr().out)

    pilot = run("--pilot")
    assert pilot["period_start"] == "2026-03-01" and pilot["summary"]["staged"] == 1
    assert pilot["selection"]["mode"] == "pilot"
    assert len(json.loads(Path(pilot["manifest"]).read_text())["artifacts"]) == 1
    replay = run("--pilot", "--skip-existing")
    assert replay["summary"]["already_held"] == 1
    assert replay["files"][0]["reused"] is True
    flags = ("--batch-months", "1", "--artifacts", "pdf")
    assert run(*flags, "--dry-run")["period_start"] == "2026-03-01"
    assert run(*flags)["period_start"] == "2026-03-01"
    older = run(*flags)
    assert older["period_end"] == "2026-02-28"
    assert older["coverage"]["pdf"]["covered_from"] == "2026-02-01"


def test_capabilities_describe_limits_before_login(capsys):
    assert cli.main(["providers", "--json"]) == api.EXIT_OK
    caps = json.loads(capsys.readouterr().out)["capabilities"]["example-bank"]
    assert caps["verification"] == "synthetic"
    assert caps["formats"] == ["csv", "pdf"]
    assert caps["limitations"]


def test_support_rejects_linked_root_and_handles_fetch_error(tmp_path: Path, capsys):
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "manifest.json").write_text('{"artifacts":[]}')
    link = tmp_path / "link"
    link.symlink_to(folder, target_is_directory=True)
    assert cli.main(["support", str(link), "--json"]) == api.EXIT_ERROR
    capsys.readouterr()
    assert cli.main(["fetch", "example-bank", "--month", "canary-invalid", "--json"]) == api.EXIT_USAGE
    saved = tmp_path / "failure.json"
    saved.write_text(capsys.readouterr().out)
    assert cli.main(["support", str(saved), "--json"]) == api.EXIT_OK
    output = capsys.readouterr().out
    assert "canary-invalid" not in output
    assert json.loads(output)["counts"]["errors"] == 1


def test_expanded_pilot_selection_and_limited_flag(tmp_path: Path, capsys):
    base = ["fetch", "example-bank", "--month", "2026-03", "--dry-run", "--json"]
    assert cli.main([*base, "--pilot", "--artifacts", "all"]) == api.EXIT_USAGE
    capsys.readouterr()
    assert cli.main([*base, "--pilot"]) == api.EXIT_OK
    assert json.loads(capsys.readouterr().out)["selection"]["limited"]
    assert cli.main([*base, "--artifacts", "pdf,pdf", "--batch-months", "1", "--output-dir", str(tmp_path)]) == api.EXIT_OK
    assert not json.loads(capsys.readouterr().out)["selection"]["limited"]
    assert not list(tmp_path.iterdir())
