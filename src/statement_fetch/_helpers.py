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


_VISIBLE_TEXTS_JS = """(within) => {
  if (within) {
    return Array.from(document.querySelectorAll(within))
      .filter((el) => el.getClientRects().length)
      .map((el) => String(el.innerText || ''));
  }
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
  return texts;
}"""


def _without_accents(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))


# Every word a sentence may contain and still mean only "nothing here". A word outside this list (approval,
# maintenance, new, sign, ...) may change what is missing or why, so the sentence proves nothing.
_EMPTY_SENTENCE_WORDS = frozenset(
    _without_accents(
        """
        a account accounts activity advice advices all an and any are at available be been card cards chosen
        criteria currently date dates day days display displayed do document documents don't during eadvice
        eadvices estatement estatements export file files filter filters folder for form forms found from have
        here history in invoice invoices is item items last library list match matching moment month months
        movement movements no not nothing of on or past period product products range recent record records
        relevant report reports result results search section selected show shown sorry specified statement
        statements tax the there these this time to transaction transactions until view was were with within
        year years yet you your

        aktuell anzuzeigen ausgewählten bisher das dem den der derzeit die diese diesem diesen dieser dieses
        dokumente es für gefunden gewählten haben hier ihr ihre ihrem ihren im in ist jahr karte keine konto
        leer liegen momentan monat noch postbox postfach rechnungen sie sind verfügbar vorhanden wurden zeitraum
        zu zum zur zurzeit

        ano ao aplicações apresentar as associadas associados avisos cartões comprovativos conta contas
        critérios créditos data datas de declarações depósitos disponíveis disponível dispõe documentos e
        empréstimos encontradas encontrados escolhido esta este existem extractos extratos foram há indicada
        indicado intervalo momento movimentos mês na nas nesta neste no nos não o ordem os ou para período
        pesquisa possui prazo quaisquer registos relatórios resultados selecionada selecionadas selecionado
        selecionados sem tem transferências à às

        january february march april may june july august september october november december
        jan feb mar apr jun jul aug sep sept oct nov dec
        januar februar märz mai juni juli oktober dezember
        janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro
        """
    ).split()
)
_WORD_RE = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*")
_SENTENCE_END_RE = re.compile(r"[\n\r\t.!?;:|]+")
# "No files selected" describes a control, not the list.
_NONE_SELECTED_RE = re.compile(
    r"\bno (?:(?!for |from |in |on |within |during )\w+ ){1,3}selected\b"
    r"|\b(?:avisos|cartoes|contas|declaracoes|documentos|extrac?tos|movimentos|registos) selecionad[oa]s\b(?<!as contas selecionadas)"
)
# Next to "no documents", these say why there are none: the list could not be read, or not yet.
_NOT_READ_RE = re.compile(
    r"maintenance|temporar|unavailable|technical|outage|disrupt|interrupt|offline|unable|went wrong|\berrors?\b|\bfail"
    r"|\bproblem|\b(?:can't|(?:can|could|did|do|does|is|was)(?:not|n't| not)) (?:be|been|complete|connect|display|find|get|load"
    r"|process|reach|respon|retriev|show)|\b(?:try|again|back|check|come|return)\b.{0,30}\blater\b|\bretry\b|\breload"
    r"|\brefresh|\bexpired\b|timed out|\bloading\b|\bprocessing\b|please wait"
    r"|wartung|spater|technisch|storung|fehler|abgelaufen|nicht (?:moglich|verfugbar|geladen|erreichbar)"
    r"|(?:wird|werden) geladen|bitte warten|neu laden"
    r"|manutenc|mais tarde|indispon|\berros?\b|\bfalh|nao foi possivel|\btente\b|expirad|a (?:carregar|processar)|aguarde"
)
_TRY_AGAIN_RE = re.compile(r"\btry again\b|erneut")
_SEARCH_ADVICE_RE = re.compile(r"\b(?:search|criteria|dates?|range|filters?|period)\b|suche|zeitraum")
# As a heading, these say that the empty list is not the one with the issued documents.
_OTHER_LIST_RE = re.compile(
    r"pending|awaiting|approval|authori[sz]|scheduled|upcoming|draft|\bnew\b|unread|vorgemerkt|ausstehend|neue\b"
    r"|ungelesen|entwurf|entwurfe|pendente|agendad|nao lid|rascunho|por (?:assinar|autorizar|aprovar)|\bnov[ao]s\b"
)
# SharePoint names the library in its empty view; the name says nothing about the list.
_LIBRARY_NAME_RE = re.compile(r'\bof the "[^"\n]{1,80}" (?=document library|library|list)')


