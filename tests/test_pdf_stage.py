"""Publication and retry against actual local files and the directory sink."""
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfWriter

from statement_fetch import api, demo
from statement_fetch.sinks.directory import DirectorySink


def _document(*, locked: bool = False) -> bytes:
    writer = PdfWriter()
    if locked:
        writer.add_blank_page(width=200, height=300)
        writer.encrypt("synthetic")
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.mark.parametrize("bad", [b"not a document", _document()])
def test_invalid_pdf_does_not_block_delivery_or_retry(tmp_path: Path, bad: bytes) -> None:
    stage = api.Stage("example-bank", stage_dir=tmp_path / "out", skip_existing=True)
    options = dict(artifact_id="pdf", kind="statement", validator=api.validate_pdf)
    first = stage.add_bytes(bad, filename="oct.pdf", period="2026-10", **options)
    stage.add_bytes(demo.DEMO_PDF, filename="nov.pdf", period="2026-11", **options)
    assert not first.valid
    assert not (stage.root / "oct.pdf").exists()
    assert not list(stage.root.glob(".part-*"))
    assert [item.name for item in stage.artifacts] == ["nov.pdf"]
    assert stage.finalize(("pdf",), date(2026, 10, 1), date(2026, 11, 30)) == "partial"
    manifest = stage.write_manifest()
    dest = tmp_path / "delivered"
    result = DirectorySink(dest).deliver(manifest)
    assert result.ok
    assert (dest / "nov.pdf").read_bytes() == demo.DEMO_PDF
    assert not (dest / "oct.pdf").exists()

    retry = api.Stage("example-bank", stage_dir=stage.root, skip_existing=True)
    for name, period in [("oct", "2026-10"), ("nov", "2026-11")]:
        retry.add_bytes(demo.DEMO_PDF, filename=name + ".pdf", period=period, **options)
    assert retry.finalize(("pdf",), date(2026, 10, 1), date(2026, 11, 30)) == "ok"
    assert len(retry.artifacts) == 2


def test_restricted_pdf_preserved_and_reported_on_both_paths(tmp_path: Path) -> None:
    data = _document(locked=True)
    for _ in range(2):
        stage = api.Stage("example-bank", stage_dir=tmp_path, skip_existing=True)
        item = stage.add_bytes(
            data, artifact_id="pdf", kind="statement", period="2026-10", filename="locked.pdf",
            validator=api.validate_pdf,
        )
        assert item.valid and item.path.read_bytes() == data
        payload = stage.to_manifest_payload()
        assert "pdf_restricted:pdf" in payload["diagnostics"]["warnings"]


def test_existing_invalid_file_remains_unmodified(tmp_path: Path) -> None:
    stage = api.Stage("example-bank", stage_dir=tmp_path, skip_existing=True)
    dest = stage.root / "statement.pdf"
    dest.write_bytes(b"user original")
    assert stage.reuse_existing(
        dest.name, artifact_id="pdf", kind="statement", period="2026-10", validator=api.validate_pdf,
    ) is None
    assert dest.read_bytes() == b"user original"


def test_inspect_distinguishes_restricted_pdf_from_a_readable_document(tmp_path: Path, capsys) -> None:
    import json

    from statement_fetch import cli

    path = tmp_path / "locked.pdf"
    path.write_bytes(_document(locked=True))
    assert cli.main(["inspect", str(path), "--json"]) == api.EXIT_OK
    entry = json.loads(capsys.readouterr().out)["files"][0]
    assert entry["valid"] and entry["restricted"]


def test_ibkr_zero_page_month_delivers_sibling_and_repairs_in_place(tmp_path: Path) -> None:
    import asyncio

    from statement_fetch.providers.ibkr import IbkrProvider
    from test_ibkr_provider import _ConfigurableIbkrPage, _FakeHost

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    request = api.FetchRequest(
        date(2026, 10, 1), date(2026, 11, 30), True, ("activity-statement-pdf",), skip_existing=True,
    )

    def fetch(october: bytes):
        page = _ConfigurableIbkrPage(downloads, account_id="DU0000001")
        page.pdf_downloads["string:202610"] = ("october.pdf", october)
        page.pdf_downloads["string:202611"] = ("november.pdf", demo.DEMO_PDF)
        return asyncio.run(api.run_async_fetch(
            IbkrProvider(), _FakeHost(page), request, stage_dir=tmp_path / "stage",
        ))

    first = fetch(_document())
    assert first.status == "partial"
    assert [a.period for a in first.artifacts] == ["2026-11"]
    assert first.manifest_path and DirectorySink(tmp_path / "sent").deliver(first.manifest_path).ok
    assert len(list((tmp_path / "sent").glob("*.pdf"))) == 1
    assert len(list((tmp_path / "stage").glob("*.pdf"))) == 1
    repaired = fetch(demo.DEMO_PDF)
    assert repaired.status == "ok"
    assert sorted(a.period for a in repaired.artifacts) == ["2026-10", "2026-11"]


def test_rename_cannot_publish_an_unchecked_pdf(tmp_path: Path) -> None:
    stage = api.Stage("example-bank", stage_dir=tmp_path)
    original = stage.add_bytes(b"not a PDF", filename="original.bin", artifact_id="file", kind="other", period="")
    with pytest.raises(ValueError):
        stage.rename_artifact(original.name, "statement.PDF")
    assert original.path.read_bytes() == b"not a PDF"
    assert not (tmp_path / "statement.PDF").exists()


def test_rejection_does_not_export_the_destination(tmp_path: Path) -> None:
    stage = api.Stage("example-bank", stage_dir=tmp_path)
    stage.add_bytes(_document(), filename="account-canary.pdf", artifact_id="pdf", kind="statement", period="")
    assert stage.errors and "account-canary" not in str(stage.to_manifest_payload())
