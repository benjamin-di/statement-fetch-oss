"""Bounded, isolated structural PDF validation and text extraction backed by `pypdf`."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import stat
import subprocess
import sys
import warnings
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

DEFAULT_MAX_PDF_BYTES: int = 64 * 1024 * 1024
DEFAULT_MAX_PDF_PAGES: int = 2000
DEFAULT_PDF_TIMEOUT_S: float = 10.0
DEFAULT_MAX_PDF_MEMORY_BYTES: int = 256 * 1024 * 1024
DEFAULT_MAX_CHARS_PER_PAGE: int = 256 * 1024
DEFAULT_MAX_STREAM_BYTES: int = 32 * 1024 * 1024

_HEADER_SCAN_BYTES = 4096
_TRAILER_SCAN_BYTES = 4096
_MAX_PAGE_TREE_DEPTH = 64
_ROOT_RECOVERY_LIMIT = 10_000
_XREF_STREAM_MAX_ENTRIES = 200_000
_INACCESSIBLE = object()


@dataclass(frozen=True)
class PdfCheckResult:
    """Result of bounded structural PDF inspection."""

    valid: bool
    restricted: bool = False
    pages: int = 0
    error: str = ""


def _worker_command() -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).resolve())]


def _precheck_pdf_file(path: Path, *, max_bytes: int) -> str | None:
    """Fast in-process stat, byte-size, `%PDF-` header, and `%%EOF` trailer check."""
    if max_bytes <= 0:
        return "PDF exceeds maximum size limit"
    try:
        st = path.stat()
    except OSError:
        return "PDF file could not be read"
    if not stat.S_ISREG(st.st_mode):
        return "PDF path is not a regular file"
    if st.st_size == 0:
        return "empty PDF file"
    if st.st_size > max_bytes:
        return f"PDF exceeds maximum size limit ({max_bytes} bytes)"
    try:
        with path.open("rb") as fh:
            head = fh.read(min(st.st_size, _HEADER_SCAN_BYTES))
            if not head.lstrip().startswith(b"%PDF-"):
                return "missing %PDF- magic header"
            tail_offset = max(0, st.st_size - _TRAILER_SCAN_BYTES)
            fh.seek(tail_offset)
            tail = fh.read(_TRAILER_SCAN_BYTES)
            if b"%%EOF" not in tail:
                return "missing %%EOF trailer (truncated PDF)"
    except OSError:
        return "PDF file could not be read"
    return None


def _run_pdf_worker(payload: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
    """Run PDF parsing in an isolated subprocess with wall-clock timeout and suppressed stderr."""
    if timeout_s <= 0:
        return {"valid": False, "restricted": False, "error": "PDF validation timed out"}
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            _worker_command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError:
        return {"valid": False, "restricted": False, "error": "PDF validator worker failed to start"}

    raw_input = json.dumps(payload).encode("utf-8")
    try:
        stdout_bytes, _ = proc.communicate(input=raw_input, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        return {"valid": False, "restricted": False, "error": "PDF validation timed out"}
    except OSError:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        return {"valid": False, "restricted": False, "error": "PDF validator worker communication failed"}

    if proc.returncode != 0:
        return {"valid": False, "restricted": False, "error": "PDF validation exceeded resource limits or failed"}
    try:
        parsed = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"valid": False, "restricted": False, "error": "invalid PDF validator worker response"}
    if not isinstance(parsed, dict):
        return {"valid": False, "restricted": False, "error": "invalid PDF validator worker response"}
    return parsed


def validate_pdf_file(
    path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
    timeout_s: float = DEFAULT_PDF_TIMEOUT_S,
    max_memory_bytes: int = DEFAULT_MAX_PDF_MEMORY_BYTES,
) -> PdfCheckResult:
    """Validate PDF structure in an isolated process with strict byte, page, time, and memory bounds."""
    pdf_path = Path(path)
    pre_err = _precheck_pdf_file(pdf_path, max_bytes=max_bytes)
    if pre_err is not None:
        return PdfCheckResult(valid=False, error=pre_err)
    if max_pages < 1:
        return PdfCheckResult(valid=False, error="invalid maximum page limit")

    res = _run_pdf_worker(
        {
            "mode": "validate",
            "path": str(pdf_path),
            "max_pages": int(max_pages),
            "max_memory_bytes": int(max_memory_bytes),
            "timeout_s": float(timeout_s),
        },
        timeout_s=timeout_s,
    )
    valid = bool(res.get("valid", False))
    restricted = bool(res.get("restricted", False)) if valid else False
    pages = int(res.get("pages", 0)) if isinstance(res.get("pages"), int) else 0
    error = "" if valid else str(res.get("error") or "invalid PDF structure")
    return PdfCheckResult(valid=valid, restricted=restricted, pages=pages, error=error)


def read_pdf_text(
    path: Path,
    *,
    max_pages: int = 1,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_total_pages: int = DEFAULT_MAX_PDF_PAGES,
    timeout_s: float = DEFAULT_PDF_TIMEOUT_S,
    max_memory_bytes: int = DEFAULT_MAX_PDF_MEMORY_BYTES,
    max_chars_per_page: int = DEFAULT_MAX_CHARS_PER_PAGE,
) -> tuple[str, ...]:
    """Return bounded page texts from a valid readable PDF, or `()` on failure/restricted."""
    if max_pages <= 0 or max_chars_per_page < 0:
        return ()
    pdf_path = Path(path)
    if _precheck_pdf_file(pdf_path, max_bytes=max_bytes) is not None:
        return ()
    if max_total_pages < 1:
        return ()

    res = _run_pdf_worker(
        {
            "mode": "text",
            "path": str(pdf_path),
            "max_pages": int(max_total_pages),
            "extract_pages": int(min(max_pages, max_total_pages)),
            "max_chars_per_page": int(max_chars_per_page),
            "max_memory_bytes": int(max_memory_bytes),
            "timeout_s": float(timeout_s),
        },
        timeout_s=timeout_s,
    )
    if not res.get("valid") or res.get("restricted"):
        return ()
    raw_texts = res.get("texts")
    if not isinstance(raw_texts, list) or not all(isinstance(t, str) for t in raw_texts):
        return ()
    return tuple(raw_texts)


# ---------------------------------------------------------------------------
# Content fingerprint and isolated worker internals
# ---------------------------------------------------------------------------


def pdf_content_digest(path: Path) -> str | None:
    """Fingerprint page streams independently of timestamps and other document metadata."""
    if _precheck_pdf_file(path, max_bytes=DEFAULT_MAX_PDF_BYTES) is not None:
        return None
    result = _run_pdf_worker({"mode": "digest", "path": str(path)}, timeout_s=DEFAULT_PDF_TIMEOUT_S)
    digest = result.get("digest")
    return digest if isinstance(digest, str) and len(digest) == 64 else None


def _silence_reader_logging() -> None:
    logging.disable(logging.CRITICAL)
    pypdf_logger = logging.getLogger("pypdf")
    pypdf_logger.handlers.clear()
    pypdf_logger.addHandler(logging.NullHandler())
    pypdf_logger.propagate = False
    pypdf_logger.setLevel(logging.CRITICAL + 1)
    warnings.simplefilter("ignore")


def _apply_linux_limits(max_memory_bytes: int, timeout_s: float) -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        import resource
    except ImportError:
        return

    if max_memory_bytes > 0:
        _, hard_as = resource.getrlimit(resource.RLIMIT_AS)
        target_as = int(max_memory_bytes)
        if hard_as != resource.RLIM_INFINITY:
            target_as = min(target_as, hard_as)
        resource.setrlimit(resource.RLIMIT_AS, (target_as, hard_as))

    if timeout_s > 0:
        _, hard_cpu = resource.getrlimit(resource.RLIMIT_CPU)
        target_cpu = max(1, math.ceil(timeout_s) + 1)
        if hard_cpu != resource.RLIM_INFINITY:
            target_cpu = min(target_cpu, hard_cpu)
        resource.setrlimit(resource.RLIMIT_CPU, (target_cpu, hard_cpu))


def _apply_pypdf_stream_limits() -> None:
    from pypdf import get_configuration, overwrite_configuration

    # This process handles one PDF. Keep any stricter parser defaults in effect.
    config = get_configuration()
    limits = {}
    for field in (
        "maximum_declared_stream_length",
        "array_based_stream_maximum_output_length",
        "image_maximum_buffer_size",
        "jbig2_maximum_output_length",
        "lzw_maximum_output_length",
        "run_length_maximum_output_length",
        "zlib_maximum_output_length",
        "brotli_maximum_output_length",
        "ascii85_maximum_output_length",
    ):
        current = getattr(config, field, None)
        if isinstance(current, int) and current > DEFAULT_MAX_STREAM_BYTES:
            limits[field] = DEFAULT_MAX_STREAM_BYTES
    overwrite_configuration(config, **limits)


def _open_reader(path: Path) -> Any:
    from pypdf import PdfReader

    return PdfReader(
        str(path),
        strict=False,
        root_object_recovery_limit=_ROOT_RECOVERY_LIMIT,
        xref_stream_maximum_entries=_XREF_STREAM_MAX_ENTRIES,
    )


def _deref(obj: Any) -> Any:
    return obj.get_object() if hasattr(obj, "get_object") else obj


def _raw_get(mapping: Any, key: str) -> Any:
    if hasattr(mapping, "raw_get"):
        try:
            return mapping.raw_get(key)
        except KeyError:
            return None
    return mapping.get(key)


def _deref_for_validation(reader: Any, obj: Any, *, encrypted: bool) -> Any:
    if not encrypted:
        return _deref(obj)

    from pypdf.errors import DependencyError, FileNotDecryptedError
    from pypdf.generic import IndirectObject

    if isinstance(obj, IndirectObject):
        xref_objstm = getattr(reader, "xref_objStm", None)
        if obj.generation == 0 and isinstance(xref_objstm, dict) and obj.idnum in xref_objstm:
            return _INACCESSIBLE
        has_override = hasattr(reader, "_override_encryption")
        prev_override = getattr(reader, "_override_encryption", False)
        if has_override:
            reader._override_encryption = True
        try:
            return obj.get_object()
        except (FileNotDecryptedError, DependencyError):
            return _INACCESSIBLE
        finally:
            if has_override:
                reader._override_encryption = prev_override
    try:
        return _deref(obj)
    except (FileNotDecryptedError, DependencyError):
        return _INACCESSIBLE


def _has_valid_encrypt_structure(reader: Any) -> bool:
    trailer = getattr(reader, "trailer", None)
    if not isinstance(trailer, dict):
        return False
    raw_root = _raw_get(trailer, "/Root")
    if raw_root is None:
        return False
    xref = getattr(reader, "xref", None)
    xref_objstm = getattr(reader, "xref_objStm", None)
    if not xref and not xref_objstm:
        return False
    enc = _deref(trailer.get("/Encrypt"))
    if not isinstance(enc, dict):
        return False
    filt = _deref(enc.get("/Filter"))
    if not isinstance(filt, str) or not filt:
        return False
    if filt == "/Standard":
        v = _deref(enc.get("/V"))
        r = _deref(enc.get("/R"))
        p = _deref(enc.get("/P"))
        o_val = _deref(enc.get("/O"))
        u_val = _deref(enc.get("/U"))
        if not isinstance(v, int) or v not in (1, 2, 3, 4, 5):
            return False
        if not isinstance(r, int) or r not in (2, 3, 4, 5, 6):
            return False
        if not isinstance(p, int):
            return False
        if not isinstance(o_val, (str, bytes)) or not o_val:
            return False
        if not isinstance(u_val, (str, bytes)) or not u_val:
            return False
    return True


def _validate_media_box(reader: Any, raw_box: Any, *, encrypted: bool) -> tuple[bool, bool]:
    """Validate a PDF rectangle for /MediaBox; return (is_valid, saw_inaccessible)."""
    if raw_box is None:
        return False, False
    box = _deref_for_validation(reader, raw_box, encrypted=encrypted)
    if box is _INACCESSIBLE:
        return True, True
    if not isinstance(box, list) or len(box) != 4:
        return False, False
    coords: list[float] = []
    for raw_val in box:
        val = _deref_for_validation(reader, raw_val, encrypted=encrypted)
        if val is _INACCESSIBLE:
            return True, True
        if isinstance(val, bool) or not isinstance(val, (int, float, Decimal)):
            return False, False
        fval = float(val)
        if not math.isfinite(fval):
            return False, False
        coords.append(fval)
    if coords[0] == coords[2] or coords[1] == coords[3]:
        return False, False
    return True, False


def _validate_page_contents(
    reader: Any,
    page: dict[str, Any],
    *,
    encrypted: bool,
    content_refs_remaining: int,
) -> tuple[int, bool, str | None]:
    """Validate optional /Contents (single stream or array of streams) without decompressing."""
    from pypdf.generic import IndirectObject, NullObject, StreamObject

    if "/Contents" not in page:
        return 0, False, None
    raw_contents = _raw_get(page, "/Contents")
    if raw_contents is None:
        return 0, False, "invalid PDF page contents"
    if not isinstance(raw_contents, IndirectObject) and isinstance(raw_contents, NullObject):
        return 0, False, None
    if content_refs_remaining < 1:
        return 1, False, "PDF exceeds maximum page content reference limit"

    contents = _deref_for_validation(reader, raw_contents, encrypted=encrypted)
    if contents is _INACCESSIBLE:
        return 1, True, None
    if isinstance(contents, StreamObject):
        return 1, False, None
    if isinstance(contents, list):
        used = 0
        saw_inaccessible = False
        for raw_item in contents:
            used += 1
            if used > content_refs_remaining:
                return used, saw_inaccessible, "PDF exceeds maximum page content reference limit"
            item = _deref_for_validation(reader, raw_item, encrypted=encrypted)
            if item is _INACCESSIBLE:
                saw_inaccessible = True
                continue
            if not isinstance(item, StreamObject):
                return used, saw_inaccessible, "invalid PDF page contents"
        return used, saw_inaccessible, None
    return 0, False, "invalid PDF page contents"


def _validate_page_tree(reader: Any, *, max_pages: int, encrypted: bool = False) -> tuple[int, str | None]:
    from pypdf.generic import IndirectObject, NullObject

    trailer = getattr(reader, "trailer", None)
    if not isinstance(trailer, dict):
        return 0, "invalid PDF trailer"
    raw_root = _raw_get(trailer, "/Root")
    root = _deref_for_validation(reader, raw_root, encrypted=encrypted)
    if root is _INACCESSIBLE:
        return 0, None
    if not isinstance(root, dict):
        return 0, "invalid PDF catalog"
    pages_raw = _raw_get(root, "/Pages")
    pages_root = _deref_for_validation(reader, pages_raw, encrypted=encrypted)
    if pages_root is _INACCESSIBLE:
        return 0, None
    if not isinstance(pages_root, dict):
        return 0, "invalid PDF page tree"
    if "/Count" in pages_root:
        declared = _deref_for_validation(reader, _raw_get(pages_root, "/Count"), encrypted=encrypted)
        if declared is not _INACCESSIBLE:
            if isinstance(declared, bool) or not isinstance(declared, int) or declared < 0:
                return 0, "invalid PDF page tree"
            if declared > max_pages:
                return 0, f"PDF exceeds maximum page limit ({max_pages})"

    visited_refs: set[tuple[int, int]] = set()
    visited_inline: set[int] = set()
    max_nodes = max_pages * 4 + 64
    nodes_seen = 0
    leaf_pages = 0
    saw_inaccessible = False
    content_refs_remaining = max_pages * 32 + 256
    stack: list[tuple[Any, int, tuple[bool, bool] | None]] = [(pages_raw, 0, None)]

    while stack:
        raw_node, depth, inherited_box = stack.pop()
        if depth > _MAX_PAGE_TREE_DEPTH:
            return 0, "invalid PDF page tree"
        nodes_seen += 1
        if nodes_seen > max_nodes:
            return 0, f"PDF exceeds maximum page limit ({max_pages})"

        if isinstance(raw_node, IndirectObject):
            ref_key = (raw_node.idnum, raw_node.generation)
            if ref_key in visited_refs:
                return 0, "cyclic PDF page tree"
            visited_refs.add(ref_key)
            node = _deref_for_validation(reader, raw_node, encrypted=encrypted)
        else:
            node = _deref_for_validation(reader, raw_node, encrypted=encrypted)
            if isinstance(node, dict):
                obj_id = id(node)
                if obj_id in visited_inline:
                    return 0, "cyclic PDF page tree"
                visited_inline.add(obj_id)

        if node is _INACCESSIBLE:
            saw_inaccessible = True
            continue
        if not isinstance(node, dict):
            return 0, "invalid PDF page tree"

        node_box_state = inherited_box
        if "/MediaBox" in node:
            raw_box = _raw_get(node, "/MediaBox")
            if not (not isinstance(raw_box, IndirectObject) and isinstance(raw_box, NullObject)):
                node_box_state = _validate_media_box(reader, raw_box, encrypted=encrypted)

        node_type = _deref_for_validation(reader, _raw_get(node, "/Type"), encrypted=encrypted)
        if node_type is _INACCESSIBLE:
            saw_inaccessible = True
            continue
        if node_type == "/Page":
            leaf_pages += 1
            if leaf_pages > max_pages:
                return 0, f"PDF exceeds maximum page limit ({max_pages})"
            if node_box_state is None or not node_box_state[0]:
                return 0, "invalid PDF page geometry"
            if node_box_state[1]:
                saw_inaccessible = True
            refs_used, contents_inaccessible, contents_err = _validate_page_contents(
                reader,
                node,
                encrypted=encrypted,
                content_refs_remaining=content_refs_remaining,
            )
            content_refs_remaining -= refs_used
            if contents_inaccessible:
                saw_inaccessible = True
            if contents_err is not None:
                return 0, contents_err
        elif node_type == "/Pages":
            kids = _deref_for_validation(reader, _raw_get(node, "/Kids"), encrypted=encrypted)
            if kids is _INACCESSIBLE:
                saw_inaccessible = True
                continue
            if not isinstance(kids, list):
                return 0, "invalid PDF page tree"
            for kid in reversed(kids):
                stack.append((kid, depth + 1, node_box_state))
        else:
            return 0, "invalid PDF page tree"

    if leaf_pages < 1:
        if encrypted and saw_inaccessible:
            return 0, None
        return 0, "PDF has no readable pages"

    if encrypted:
        return (0 if saw_inaccessible else leaf_pages), None

    pypdf_count = len(reader.pages)
    if pypdf_count < 1:
        return 0, "PDF has no readable pages"
    if pypdf_count > max_pages:
        return 0, f"PDF exceeds maximum page limit ({max_pages})"
    first_page = reader.pages[0]
    if not isinstance(first_page, dict):
        return 0, "invalid PDF page tree"
    return pypdf_count, None


def _inspect_in_worker(request: dict[str, Any]) -> dict[str, Any]:
    _silence_reader_logging()
    max_memory_bytes = int(request.get("max_memory_bytes", DEFAULT_MAX_PDF_MEMORY_BYTES))
    timeout_s = float(request.get("timeout_s", DEFAULT_PDF_TIMEOUT_S))
    _apply_linux_limits(max_memory_bytes, timeout_s)

    try:
        from pypdf.errors import DependencyError, LimitReachedError, PyPdfError
    except ImportError:
        return {"valid": False, "restricted": False, "error": "PDF parser unavailable"}

    _apply_pypdf_stream_limits()

    path = Path(str(request.get("path") or ""))
    mode = str(request.get("mode") or "validate")
    max_pages = int(request.get("max_pages", DEFAULT_MAX_PDF_PAGES))
    extract_pages = int(request.get("extract_pages", 1))
    max_chars_per_page = int(request.get("max_chars_per_page", DEFAULT_MAX_CHARS_PER_PAGE))

    try:
        reader = _open_reader(path)
    except DependencyError as exc:
        msg = str(exc).lower()
        if "aes" in msg or "cryptography" in msg:
            return {"valid": True, "restricted": True, "pages": 0}
        return {"valid": False, "restricted": False, "error": "PDF parser dependency unavailable"}
    except LimitReachedError:
        return {"valid": False, "restricted": False, "error": "PDF exceeded parser resource limits"}
    except MemoryError:
        return {"valid": False, "restricted": False, "error": "PDF validation exceeded memory limit"}
    except (PyPdfError, RecursionError, ValueError, TypeError, KeyError, IndexError, OSError, NotImplementedError):
        return {"valid": False, "restricted": False, "error": "invalid PDF structure"}

    restricted = False
    if reader.is_encrypted:
        if not _has_valid_encrypt_structure(reader):
            return {"valid": False, "restricted": False, "error": "invalid encrypted PDF structure"}
        try:
            decrypted = reader.decrypt("")
        except DependencyError:
            restricted = True
        except MemoryError:
            return {"valid": False, "restricted": False, "error": "PDF validation exceeded memory limit"}
        except (PyPdfError, NotImplementedError, ValueError, TypeError, KeyError, RecursionError, OSError):
            return {"valid": False, "restricted": False, "error": "invalid encrypted PDF structure"}
        else:
            if not decrypted:
                restricted = True

    try:
        page_count, tree_err = _validate_page_tree(reader, max_pages=max_pages, encrypted=restricted)
    except LimitReachedError:
        return {"valid": False, "restricted": False, "error": "PDF exceeded parser resource limits"}
    except MemoryError:
        return {"valid": False, "restricted": False, "error": "PDF validation exceeded memory limit"}
    except (PyPdfError, RecursionError, ValueError, TypeError, KeyError, IndexError, OSError):
        return {"valid": False, "restricted": False, "error": "invalid PDF page tree"}

    if tree_err is not None:
        return {"valid": False, "restricted": False, "error": tree_err}

    if restricted:
        return {"valid": True, "restricted": True, "pages": page_count}

    if mode == "digest":
        digest = hashlib.sha256()
        nonempty = False
        for page in reader.pages:
            contents = page.get_contents()
            data = contents.get_data() if contents is not None else b""
            nonempty |= bool(data)
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
        return {"valid": True, "digest": digest.hexdigest() if nonempty else None}

    if mode == "text":
        texts: list[str] = []
        limit = min(page_count, max(0, extract_pages))
        try:
            for idx in range(limit):
                txt = reader.pages[idx].extract_text() or ""
                if len(txt) > max_chars_per_page:
                    txt = txt[:max_chars_per_page]
                texts.append(txt)
        except (LimitReachedError, MemoryError):
            return {"valid": False, "restricted": False, "error": "PDF text extraction exceeded resource limits"}
        except (PyPdfError, RecursionError, ValueError, TypeError, KeyError, IndexError, OSError):
            return {"valid": False, "restricted": False, "error": "PDF text extraction failed"}
        return {"valid": True, "restricted": False, "pages": page_count, "texts": texts}

    return {"valid": True, "restricted": False, "pages": page_count}


def _worker_main() -> int:
    _silence_reader_logging()
    try:
        raw = sys.stdin.read()
        req = json.loads(raw)
        if not isinstance(req, dict):
            result: dict[str, Any] = {"valid": False, "restricted": False, "error": "invalid worker request"}
        else:
            result = _inspect_in_worker(req)
    except MemoryError:
        result = {"valid": False, "restricted": False, "error": "PDF validation exceeded memory limit"}
    except Exception:  # noqa: BLE001
        result = {"valid": False, "restricted": False, "error": "invalid PDF structure"}
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_worker_main())
