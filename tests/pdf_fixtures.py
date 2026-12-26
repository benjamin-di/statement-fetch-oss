"""Deterministic, minimal, structurally valid synthetic PDF builders for tests."""
from __future__ import annotations

from collections.abc import Sequence


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _page_stream(text: str) -> bytes:
    lines = text.splitlines() or [""]
    commands = ["BT", "/F1 12 Tf", "72 720 Td", "14 TL"]
    for idx, line in enumerate(lines):
        safe = _escape_pdf_text(line)
        commands.append(f"({safe}) Tj" if idx == 0 else f"T* ({safe}) Tj")
    commands.append("ET")
    return "\n".join(commands).encode("latin-1")


def _assemble_pdf(
    objects: list[bytes],
    *,
    info_obj_id: int | None = None,
    min_bytes: int = 0,
) -> bytes:
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    def _build_tail(xref_pos: int) -> bytes:
        tail = bytearray(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
        for off in offsets[1:]:
            tail.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        info_ref = f" /Info {info_obj_id} 0 R" if info_obj_id is not None else ""
        tail.extend(
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R{info_ref} >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(tail)

    if min_bytes > 0:
        base_tail_len = len(_build_tail(len(buf)))
        deficit = min_bytes - (len(buf) + base_tail_len)
        if deficit > 0:
            # Pad with valid PDF comments before xref so all object offsets remain exact.
            chunk = b"% " + (b"0" * 76) + b"\n"
            while deficit > 0:
                if deficit >= len(chunk):
                    buf.extend(chunk)
                    deficit -= len(chunk)
                else:
                    pad_len = max(0, deficit - 3)
                    buf.extend(b"% " + (b"0" * pad_len) + b"\n")
                    deficit = 0

    xref_pos = len(buf)
    buf.extend(_build_tail(xref_pos))
    return bytes(buf)


def make_pdf(
    label: str = "sample",
    *,
    creator: str | None = None,
    min_bytes: int = 0,
) -> bytes:
    """Return a deterministic, minimal single-page PDF 1.4 containing `label`."""
    stream = _page_stream(label)
    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [4 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            b"4 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]
    info_obj_id: int | None = None
    if creator is not None:
        info_creator = _escape_pdf_text(creator)
        objects.append(f"6 0 obj\n<< /Creator ({info_creator}) >>\nendobj\n".encode("latin-1"))
        info_obj_id = 6
    return _assemble_pdf(objects, info_obj_id=info_obj_id, min_bytes=min_bytes)


def make_multipage_pdf(pages: Sequence[str], *, min_bytes: int = 0) -> bytes:
    """Return a deterministic multi-page PDF 1.4 with one page per entry in `pages`."""
    page_texts = list(pages) or [""]
    page_obj_ids: list[int] = []
    page_objects: list[bytes] = []
    next_id = 4
    for text in page_texts:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        page_obj_ids.append(page_id)
        stream = _page_stream(text)
        page_objects.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>\nendobj\n".encode("ascii")
        )
        page_objects.append(
            f"{content_id} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        )
    kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_ids)} >>\nendobj\n".encode("ascii"),
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        *page_objects,
    ]
    return _assemble_pdf(objects, min_bytes=min_bytes)
