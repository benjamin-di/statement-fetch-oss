"""Behavioral tests for bounded structural PDF validation and bounded text extraction."""
from __future__ import annotations

import io
import secrets
import logging
import struct
import sys
import zlib
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from statement_fetch import _pdf
from statement_fetch._validators import inspect_generic_file, validate_pdf


def _make_text_pdf(pages: list[str]) -> bytes:
    """Build a synthetic valid PDF with real pypdf-extractable text on each page."""
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_scan_pdf() -> bytes:
    """Build a synthetic 1-page image-only PDF (1x1 grayscale pixel, zero text)."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    image = DecodedStreamObject()
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    image.set_data(b"\x80")
    img_ref = writer._add_object(image)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): img_ref})}
    )
    contents = DecodedStreamObject()
    contents.set_data(b"q 100 0 0 100 0 0 cm /Im0 Do Q")
    page[NameObject("/Contents")] = writer._add_object(contents)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_blank_pdf(page_count: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_encrypted_pdf(*, user_password: str, owner_password: str = "owner-pass", text: str = "Synthetic Statement") -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.encrypt(user_password=user_password, owner_password=owner_password, algorithm="RC4-128")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_synthetic_aes256_pdf() -> bytes:
    """Build a structurally valid PDF carrying an AES-256 /Encrypt dictionary (V=5, R=6)."""
    # Objects: 1=Catalog, 2=Pages, 3=Page, 4=Encrypt dict.
    parts: list[bytes] = [b"%PDF-1.7\n"]
    offsets: list[int] = [0]

    def add_obj(body: bytes) -> None:
        offsets.append(sum(len(p) for p in parts))
        parts.append(body)

    add_obj(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    add_obj(b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n")
    add_obj(b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>\nendobj\n")
    o_val = b"<" + (b"aa" * 48) + b">"
    u_val = b"<" + (b"bb" * 48) + b">"
    oe_val = b"<" + (b"cc" * 32) + b">"
    ue_val = b"<" + (b"dd" * 32) + b">"
    add_obj(
        b"4 0 obj\n<< /Filter /Standard /V 5 /R 6 /Length 256 /P -4 "
        b"/O " + o_val + b" /U " + u_val + b" /OE " + oe_val + b" /UE " + ue_val + b" "
        b"/StmF /StdCF /StrF /StdCF "
        b"/CF << /StdCF << /AuthEvent /DocOpen /CFM /AESV3 /Length 32 >> >> >>\nendobj\n"
    )
    xref_pos = sum(len(p) for p in parts)
    xref = [f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii")]
    for off in offsets[1:]:
        xref.append(f"{off:010d} 00000 n \n".encode("ascii"))
    parts.extend(xref)
    parts.append(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R /Encrypt 4 0 R /ID [<01> <02>] >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return b"".join(parts)


def _build_raw_pdf(objects: list[bytes], trailer_extra: bytes = b"") -> bytes:
    """Assemble a raw synthetic PDF with accurate xref offsets."""
    parts: list[bytes] = [b"%PDF-1.4\n"]
    offsets: list[int] = [0]
    for idx, obj_body in enumerate(objects, start=1):
        offsets.append(sum(len(p) for p in parts))
        parts.append(f"{idx} 0 obj\n".encode("ascii") + obj_body + b"\nendobj\n")
    xref_pos = sum(len(p) for p in parts)
    parts.append(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        parts.append(f"{off:010d} 00000 n \n".encode("ascii"))
    parts.append(
        b"trailer\n<< /Size "
        + str(len(offsets)).encode("ascii")
        + b" /Root 1 0 R "
        + trailer_extra
        + b">>\nstartxref\n"
        + str(xref_pos).encode("ascii")
        + b"\n%%EOF\n"
    )
    return b"".join(parts)


# ---------------------------------------------------------------------------
# Valid PDF acceptance (text, tiny/blank, scan/image-only, multi-page)
# ---------------------------------------------------------------------------


def test_pdf_stream_limits_cap_decoding_without_relaxing_stricter_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    from pypdf import apply_configuration
    from pypdf.errors import LimitReachedError
    from pypdf.filters import FlateDecode

    monkeypatch.setattr(_pdf, "DEFAULT_MAX_STREAM_BYTES", 128)
    for configured, expected in [(512, 128), (64, 64)]:
        with apply_configuration(zlib_maximum_output_length=configured):
            _pdf._apply_pypdf_stream_limits()
            data = b"x" * (expected - 1)
            assert FlateDecode.decode(zlib.compress(data)) == data
            with pytest.raises(LimitReachedError):
                FlateDecode.decode(zlib.compress(b"x" * (expected + 1)))


def test_validate_pdf_accepts_valid_text_pdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "statement.pdf"
    pdf_path.write_bytes(_make_text_pdf(["Acme Bank Monthly Statement 2026-01"]))

    res = validate_pdf(pdf_path)

    assert res.valid is True
    assert res.kind == "pdf"
    assert res.restricted is False
    assert res.error == ""


def test_validate_pdf_accepts_tiny_blank_and_scan_pdfs(tmp_path: Path) -> None:
    tiny = tmp_path / "tiny.pdf"
    tiny.write_bytes(_make_blank_pdf(1))
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(_make_scan_pdf())

    res_tiny = validate_pdf(tiny)
    res_scan = validate_pdf(scan)

    assert res_tiny.valid is True and res_tiny.kind == "pdf" and res_tiny.restricted is False
    assert res_scan.valid is True and res_scan.kind == "pdf" and res_scan.restricted is False


def test_validate_pdf_accepts_multipage_pdf_and_inspect_generic_file(tmp_path: Path) -> None:
    pdf_path = tmp_path / "multi.pdf"
    pdf_path.write_bytes(_make_text_pdf(["Page One", "Page Two", "Page Three"]))

    res = validate_pdf(pdf_path)
    insp = inspect_generic_file(pdf_path)

    assert res.valid is True and res.kind == "pdf" and res.restricted is False
    assert insp.valid is True and insp.kind == "pdf"


# ---------------------------------------------------------------------------
# Encrypted / password-locked PDF handling
# ---------------------------------------------------------------------------


def test_validate_pdf_preserves_password_locked_pdf_as_restricted(tmp_path: Path) -> None:
    pdf_path = tmp_path / "locked.pdf"
    pdf_path.write_bytes(_make_encrypted_pdf(user_password=secrets.token_hex(12)))

    res = validate_pdf(pdf_path)

    assert res.valid is True
    assert res.kind == "pdf"
    assert res.restricted is True
    assert res.error == ""


def test_validate_pdf_preserves_aes256_encrypted_pdf_as_restricted(tmp_path: Path) -> None:
    pdf_path = tmp_path / "aes256_locked.pdf"
    pdf_path.write_bytes(_make_synthetic_aes256_pdf())

    res = validate_pdf(pdf_path)

    assert res.valid is True
    assert res.kind == "pdf"
    assert res.restricted is True
    assert res.error == ""


def test_validate_pdf_decrypts_empty_user_password_pdf_as_unrestricted(tmp_path: Path) -> None:
    pdf_path = tmp_path / "owner_only.pdf"
    pdf_path.write_bytes(_make_encrypted_pdf(user_password="", text="Open Read Permissions"))

    res = validate_pdf(pdf_path)
    texts = _pdf.read_pdf_text(pdf_path, max_pages=1)

    assert res.valid is True
    assert res.kind == "pdf"
    assert res.restricted is False
    assert len(texts) == 1
    assert "Open Read Permissions" in texts[0]


# ---------------------------------------------------------------------------
# Rejections: malformed, zero-page, missing EOF, invalid page tree, fake encrypt
# ---------------------------------------------------------------------------


def test_validate_pdf_rejects_missing_header_empty_and_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.pdf"
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    html = tmp_path / "error.pdf"
    html.write_bytes(b"<html><body>403 Forbidden</body></html>")

    for p in (missing, empty, html):
        res = validate_pdf(p)
        assert res.valid is False
        assert res.kind == "pdf"
        assert res.restricted is False
        assert res.error != ""
        assert str(tmp_path) not in res.error


def test_validate_pdf_rejects_truncated_missing_eof_small_and_large(tmp_path: Path) -> None:
    valid_bytes = _make_text_pdf(["Truncated test"])
    trunc_large = tmp_path / "trunc_large.pdf"
    trunc_large.write_bytes(valid_bytes[:-25])

    trunc_small = tmp_path / "trunc_small.pdf"
    trunc_small.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n")

    for p in (trunc_large, trunc_small):
        res = validate_pdf(p)
        assert res.valid is False
        assert res.kind == "pdf"
        assert res.restricted is False
        assert "EOF" in res.error or "truncated" in res.error.lower()


def test_validate_pdf_rejects_fake_pdf_wrapper(tmp_path: Path) -> None:
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"%PDF-1.4\nnot actually a pdf body\n" + b"x" * 200 + b"\n%%EOF\n")

    res = validate_pdf(fake)

    assert res.valid is False
    assert res.kind == "pdf"
    assert res.restricted is False


def test_validate_pdf_rejects_zero_page_pdf(tmp_path: Path) -> None:
    zero = tmp_path / "zero.pdf"
    zero.write_bytes(_make_blank_pdf(0))

    res = validate_pdf(zero)

    assert res.valid is False
    assert res.kind == "pdf"
    assert res.restricted is False


def test_validate_pdf_rejects_invalid_page_trees(tmp_path: Path) -> None:
    # 1. Dangling /Kids reference (Count 1 but object 3 does not exist)
    dangling = tmp_path / "dangling.pdf"
    dangling.write_bytes(
        _build_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            ]
        )
    )

    # 2. Cyclic /Pages reference
    cyclic = tmp_path / "cyclic.pdf"
    cyclic.write_bytes(
        _build_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [2 0 R] /Count 1 >>",
            ]
        )
    )

    # 3. Non-/Page object inside /Kids
    wrong_kid = tmp_path / "wrong_kid.pdf"
    wrong_kid.write_bytes(
        _build_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            ]
        )
    )

    # 4. Missing /Pages in Catalog
    no_pages = tmp_path / "no_pages.pdf"
    no_pages.write_bytes(_build_raw_pdf([b"<< /Type /Catalog >>"]))

    for p in (dangling, cyclic, wrong_kid, no_pages):
        res = validate_pdf(p)
        assert res.valid is False, f"expected {p.name} to be rejected"
        assert res.kind == "pdf"
        assert res.restricted is False


def test_validate_pdf_rejects_malformed_encrypt_dictionary(tmp_path: Path) -> None:
    fake_enc = tmp_path / "fake_encrypt.pdf"
    fake_enc.write_bytes(
        _build_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [] /Count 0 >>",
                b"<< /Filter /Standard >>",
            ],
            trailer_extra=b"/Encrypt 3 0 R ",
        )
    )

    res = validate_pdf(fake_enc)

    assert res.valid is False
    assert res.kind == "pdf"
    assert res.restricted is False


# ---------------------------------------------------------------------------
# Strict resource bounds: byte size, page count, time, Linux memory
# ---------------------------------------------------------------------------


def test_pdf_byte_size_bound_rejects_oversized_file(tmp_path: Path) -> None:
    pdf_path = tmp_path / "small_valid.pdf"
    raw = _make_text_pdf(["Hello"])
    pdf_path.write_bytes(raw)

    outcome = _pdf.validate_pdf_file(pdf_path, max_bytes=len(raw) - 1)

    assert outcome.valid is False
    assert outcome.restricted is False
    assert "size" in outcome.error.lower()
    assert _pdf.read_pdf_text(pdf_path, max_pages=1, max_bytes=len(raw) - 1) == ()


def test_pdf_page_count_bound_rejects_excess_pages(tmp_path: Path) -> None:
    pdf_path = tmp_path / "five_pages.pdf"
    pdf_path.write_bytes(_make_blank_pdf(5))

    ok_outcome = _pdf.validate_pdf_file(pdf_path, max_pages=5)
    too_many = _pdf.validate_pdf_file(pdf_path, max_pages=4)

    assert ok_outcome.valid is True
    assert too_many.valid is False
    assert "page" in too_many.error.lower()
    assert _pdf.read_pdf_text(pdf_path, max_pages=1, max_total_pages=4) == ()


def test_pdf_declared_huge_count_rejected_before_flattening(tmp_path: Path) -> None:
    huge_count = tmp_path / "huge_count.pdf"
    huge_count.write_bytes(
        _build_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 999999 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
            ]
        )
    )

    outcome = _pdf.validate_pdf_file(huge_count, max_pages=100)

    assert outcome.valid is False
    assert "page" in outcome.error.lower()


def test_pdf_timeout_bound_kills_stalled_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_path = tmp_path / "valid.pdf"
    pdf_path.write_bytes(_make_blank_pdf(1))

    # Simulate a stalled worker process on any platform (Linux or Windows).
    monkeypatch.setattr(_pdf, "_worker_command", lambda: [sys.executable, "-c", "import time; time.sleep(10)"])

    outcome = _pdf.validate_pdf_file(pdf_path, timeout_s=0.15)
    texts = _pdf.read_pdf_text(pdf_path, max_pages=1, timeout_s=0.15)

    assert outcome.valid is False
    assert outcome.restricted is False
    assert "timed out" in outcome.error.lower()
    assert texts == ()


def test_pdf_memory_bound_rejects_oom_worker_on_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not sys.platform.startswith("linux"):
        return
    pdf_path = tmp_path / "valid.pdf"
    pdf_path.write_bytes(_make_blank_pdf(1))

    # Worker applies Linux RLIMIT_AS via _apply_linux_limits and attempts a runaway allocation.
    alloc_script = (
        "import json, sys; "
        "from statement_fetch._pdf import _apply_linux_limits; "
        "req = json.loads(sys.stdin.read()); "
        "_apply_linux_limits(req['max_memory_bytes'], req['timeout_s']); "
        "_ = bytearray(req['max_memory_bytes']); "
        "print(json.dumps({'valid': True}))"
    )
    monkeypatch.setattr(_pdf, "_worker_command", lambda: [sys.executable, "-c", alloc_script])

    outcome = _pdf.validate_pdf_file(pdf_path, max_memory_bytes=128 * 1024 * 1024, timeout_s=5.0)

    assert outcome.valid is False
    assert outcome.restricted is False
    assert outcome.error != ""


# ---------------------------------------------------------------------------
# No reader logging and no private error leakage
# ---------------------------------------------------------------------------


def test_validate_pdf_emits_no_reader_logs_or_private_details(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    canary = "PRIVATE_ACCOUNT_999888777"
    corrupt_path = tmp_path / f"{canary}.pdf"
    # Craft a PDF with an intentionally wrong xref offset and private text to provoke pypdf warnings/errors.
    corrupt_path.write_bytes(
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R /Note ("
        + canary.encode("ascii")
        + b") >>\nendobj\nxref\n0 2\n0000000000 65535 f \n0000009999 00000 n \n"
        b"trailer\n<< /Size 2 /Root 1 0 R >>\nstartxref\n10\n%%EOF\n"
    )

    with caplog.at_level(logging.DEBUG):
        res = validate_pdf(corrupt_path)

    captured = capsys.readouterr()
    assert res.valid is False
    assert canary not in res.error
    assert str(tmp_path) not in res.error
    assert captured.out == ""
    assert captured.err == ""
    assert not [r for r in caplog.records if r.name.startswith("pypdf")]


# ---------------------------------------------------------------------------
# Bounded text extraction: _pdf.read_pdf_text
# ---------------------------------------------------------------------------


def test_read_pdf_text_extracts_bounded_pages(tmp_path: Path) -> None:
    pdf_path = tmp_path / "three_pages.pdf"
    pdf_path.write_bytes(_make_text_pdf(["First Page Alpha", "Second Page Beta", "Third Page Gamma"]))

    one = _pdf.read_pdf_text(pdf_path)
    two = _pdf.read_pdf_text(pdf_path, max_pages=2)
    all_pages = _pdf.read_pdf_text(pdf_path, max_pages=10)
    none_pages = _pdf.read_pdf_text(pdf_path, max_pages=0)

    assert len(one) == 1 and "First Page Alpha" in one[0]
    assert len(two) == 2 and "Second Page Beta" in two[1]
    assert len(all_pages) == 3 and "Third Page Gamma" in all_pages[2]
    assert none_pages == ()


def test_read_pdf_text_bounds_chars_per_page(tmp_path: Path) -> None:
    pdf_path = tmp_path / "long_text.pdf"
    pdf_path.write_bytes(_make_text_pdf(["A" * 500]))

    texts = _pdf.read_pdf_text(pdf_path, max_pages=1, max_chars_per_page=40)

    assert len(texts) == 1
    assert len(texts[0]) <= 40


def test_read_pdf_text_returns_empty_tuple_on_restricted_or_invalid(tmp_path: Path) -> None:
    locked = tmp_path / "locked.pdf"
    locked.write_bytes(_make_encrypted_pdf(user_password=secrets.token_hex(12)))
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\ngarbage\n%%EOF\n")
    zero = tmp_path / "zero.pdf"
    zero.write_bytes(_make_blank_pdf(0))
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(_make_scan_pdf())

    assert _pdf.read_pdf_text(locked, max_pages=1) == ()
    assert _pdf.read_pdf_text(broken, max_pages=1) == ()
    assert _pdf.read_pdf_text(zero, max_pages=1) == ()
    assert _pdf.read_pdf_text(tmp_path / "missing.pdf", max_pages=1) == ()
    # A valid scan/image-only PDF has 1 readable page with empty text.
    assert _pdf.read_pdf_text(scan, max_pages=1) == ("",)


def test_validate_pdf_accepts_nested_page_tree(tmp_path: Path) -> None:
    nested = tmp_path / "nested.pdf"
    nested.write_bytes(
        _build_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 2 >>",
                b"<< /Type /Pages /Parent 2 0 R /Kids [4 0 R 5 0 R] /Count 2 >>",
                b"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 72 72] >>",
                b"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 72 72] >>",
            ]
        )
    )

    res = validate_pdf(nested)

    assert res.valid is True
    assert res.kind == "pdf"
    assert res.restricted is False


# ---------------------------------------------------------------------------
# Encrypted page-tree validation (finding 1)
# ---------------------------------------------------------------------------


def _make_locked_rc4_raw_pdf(objects: list[bytes]) -> bytes:
    """Build a synthetic RC4-128 encrypted PDF with accessible top-level objects."""
    o_val = b"<" + (b"aa" * 32) + b">"
    u_val = b"<" + (b"bb" * 32) + b">"
    enc_obj = (
        b"<< /Filter /Standard /V 2 /R 3 /Length 128 /P -4 /O "
        + o_val
        + b" /U "
        + u_val
        + b" >>"
    )
    enc_num = len(objects) + 1
    return _build_raw_pdf(
        [*objects, enc_obj],
        trailer_extra=f"/Encrypt {enc_num} 0 R /ID [<01> <02>] ".encode("ascii"),
    )


def _make_locked_objstm_pdf(*, catalog_in_objstm: bool = False) -> bytes:
    """Build a synthetic RC4-128 PDF 1.5 whose Catalog or Pages lives in an encrypted /ObjStm."""
    parts: list[bytes] = [b"%PDF-1.5\n"]
    offsets: dict[int, int] = {0: 0}

    def add_obj(num: int, body: bytes) -> None:
        offsets[num] = sum(len(p) for p in parts)
        parts.append(f"{num} 0 obj\n".encode("ascii") + body + b"\nendobj\n")

    if not catalog_in_objstm:
        add_obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    o_val = b"<" + (b"aa" * 32) + b">"
    u_val = b"<" + (b"bb" * 32) + b">"
    add_obj(
        3,
        b"<< /Filter /Standard /V 2 /R 3 /Length 128 /P -4 /O "
        + o_val
        + b" /U "
        + u_val
        + b" >>",
    )
    add_obj(4, b"<< /Type /ObjStm /N 1 /First 4 /Length 16 >>\nstream\n0123456789abcdef\nendstream")

    xref_pos = sum(len(p) for p in parts)
    offsets[5] = xref_pos
    entries = b"".join(
        [
            struct.pack(">BIH", 0, 0, 65535),
            struct.pack(">BIH", 2, 4, 0) if catalog_in_objstm else struct.pack(">BIH", 1, offsets[1], 0),
            struct.pack(">BIH", 2, 4, 1 if catalog_in_objstm else 0),
            struct.pack(">BIH", 1, offsets[3], 0),
            struct.pack(">BIH", 1, offsets[4], 0),
            struct.pack(">BIH", 1, offsets[5], 0),
        ]
    )
    parts.append(
        f"5 0 obj\n<< /Type /XRef /Size 6 /W [1 4 2] /Root 1 0 R /Encrypt 3 0 R /ID [<01> <02>] /Length {len(entries)} >>\nstream\n".encode("ascii")
        + entries
        + b"\nendstream\nendobj\n"
        + f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return b"".join(parts)


def test_validate_pdf_rejects_locked_zero_page_pdf(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.encrypt(user_password=secrets.token_hex(12), owner_password="owner-pass", algorithm="RC4-128")
    buf = io.BytesIO()
    writer.write(buf)

    locked_zero = tmp_path / "locked_zero.pdf"
    locked_zero.write_bytes(buf.getvalue())

    res = validate_pdf(locked_zero)

    assert res.valid is False
    assert res.kind == "pdf"
    assert res.restricted is False


def test_validate_pdf_rejects_locked_invalid_accessible_page_trees(tmp_path: Path) -> None:
    dangling = tmp_path / "locked_dangling.pdf"
    dangling.write_bytes(
        _make_locked_rc4_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [9 0 R] /Count 1 >>",
            ]
        )
    )
    cyclic = tmp_path / "locked_cyclic.pdf"
    cyclic.write_bytes(
        _make_locked_rc4_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [2 0 R] /Count 1 >>",
            ]
        )
    )
    huge_count = tmp_path / "locked_huge_count.pdf"
    huge_count.write_bytes(
        _make_locked_rc4_raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 999999 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
            ]
        )
    )

    for p in (dangling, cyclic):
        res = validate_pdf(p)
        assert res.valid is False, f"expected {p.name} to be rejected"
        assert res.kind == "pdf"
        assert res.restricted is False

    over_limit = _pdf.validate_pdf_file(huge_count, max_pages=10)
    assert over_limit.valid is False
    assert over_limit.restricted is False


def test_validate_pdf_preserves_locked_pdf_with_inaccessible_objstm_page_tree(tmp_path: Path) -> None:
    pages_in_objstm = tmp_path / "locked_pages_objstm.pdf"
    pages_in_objstm.write_bytes(_make_locked_objstm_pdf(catalog_in_objstm=False))

    catalog_in_objstm = tmp_path / "locked_catalog_objstm.pdf"
    catalog_in_objstm.write_bytes(_make_locked_objstm_pdf(catalog_in_objstm=True))

    for p in (pages_in_objstm, catalog_in_objstm):
        res = validate_pdf(p)
        assert res.valid is True, f"expected {p.name} to be preserved as restricted"
        assert res.kind == "pdf"
        assert res.restricted is True
        assert res.error == ""


# ---------------------------------------------------------------------------
# Present /Contents references and inherited page geometry (finding 2)
# ---------------------------------------------------------------------------


def test_validate_pdf_rejects_dangling_or_non_stream_contents(tmp_path: Path) -> None:
    stream_obj = b"<< /Length 5 >>\nstream\nBT ET\nendstream"
    font_obj = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    cases = {
        "dangling_ref.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Contents 7 0 R >>",
        ],
        "integer_contents.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Contents 42 >>",
        ],
        "dict_contents.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Contents 4 0 R >>",
            font_obj,
        ],
        "array_dangling_ref.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Contents [4 0 R 7 0 R] >>",
            stream_obj,
        ],
        "array_integer_item.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Contents [4 0 R 42] >>",
            stream_obj,
        ],
        "indirect_array_dangling.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Contents 5 0 R >>",
            stream_obj,
            b"[4 0 R 7 0 R]",
        ],
    }

    for name, objects in cases.items():
        p = tmp_path / name
        p.write_bytes(_build_raw_pdf(objects))
        res = validate_pdf(p)
        assert res.valid is False, f"expected {name} to be rejected"
        assert res.kind == "pdf"
        assert res.restricted is False


def test_validate_pdf_accepts_valid_contents_arrays_and_inherited_geometry(tmp_path: Path) -> None:
    stream_a = b"<< /Length 5 >>\nstream\nBT ET\nendstream"
    stream_b = b"<< /Length 3 >>\nstream\nq Q\nendstream"

    cases = {
        "inline_contents_array.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] >>",
            b"<< /Type /Page /Parent 2 0 R /Contents [4 0 R 5 0 R] >>",
            stream_a,
            stream_b,
        ],
        "indirect_contents_array.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] >>",
            b"<< /Type /Page /Parent 2 0 R /Contents 6 0 R >>",
            stream_a,
            stream_b,
            b"[4 0 R 5 0 R]",
        ],
        "nested_inherited_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] >>",
            b"<< /Type /Pages /Parent 2 0 R /Kids [4 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 3 0 R >>",
        ],
        "child_overrides_ancestor_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 0 0] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 200] >>",
        ],
    }

    for name, objects in cases.items():
        p = tmp_path / name
        p.write_bytes(_build_raw_pdf(objects))
        res = validate_pdf(p)
        assert res.valid is True, f"expected {name} to be accepted, got error={res.error!r}"
        assert res.kind == "pdf"
        assert res.restricted is False


def test_validate_pdf_rejects_missing_or_invalid_page_geometry(tmp_path: Path) -> None:
    cases = {
        "missing_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R >>",
        ],
        "zero_width_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 0 792] >>",
        ],
        "zero_height_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 0] >>",
        ],
        "short_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612] >>",
        ],
        "non_array_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox 42 >>",
        ],
        "child_overrides_with_invalid_mediabox.pdf": [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 0 0] >>",
        ],
    }

    for name, objects in cases.items():
        p = tmp_path / name
        p.write_bytes(_build_raw_pdf(objects))
        res = validate_pdf(p)
        assert res.valid is False, f"expected {name} to be rejected"
        assert res.kind == "pdf"
        assert res.restricted is False