def _sentences(text: str) -> list[str]:
    plain = _LIBRARY_NAME_RE.sub("of the ", _without_accents(text.replace("\u2019", "'")).lower())
    return [" ".join(part.split()) for part in _SENTENCE_END_RE.split(plain) if _WORD_RE.search(part)]


def text_states_empty(text: str, pattern: str) -> bool:
    """True when a sentence of the visible `text` says, per `pattern`, only that there are no documents.

    A portal that is down often says "no documents available" as well, and other parts of a page have
    their own empty lists. So the sentence may contain no word beyond `_EMPTY_SENTENCE_WORDS`, the two
    sentences on either side may not say that something failed or is loading, and the line above may
    not announce another list. A wording this does not know counts as not stated.
    """
    sentences = _sentences(str(text or ""))
    wanted = re.compile(_without_accents(pattern), re.IGNORECASE)
    for i, sentence in enumerate(sentences):
        if not wanted.search(sentence) or _NONE_SELECTED_RE.search(sentence):
            continue
        if any(word not in _EMPTY_SENTENCE_WORDS for word in _WORD_RE.findall(sentence)):
            continue
        around = sentences[max(0, i - 2) : i] + sentences[i + 1 : i + 3]
        if any(
            _NOT_READ_RE.search(near) or (_TRY_AGAIN_RE.search(near) and not _SEARCH_ADVICE_RE.search(near))
            for near in around
        ):
            continue
        if i and _OTHER_LIST_RE.search(sentences[i - 1]):
            continue
        return True
    return False


# Short lines that say "no" or "sorry": the wording a pattern may be missing.
_UNREAD_HINT_JS = """() => {
  const lines = String((document.body && document.body.innerText) || '').split(/[\\n.!]+/);
  const re = /(^|\\s)(no|not|none|unable|cannot|sorry|keine?|nicht|não|nenhum[a]?|sem)(\\s|$)/i;
  return lines.map((t) => t.replace(/\\s+/g, ' ').trim())
    .filter((t) => t.length >= 6 && t.length <= 90 && re.test(t))
    .slice(0, 3);
}"""


async def _visible_texts(page: Page, within: str) -> list[str]:
    try:
        texts = await page.evaluate(_VISIBLE_TEXTS_JS, within)
    except SessionClosedError:
        raise
    except Exception:
        return []
    return [str(text) for text in texts] if isinstance(texts, list) else []


async def page_mentions(page: Page, pattern: str) -> bool:
    """True when `pattern` occurs anywhere in the visible text. This proves nothing about a list."""
    wanted = re.compile(_without_accents(pattern), re.IGNORECASE)
    return any(wanted.search(" ".join(_sentences(text))) for text in await _visible_texts(page, ""))


async def page_says(page: Page, pattern: str, *, within: str = "") -> bool:
    """`page_states_empty` without the diagnostic note, for use while still waiting."""
    return any(text_states_empty(text, pattern) for text in await _visible_texts(page, within))


async def page_states_empty(page: Page, pattern: str, *, within: str = "") -> bool:
    """True when the page (or a same-origin frame) visibly says, per `pattern`, that it has no documents.

    Use it after a list selector timed out, to tell a portal that says "nothing here" from a page that
    was never read. Any failure to look counts as not stated. `within` limits it to the elements of
    that selector, for a page with several lists.
    `pattern` must name the documents and their absence ("no statements available"); `text_states_empty`
    decides whether the sentence really says only that. When it does not, the run's diagnostics keep up
    to three short "no ..." lines from the page, without digits, so that a wording this pattern does not
    know can be added.
    """
    if await page_says(page, pattern, within=within):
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
