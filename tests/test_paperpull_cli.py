import csv
import json

from statement_fetch.cli import main
from statement_fetch.demo import DEMO_PDF


def test_paperpull_commands(tmp_path, capsys):
    source = tmp_path / "private-profile"
    source.mkdir()
    index = source / "Chase Document Index.csv"
    (source / "private-name.pdf").write_bytes(DEMO_PDF)
    with index.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "Account Holder",
                "Document Date",
                "Category",
                "Document Summary",
                "Document Title",
                "Period",
                "PDF Filename",
                "PDF Full Path",
                "PDF File Size",
                "PDF Page Count",
                "Source URL",
                "Classification Confidence",
                "Downloaded At",
                "Verified At",
                "Processing Status",
                "Notes",
                "Document Key",
            ]
        )
        writer.writerow(
            [
                "private-person",
                "2025-01-01",
                "Statement",
                "",
                "history",
                "",
                "private-name.pdf",
                "private-name.pdf",
                str(len(DEMO_PDF)),
                "1",
                "",
                "",
                "",
                "",
                "Completed",
                "",
                "key",
            ]
        )
    out = tmp_path / "out"

    def call(*args, expected=0):
        result = main(["paperpull", *map(str, args), "--json"])
        raw = capsys.readouterr().out
        assert "private-" not in raw
        assert result == expected, raw
        return json.loads(raw)

    assert len(call("list")["providers"]) == 125
    opts = ["--root", source, "--all"]
    doctor = call("doctor", *opts)["sources"][0]
    assert doctor["selectors"] == []
    assert doctor["counts"]["no_account_proof"] == 1
    assert (
        call("import", *opts, "--archive", out, "--dry-run")["counts"]["eligible"] == 1
    )
    assert not out.exists()
    assert call("import", *opts, "--archive", out)["counts"]["new"] == 1
    assert call("reconcile", *opts, "--state-dir", out)["counts"]["reused"] == 1
    index.unlink()
    assert call("status", "--archive", out)["counts"]["versions"] == 1
    assert call("verify", "--archive", out, "--all")["counts"]["verified"] == 1
    assert call("import", "--root", source, "--dry-run", expected=2)["reasons"]
