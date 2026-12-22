"""Pure shared provider helpers for canonical naming, URL checking, and date math."""
from __future__ import annotations

import calendar
import contextlib
import re
import unicodedata
from datetime import date
from urllib.parse import urlsplit

from ._diagnostics import redact_text
from ._contracts import FetchRequest, Page, SessionClosedError, allowed_document_url

_ALLOWED_GENERIC_EXTS = frozenset({"csv", "pdf", "xls", "xlsx", "json", "xml", "zip"})
_PERIOD_SAFE_RE = re.compile(r"^[0-9A-Za-z_to-]+$")
_GENERIC_NAME_RE = re.compile(
    r"^(?P<provider>[a-z0-9]+(?:-[a-z0-9]+)*)--"
    r"(?:(?P<owner>personal|joint)--)?"
    r"(?:rel-(?P<rel>[a-z0-9]+)--)?"
    r"(?P<kind>[a-z0-9]+(?:-[a-z0-9]+)*)_"
    r"(?P<period>[0-9A-Za-z_to-]+)\."
    r"(?P<ext>csv|pdf|xls|xlsx|json|xml|zip)$",
    re.IGNORECASE,
)


def format_artifact_filename(
    provider: str,
    kind: str,
    period: str,
    ext: str,
    *,
    owner: str = "",
    rel: str = "",
) -> str:
    """Format a standardized generic `--`-delimited artifact filename for providers."""
    prov_slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]+", "-", (provider or "").strip().lower())).strip("-")
    kind_slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]+", "-", (kind or "").strip().lower())).strip("-")
    period_clean = (period or "").strip()
    ext_clean = (ext or "").strip().lower().lstrip(".")
    if not prov_slug or not kind_slug or not period_clean or not ext_clean:
        raise ValueError("provider, kind, period, and ext are required to format an artifact filename.")
    if ext_clean not in _ALLOWED_GENERIC_EXTS:
        raise ValueError(f"Unsupported artifact extension: {ext!r}")
    if not _PERIOD_SAFE_RE.fullmatch(period_clean) or ".." in period_clean:
        raise ValueError(f"Invalid artifact period token: {period!r}")
    parts = [prov_slug]
    owner_clean = (owner or "").strip().lower()
    if owner_clean:
        if owner_clean not in ("personal", "joint"):
            raise ValueError(f"Invalid owner {owner!r}; expected 'personal', 'joint', or empty.")
        parts.append(owner_clean)
    rel_clean = re.sub(r"[^a-z0-9]+", "", (rel or "").strip().lower())
    if rel_clean:
        parts.append(f"rel-{rel_clean}")
    parts.append(kind_slug)
    result = f"{'--'.join(parts)}_{period_clean}.{ext_clean}"
    if not _GENERIC_NAME_RE.match(result):
        raise ValueError(f"Formatted filename failed canonical provenance validation: {result!r}")
    return result


def is_allowed_post_login_url(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    path_prefixes: tuple[str, ...] = (),
    exclude_substrings: tuple[str, ...] = (),
    require_fragment: bool = False,
) -> bool:
    """Host-checked post-login URL matcher (prevents query-string domain spoofing)."""
    raw = (url or "").strip()
    if not raw or not allowed_document_url(raw, hosts=allowed_hosts):
        return False
    low = raw.lower()
    if any(tok in low for tok in exclude_substrings):
        return False
    parts = urlsplit(raw)
    if require_fragment and not (parts.fragment or "").strip():
        return False
    if path_prefixes:
        path_low = (parts.path or "").lower()
        if not any(path_low.startswith(p.lower()) for p in path_prefixes):
            return False
    return True


def slugify_doc_part(raw: str, *, max_len: int | None = None, default: str = "statement") -> str:
    """Fold Unicode to ASCII and slugify into a safe filename component."""
    folded = unicodedata.normalize("NFKD", raw or "").encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", folded.strip().lower()).strip("-")
    if max_len is not None and max_len > 0 and len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or default


def subtract_months(d: date, months: int) -> date:
    """Subtract `months` calendar months from `d`, clamping day to the target month's length."""
    total = d.year * 12 + (d.month - 1) - months
    y, m = divmod(total, 12)
    m += 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


_PAGE_STATES_EMPTY_JS = """(pattern) => {
  const re = new RegExp(pattern, 'i');
  const texts = [];
  const visit = (doc) => {
    if (!doc || !doc.body) return;
    texts.push(String(doc.body.innerText || ''));
    for (const el of doc.querySelectorAll('frame, iframe')) {
      const box = el.getBoundingClientRect();
      if (!box.width || !box.height || getComputedStyle(el).visibility === 'hidden') continue;
      try { visit(el.contentDocument); } catch (_) {}
    }
  };
  visit(document);
  return texts.some((t) => re.test(t.replace(/\\s+/g, ' ')));
}"""


# Short lines that say "no" or "sorry": the wording a pattern may be missing.
_UNREAD_HINT_JS = """() => {
  const lines = String((document.body && document.body.innerText) || '').split(/[\\n.!]+/);
  const re = /(^|\\s)(no|not|none|unable|cannot|sorry|keine?|nicht|não|nenhum[a]?|sem)(\\s|$)/i;
  return lines.map((t) => t.replace(/\\s+/g, ' ').trim())
    .filter((t) => t.length >= 6 && t.length <= 90 && re.test(t))
    .slice(0, 3);
}"""


async def page_says(page: Page, pattern: str) -> bool:
    """`page_states_empty` without the diagnostic note, for use while still waiting."""
    try:
        return await page.evaluate(_PAGE_STATES_EMPTY_JS, pattern) is True
    except SessionClosedError:
        raise
    except Exception:
        return False


async def page_states_empty(page: Page, pattern: str) -> bool:
    """True when the page (or a same-origin frame) visibly says, per `pattern`, that it has no documents.

    Use it after a list selector timed out, to tell a portal that says "nothing here" from a page that
    was never read. Any failure to look counts as not stated.
    `pattern` must name the documents and their absence ("no statements available"); wording such as
    "no new messages" or "no permission" says nothing about the list. When nothing matches, the run's
    diagnostics keep up to three short "no ..." lines from the page, without digits, so that a wording
    this pattern does not know can be added.
    """
    if await page_says(page, pattern):
        return True
    note = getattr(page, "note_step", None)
    if callable(note):
        with contextlib.suppress(Exception):
            lines = await page.evaluate(_UNREAD_HINT_JS)
            if isinstance(lines, list) and lines:
                note("page.unread", " | ".join(re.sub(r"\d", "#", redact_text(str(line))) for line in lines[:3]))
    return False


def resolve_auto_widen(req: FetchRequest) -> bool:
    """Resolve `auto_widen` option from `req.options`, defaulting to `not req.explicit_range`."""
    raw = req.options.get("auto_widen")
    if raw is None:
        return not req.explicit_range
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("", "auto"):
        return not req.explicit_range
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return not req.explicit_range
