"""Deutsche Bank Germany deterministic Zero-LLM async provider (Angular SPA on meine.deutsche-bank.de).

Implements the public `statement_fetch.api.Provider` contract for any web host
(`--host playwright`, `--host chrome`, `--host chrome-attach`).

Artifacts:
  - Direct hash-route navigation to account and credit-card turnovers (`csv` default; `pdf`, `card_csv`)
  - Postfach PDF retrieval across all 7 document categories (`postbox_kontoauszug` default; other `postbox_*` opt-in or alias `postbox`)
  - Configurable date ranges (`--month`, `--from`/`--to`, `auto_widen`, `skip_existing`)
  - Account/card discovery (`accounts`) and clean logoff.
"""
from __future__ import annotations

import contextlib
import csv
import io
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from ..api import (
    AccountInfo,
    AccountsRequest,
    ArtifactSpec,
    Click,
    DownloadTimeoutError,
    FetchRequest,
    OptionSpec,
    Page,
    ProviderSpec,
    SessionClosedError,
    Stage,
    ValidationResult,
    WebTarget,
    format_artifact_filename,
    is_allowed_post_login_url,
    page_states_empty,
    read_pdf_text,
    resolve_auto_widen as _resolve_auto_widen,
    sha256_file,
    slugify_doc_part,
    subtract_months,
    validate_csv,
    validate_pdf,
)

POSTBOX_KIND_SLUGS: dict[str, str] = {
    "postbox_kontoauszug": "postbox-kontoauszug",
    "postbox_kontoabrechnung": "postbox-kontoabrechnung",
    "postbox_kontostandsmitteilung": "postbox-kontostandsmitteilung",
    "postbox_depot_reports": "postbox-depot-report",
    "postbox_depot_dividends": "postbox-dividend-advice",
    "postbox_tax_documents": "postbox-tax",
    "postbox_notices": "postbox-notice",
}
POSTBOX_ARTIFACTS = tuple(POSTBOX_KIND_SLUGS.keys())
DB_ARTIFACTS = ("csv", "pdf", "card_csv", *POSTBOX_ARTIFACTS)
DEFAULT_DB_ARTIFACTS = (
    "csv",
    "postbox_kontoauszug",
    "postbox_kontoabrechnung",
    "postbox_kontostandsmitteilung",
    "postbox_depot_reports",
    "postbox_tax_documents",
)

_LOGIN_URL = "https://meine.deutsche-bank.de/"

_DB_DISCOVER_ACCOUNTS_EXPR = r"""() => {
  const rows = Array.from(document.querySelectorAll('[data-test="current-account-item"]'));
  const accounts = [];
  for (const item of rows) {
    const listRow = item.querySelector('db-list-row[data-test^="productListRow-"]');
    const rowDt = listRow ? (listRow.getAttribute('data-test') || '') : '';
    const accountHash = rowDt.startsWith('productListRow-') ? rowDt.slice('productListRow-'.length) : '';
    const nameEl = item.querySelector('[data-test="product-name"]');
    const ibanEl = item.querySelector('[data-test="iban"]');
    const balEl = item.querySelector('[data-test="balance"]');
    const productName = (nameEl?.innerText || nameEl?.textContent || '').replace(/\s+/g, ' ').trim();
    const ibanRaw = (ibanEl?.innerText || ibanEl?.textContent || '').replace(/\s+/g, '').toUpperCase();
    const balRaw = (balEl?.innerText || balEl?.textContent || '').replace(/\s+/g, ' ').trim();
    const ccyMatch = balRaw.match(/\b([A-Z]{3})\b/);
    const currency = ccyMatch ? ccyMatch[1] : 'EUR';
    const isZeroBalance = /^(?:[+-]?\s*)?0(?:[.,]00)?\s*[A-Z]{3}$/i.test(balRaw);
    let rel = '';
    if (/^DE\d{20}$/.test(ibanRaw)) {
      rel = ibanRaw.slice(12).replace(/^0+/, '');
      if (rel.length > 9) rel = rel.slice(-9);
    }
    if (!rel && ibanRaw.length >= 6) rel = ibanRaw.slice(-6);
    if (!accountHash) continue;
    accounts.push({ index: accounts.length, accountHash, productName, rel, currency, isZeroBalance });
  }

  const cardRows = Array.from(document.querySelectorAll('[data-test="credit-card-item"]'));
  const cards = [];
  for (const item of cardRows) {
    const listRow = item.querySelector('db-list-row[data-test^="productListRow-"]');
    const rowDt = listRow ? (listRow.getAttribute('data-test') || '') : '';
    const cardHash = rowDt.startsWith('productListRow-') ? rowDt.slice('productListRow-'.length) : '';
    const nameEl = item.querySelector('[data-test="product-name"]');
    const numEl = item.querySelector('[data-test="card-number"], [data-test="iban"], [data-test="account-number"]');
    const balEl = item.querySelector('[data-test="balance"]');
    const productName = (nameEl?.innerText || nameEl?.textContent || '').replace(/\s+/g, ' ').trim() || 'Deutsche Bank Card';
    const numRaw = (numEl?.innerText || numEl?.textContent || item.innerText || '').replace(/\s+/g, ' ').trim();
    const balRaw = (balEl?.innerText || balEl?.textContent || '').replace(/\s+/g, ' ').trim();
    const ccyMatch = balRaw.match(/\b([A-Z]{3})\b/);
    const currency = ccyMatch ? ccyMatch[1] : 'EUR';
    const digitMatches = numRaw.match(/\d{4,10}/g) || [];
    const rel = digitMatches.length ? digitMatches[digitMatches.length - 1] : '';
    if (!cardHash) continue;
    cards.push({ index: cards.length, cardHash, productName, rel, currency });
  }

  return { accounts, cards };
}"""

_EMPTY_POSTBOX_PATTERN = (
    r"\bkeine dokumente (?:vorhanden|gefunden|verfügbar)\b|\bno documents (?:available|found)\b|postfach ist leer"
)

_DB_LIST_POSTBOX_EXPR = r"""() => {
  const els = Array.from(document.querySelectorAll('cirrus-file-row'));
  const out = [];
  for (let i = 0; i < els.length; i++) {
    const row = els[i];
    const nameEl = row.querySelector('[data-test="name"]');
    const dateEl = row.querySelector('[data-test="date"], [data-test="creationDate"]');
    const acctEl = row.querySelector('[data-test="account"], [data-test="accountNumber"], [data-test="iban"]');
    const catEl = row.querySelector('[data-test="category"]');
    const fullText = (row.innerText || row.textContent || '').replace(/\s+/g, ' ').trim();
    const name = (nameEl?.innerText || nameEl?.textContent || '').replace(/\s+/g, ' ').trim();
    let dateText = (dateEl?.innerText || dateEl?.textContent || '').replace(/\s+/g, ' ').trim();
    if (!dateText) {
      const dm = fullText.match(/\b(\d{2}\.\d{2}\.20\d{2}|20\d{2}-\d{2}-\d{2})\b/);
      if (dm) dateText = dm[1];
    }
    let accountText = (acctEl?.innerText || acctEl?.textContent || '').replace(/\s+/g, ' ').trim();
    if (!accountText) {
      const am = fullText.match(/\b(\d{3}\s+\d{5,10}\s+\d{2}(?:\s+[A-Z]{3})?)\b/);
      if (am) accountText = am[1];
    }
    const category = (catEl?.innerText || catEl?.textContent || '').replace(/\s+/g, ' ').trim();
    let rel = '';
    const branchMatch = accountText.match(/\b\d{3}\s+(\d{5,8})\s+(\d{2})\b/);
    if (branchMatch) {
      rel = (branchMatch[1].replace(/^0+/, '') || branchMatch[1]) + branchMatch[2];
    } else {
      const ibanClean = accountText.replace(/\s+/g, '').toUpperCase();
      if (/^DE\d{20}$/.test(ibanClean)) {
        rel = ibanClean.slice(12).replace(/^0+/, '');
        if (rel.length > 9) rel = rel.slice(-9);
      } else {
        const relMatch = accountText.match(/\b(\d{5,10})\b/);
        if (relMatch) rel = relMatch[1];
      }
    }
    out.push({ index: i, name, date: dateText, account: accountText, category, rel });
  }
  return out;
}"""

_DB_EXPAND_POSTBOX_EXPR = r"""() => {
  const isVisible = (el) => Boolean(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const isEnabled = (el) => {
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    const inner = el.tagName.toLowerCase() === 'button' ? el : el.querySelector('button');
    if (inner && (inner.disabled || inner.getAttribute('aria-disabled') === 'true')) return false;
    return true;
  };
  const clickTarget = (el) => {
    const target = el.tagName.toLowerCase() === 'button' ? el : (el.querySelector('button') || el);
    if (typeof target.scrollIntoView === 'function') {
      target.scrollIntoView({ block: 'center' });
    }
    target.click();
    return true;
  };
  const exactLoadMore = document.querySelector('[data-test="load-more"] button, [data-test="load-more"]');
  if (exactLoadMore && isVisible(exactLoadMore) && isEnabled(exactLoadMore)) {
    return clickTarget(exactLoadMore);
  }
  const loadMore = Array.from(
    document.querySelectorAll(
      'button, a, db-button, [data-test*="load-more" i], [data-test*="loadMore" i], [data-test*="show-more" i], [data-test*="showMore" i]'
    )
  ).find((el) => {
    if (!isVisible(el) || !isEnabled(el)) return false;
    const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    const dt = el.getAttribute('data-test') || '';
    return /mehr\s+(?:laden|anzeigen)|weitere|load\s+more|show\s+more/i.test(txt) || /load[-_]?more|show[-_]?more/i.test(dt);
  });
  if (loadMore) {
    return clickTarget(loadMore);
  }
  const rows = document.querySelectorAll('cirrus-file-row');
  if (rows.length > 0) {
    const last = rows[rows.length - 1];
    if (last && typeof last.scrollIntoView === 'function') {
      last.scrollIntoView({ block: 'end' });
    }
    let parent = last.parentElement;
    while (parent && parent !== document.body) {
      if (parent.scrollHeight > parent.clientHeight + 4) {
        parent.scrollTop = parent.scrollHeight;
      }
      parent = parent.parentElement;
    }
  }
  if (document.body) {
    window.scrollTo(0, document.body.scrollHeight);
  }
  return false;
}"""

_DB_POSTBOX_ROW_COUNT_EXPR = "() => document.querySelectorAll('cirrus-file-row').length"

_DB_DISPATCH_DATE_EVENTS_EXPR = r"""() => {
  for (const sel of ['[data-test="dateRangeStart"] input', '[data-test="dateRangeEnd"] input']) {
    const el = document.querySelector(sel);
    if (!el) continue;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
  }
}"""


def _classify_postbox_row(name: str, category: str = "") -> str:
    low = (name or "").strip().lower()
    cat = (category or "").strip().lower()
    if any(
        k in cat or k in low
        for k in ("steuerdokument", "erträgnisaufstellung", "ertraegnisaufstellung", "steuerbescheinigung", "steuer")
    ):
        return "postbox_tax_documents"
    if any(k in low for k in ("dividenden", "hauptversammlung", "ertragsgutschrift", "dividend")):
        return "postbox_depot_dividends"
    if any(
        k in low
        for k in (
            "jahresdepotauszug",
            "depotauszug",
            "berichte zu ihren depot",
            "depotbericht",
            "wertpapierabrechnung",
            "kundenreporting",
            "effekten",
        )
    ) or (
        "depot" in cat and "mitteilung" not in low and "postversandadresse" not in low
    ):
        return "postbox_depot_reports"
    if any(k in low for k in ("kontostandsmitteilung", "saldenbestätigung", "saldenbestaetigung")):
        return "postbox_kontostandsmitteilung"
    if "kontoabrechnung" in low or "rechnungsabschluss" in low:
        return "postbox_kontoabrechnung"
    if "kontoauszug" in low and "anlage zum kontoauszug" not in low:
        return "postbox_kontoauszug"
    return "postbox_notices"


def _parse_postbox_date(raw: str) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    m_iso = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None
    m_de = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b", text)
    if m_de:
        try:
            return date(int(m_de.group(3)), int(m_de.group(2)), int(m_de.group(1)))
        except ValueError:
            return None
    return None


def _extract_postbox_rel(account_text: str, explicit_rel: str = "") -> str:
    raw = (account_text or "").strip()
    iban_clean = re.sub(r"\s+", "", raw).upper()
    if re.fullmatch(r"DE\d{20}", iban_clean):
        rel = iban_clean[12:].lstrip("0")
        return rel[-9:] if len(rel) > 9 else rel
    m_branch = re.search(r"\b\d{3}\s+(\d{5,8})\s+(\d{2})\b", raw)
    if m_branch:
        base = m_branch.group(1).lstrip("0") or m_branch.group(1)
        return f"{base}{m_branch.group(2)}"
    rel_clean = re.sub(r"[^0-9]+", "", (explicit_rel or "").strip())
    if len(rel_clean) >= 4:
        return rel_clean
    m_num = re.search(r"\b(\d{5,10})\b", raw)
    if m_num:
        return m_num.group(1)
    return ""


def _db_rel_matches_token(rel: str, tok: str) -> bool:
    """Match a DB `rel` (which may include a 2-digit Unterkonto suffix) against an `--accounts` token."""
    r = (rel or "").strip().lower()
    t = (tok or "").strip().lower()
    if not r or not t:
        return False
    if t == r:
        return True
    if len(t) >= 4 and r.endswith(t):
        return True
    # Preserve `--accounts <7-digit-stammnummer>` compatibility when `rel` includes 2-digit Unterkonto.
    if len(t) >= 4 and len(r) >= 6:
        base = r[:-2]
        if t == base or base.endswith(t):
            return True
    return False


def _turnover_floor(end_date: date) -> date:
    """Earliest start the turnover export accepts."""
    return end_date - timedelta(days=180)


def _normalize_account_tokens(accounts_filter: tuple[str, ...] | list[str] | str) -> list[str]:
    if isinstance(accounts_filter, str):
        return [t.strip().lower() for t in accounts_filter.split(",") if t.strip()]
    return [str(t).strip().lower() for t in accounts_filter if str(t).strip()]


def _select_db_accounts(
    accounts: list[dict[str, object]],
    accounts_filter: tuple[str, ...] | list[str] | str,
) -> list[dict[str, object]]:
    tokens = _normalize_account_tokens(accounts_filter)
    if not tokens or tokens == ["all"] or tokens == ["default"]:
        primary = [
            a
            for a in accounts
            if "depot" not in str(a.get("productName") or "").lower() or not bool(a.get("isZeroBalance"))
        ]
        return primary or list(accounts)
    if any(t in ("all-accounts", "*") for t in tokens):
        return list(accounts)
    selected: list[dict[str, object]] = []
    for acct in accounts:
        name_slug = slugify_doc_part(str(acct.get("productName") or ""))
        rel = str(acct.get("rel") or "").lower()
        ccy = str(acct.get("currency") or "").lower()
        if any(tok == ccy or _db_rel_matches_token(rel, tok) or tok in name_slug for tok in tokens):
            selected.append(acct)
    return selected


def _strip_download_decorators(filename: str) -> str:
    name = Path(filename or "").name.strip()
    name = re.sub(r"^\d+[-_](?=[A-Za-z])", "", name)
    name = re.sub(r"(?:\s*\(\d+\))+(?=\.[^.]+$)", "", name)
    return name


def _normalize_db_rel(raw: str) -> str:
    digits = re.sub(r"\D+", "", str(raw or "").strip())
    if not digits:
        return ""
    return digits.lstrip("0") or "0"


def _extract_rel_from_db_filename(filename: str) -> str:
    clean = _strip_download_decorators(filename)
    m = re.search(r"Kontoumsaetze_\d+_(\d{5,10})_(\d{2})(?:_|\.)", clean, re.IGNORECASE)
    if m:
        base = m.group(1).lstrip("0") or "0"
        return f"{base}{m.group(2)}"
    m_fb = re.search(r"Kontoumsaetze_\d+_(\d{5,10})(?:_|\.)", clean, re.IGNORECASE)
    return _normalize_db_rel(m_fb.group(1)) if m_fb else ""


def _extract_rels_from_db_csv_bytes(raw_bytes: bytes) -> set[str]:
    """Read only the labeled account row. Transaction IBANs belong to counterparties."""
    text = raw_bytes[:8192].decode("utf-8-sig", errors="replace")
    rows = csv.reader(text.splitlines()[:12], delimiter=";")
    found: set[str] = set()
    for row in rows:
        labels = [field.strip().lower() for field in row]
        if "filial-/kontonummer" not in labels and not ("konto" in labels and "iban" in labels):
            continue
        for label, value in zip(labels, next(rows, []), strict=False):
            if label == "iban" and re.fullmatch(r"DE\d{20}", re.sub(r"\s+", "", value).upper()):
                found.add(_extract_postbox_rel(value))
            if label == "filial-/kontonummer":
                branch = re.fullmatch(r"\d{3}\s+(\d{5,10})\s+(\d{2})", value.strip())
                if branch:
                    found.add(_normalize_db_rel(branch[1] + branch[2]))
        break
    return found


_PDF_HEADER_MAX_LINES = 45
_PDF_HEADER_MAX_CHARS = 3000
_DB_PDF_BODY_STOP_RE = re.compile(
    r"(?i)\b(?:buchungstag|booking\s+date|wertstellung|beg[uü]nstigter|auftraggeber|verwendungszweck|"
    r"umsatzdetails|transaktionsdetails|umsatzliste)\b"
)
_DB_PDF_COUNTERPARTY_LINE_RE = re.compile(
    r"(?i)\b(?:beg[uü]nstigter|auftraggeber|empf[aä]nger|zahlungsempf[aä]nger|zahlungspflichtiger|"
    r"gegenkonto|counterparty|beneficiary|remitter|recipient)\b"
)
_DB_PDF_IBAN_LABEL_RE = re.compile(r"(?i)(?:^|\b)iban\b\s*[:#-]?\s*(.*)$")
_DB_PDF_IBAN_VAL_RE = re.compile(r"\bDE\d{2}(?:[\s-]*\d{4}){4}[\s-]*\d{2}\b", re.IGNORECASE)
_DB_PDF_ACCT_LABEL_RE = re.compile(
    r"(?i)(?:^|\b)(?:filial-/kontonummer|kontonummer|konto-?nr\.?|depotnummer|depot-?nr\.?|konto)\b\s*[:#-]?\s*(.*)$"
)
_DB_PDF_BRANCH_ACCT_RE = re.compile(r"\b\d{3}[\s/]+(\d{5,10})[\s/]+(\d{2})\b")
_DB_PDF_DATE_TOKEN_PAT = r"(?:\d{1,2}\.\d{1,2}\.20\d{2}|20\d{2}-\d{2}-\d{2})"
_DB_PDF_DATE_RANGE_VAL_RE = re.compile(
    rf"(?i)\b({_DB_PDF_DATE_TOKEN_PAT})\s*(?:-|–|—|bis(?:\s+zum)?|to)\s*({_DB_PDF_DATE_TOKEN_PAT})\b"
)
_DB_PDF_DATE_LABEL_RE = re.compile(
    r"(?i)(?:^|\b)(?:datum|erstellt\s+am|ausstellungsdatum|rechnungsdatum|"
    r"(?:kontoauszug|kontoabrechnung|kontostandsmitteilung|jahresdepotauszug)\s+(?:nr\.?\s*\S+\s+)?(?:vom|zum)|"
    r"stichtag|stand)\b\s*[:#-]?\s*(.*)$"
)
_DB_PDF_RANGE_LABEL_RE = re.compile(
    r"(?i)(?:^|\b)(?:abrechnungszeitraum|zeitraum|period|ums[aä]tze\s+vom)\b\s*[:#-]?\s*(.*)$"
)


def _extract_db_pdf_header_facts(
    path: Path,
) -> tuple[Literal["ok", "unreadable"], set[str], set[date], set[tuple[date, date]]]:
    """Bounded first-page header extraction for Deutsche Bank PDFs (ignores transaction body & counterparties)."""
    pages = read_pdf_text(path, max_pages=1)
    if not pages or not (pages[0] or "").strip():
        return "unreadable", set(), set(), set()

    header_lines: list[str] = []
    for raw_ln in pages[0][:_PDF_HEADER_MAX_CHARS].splitlines()[:_PDF_HEADER_MAX_LINES]:
        ln = raw_ln.strip()
        if not ln:
            continue
        if _DB_PDF_BODY_STOP_RE.search(ln) or _DB_PDF_COUNTERPARTY_LINE_RE.search(ln):
            break
        header_lines.append(ln)

    rels: set[str] = set()
    dates: set[date] = set()
    ranges: set[tuple[date, date]] = set()
    for idx, ln in enumerate(header_lines):
        nxt = header_lines[idx + 1] if idx + 1 < len(header_lines) else ""
        m_iban = _DB_PDF_IBAN_LABEL_RE.search(ln)
        if m_iban:
            tail = m_iban.group(1).strip() or nxt
            for m_val in _DB_PDF_IBAN_VAL_RE.finditer(tail):
                rel = _normalize_db_rel(_extract_postbox_rel(m_val.group(0)))
                if rel:
                    rels.add(rel)
        m_acct = _DB_PDF_ACCT_LABEL_RE.search(ln)
        if m_acct:
            tail = m_acct.group(1).strip() or nxt
            for m_br in _DB_PDF_BRANCH_ACCT_RE.finditer(tail):
                rel = _normalize_db_rel(m_br.group(1) + m_br.group(2))
                if rel:
                    rels.add(rel)
        m_rng = _DB_PDF_RANGE_LABEL_RE.search(ln)
        if m_rng:
            raw_tail = m_rng.group(1).strip()
            range_probe = f"{raw_tail} {nxt}".strip() if raw_tail else nxt
            m_val_rng = _DB_PDF_DATE_RANGE_VAL_RE.match(range_probe)
            if m_val_rng:
                sd = _parse_postbox_date(m_val_rng.group(1))
                ed = _parse_postbox_date(m_val_rng.group(2))
                if sd is not None and ed is not None and sd <= ed:
                    ranges.add((sd, ed))
            continue
        m_dt = _DB_PDF_DATE_LABEL_RE.search(ln)
        if m_dt:
            raw_tail = m_dt.group(1).strip()
            range_probe = f"{raw_tail} {nxt}".strip() if raw_tail else nxt
            m_val_rng = _DB_PDF_DATE_RANGE_VAL_RE.match(range_probe)
            if m_val_rng:
                sd = _parse_postbox_date(m_val_rng.group(1))
                ed = _parse_postbox_date(m_val_rng.group(2))
                if sd is not None and ed is not None and sd <= ed:
                    ranges.add((sd, ed))
                continue
            tail = raw_tail or nxt
            dt = _parse_postbox_date(tail)
            if dt is not None:
                dates.add(dt)
    return "ok", rels, dates, ranges


def _check_db_pdf_identity(
    stage: Stage,
    path: Path,
    *,
    artifact_id: str,
    expected_rel: str = "",
    expected_date: date | None = None,
    expected_range: tuple[date, date] | None = None,
) -> bool:
    """Reject only positive first-page header contradictions; note uncertainty without rejecting."""
    status, rels, dates, ranges = _extract_db_pdf_header_facts(path)
    if status == "unreadable":
        stage.note("pdf_identity", f"artifact={artifact_id} status=unreadable")
        return True

    exp_rel = _normalize_db_rel(expected_rel)
    if exp_rel and len(rels) == 1 and next(iter(rels)) != exp_rel:
        return False
    if expected_date is not None and len(dates) == 1 and next(iter(dates)) != expected_date:
        return False
    if expected_range is not None and len(ranges) == 1:
        hdr_start, hdr_end = next(iter(ranges))
        exp_start, exp_end = expected_range
        if hdr_start < exp_start or hdr_end > exp_end:
            return False

    if (
        (exp_rel and len(rels) > 1)
        or (expected_date is not None and len(dates) > 1)
        or (expected_range is not None and len(ranges) > 1)
    ):
        stage.note("pdf_identity", f"artifact={artifact_id} status=ambiguous")
    elif (
        (exp_rel and not rels)
        or (expected_date is not None and not dates)
        or (expected_range is not None and not ranges)
    ):
        stage.note("pdf_identity", f"artifact={artifact_id} status=unverified")
    return True


def _db_rel_fact(rel: str) -> dict[str, str]:
    digits = re.sub(r"\D+", "", str(rel or "").strip())
    if 4 <= len(digits) <= 6:
        return {"mask": digits}
    if len(digits) > 6:
        return {"account_ref": digits}
    return {}


def _extract_postbox_currency(account_text: str) -> str:
    raw = (account_text or "").strip().upper()
    m = re.search(r"(?:^|\s)([A-Z]{3})\s*$", raw)
    return m.group(1) if m else ""


def _db_account_kind(product_name: str, rel: str = "") -> str:
    p_low = (product_name or "").strip().lower()
    if "depot" in p_low:
        return "depot"
    if "spar" in p_low:
        return "savings"
    if "card" in p_low or "karte" in p_low:
        return "card"
    if rel.endswith("01"):
        return "depot"
    if rel.endswith("00"):
        return "current"
    return "current"


def _db_postbox_scope_and_product(
    art_id: str,
    *,
    rel: str = "",
    currency: str = "",
) -> tuple[Literal["account", "one"], str]:
    if art_id in ("postbox_tax_documents", "postbox_notices"):
        return "account", ""
    if art_id in ("postbox_depot_dividends", "postbox_depot_reports"):
        return ("one", "depot") if currency else ("account", "depot")
    if rel.endswith("01"):
        return "one", "depot"
    if rel.endswith("00"):
        return "one", "current"
    return "one", ""


def _stage_postbox_download(
    stage: Stage,
    dl: Path,
    *,
    artifact_id: str,
    row_kind_slug: str,
    doc_date_iso: str,
    row_rel: str,
    row_ccy: str,
    pb_scope: Literal["account", "one"],
    pb_meta: dict[str, str],
    is_multi_same_day: bool,
    skip_existing: bool,
    used_names: set[str],
    staged_digests: set[str],
) -> Literal["staged", "duplicate", "conflict"]:
    """Stage a downloaded Postfach PDF without blind filename reuse or overwriting originals."""
    dl_sha256 = sha256_file(dl)
    if dl_sha256 in staged_digests:
        dl.unlink(missing_ok=True)
        return "duplicate"

    base_name = format_artifact_filename("deutsche-bank", row_kind_slug, doc_date_iso, "pdf", rel=row_rel)

    def _try_reuse_verified(cand_name: str) -> Literal["reused", "different", "missing", "conflict"]:
        raw_dest = stage.root / cand_name
        if raw_dest.is_symlink():
            return "conflict"
        if not raw_dest.exists():
            return "missing"
        if not raw_dest.is_file():
            return "conflict"
        if sha256_file(raw_dest) != dl_sha256:
            return "different"
        if not skip_existing:
            return "conflict"
        reused = stage.reuse_existing(
            cand_name,
            artifact_id=artifact_id,
            kind=row_kind_slug,
            period=doc_date_iso,
            currency=row_ccy,
            scope=pb_scope,
            meta=pb_meta,
            expected_sha256=dl_sha256,
        )
        if reused is None:
            return "conflict"
        dl.unlink(missing_ok=True)
        used_names.add(cand_name)
        staged_digests.add(dl_sha256)
        return "reused"

    base_state = _try_reuse_verified(base_name)
    if base_state == "reused":
        return "staged"
    if base_state == "conflict":
        dl.unlink(missing_ok=True)
        return "conflict"
    if not is_multi_same_day and base_state == "missing" and base_name not in used_names:
        stage.add(
            dl,
            artifact_id=artifact_id,
            kind=row_kind_slug,
            period=doc_date_iso,
            filename=base_name,
            currency=row_ccy,
            scope=pb_scope,
            reuse_on_collision=False,
            meta=pb_meta,
        )
        used_names.add(base_name)
        staged_digests.add(dl_sha256)
        return "staged"

    for prefix_len in (8, 16, 64):
        alt_name = format_artifact_filename(
            "deutsche-bank",
            f"{row_kind_slug}-{dl_sha256[:prefix_len]}",
            doc_date_iso,
            "pdf",
            rel=row_rel,
        )
        if alt_name in used_names:
            continue
        alt_state = _try_reuse_verified(alt_name)
        if alt_state == "reused":
            return "staged"
        if alt_state == "missing":
            stage.add(
                dl,
                artifact_id=artifact_id,
                kind=row_kind_slug,
                period=doc_date_iso,
                filename=alt_name,
                currency=row_ccy,
                scope=pb_scope,
                reuse_on_collision=False,
                meta=pb_meta,
            )
            used_names.add(alt_name)
            staged_digests.add(dl_sha256)
            return "staged"
        if alt_state == "conflict":
            dl.unlink(missing_ok=True)
            return "conflict"

    dl.unlink(missing_ok=True)
    return "conflict"


def _format_db_filename(
    *,
    rel: str,
    product_name: str,
    currency: str,
    start_date: date,
    end_date: date,
    ext: str,
) -> str:
    kind = slugify_doc_part(product_name or "aktivkonto")
    ccy = (currency or "eur").strip().lower()
    rel_part = f"{rel}-" if rel else ""
    return f"deutsche-bank-de-{rel_part}{kind}-{ccy}_{start_date.isoformat()}_to_{end_date.isoformat()}.{ext}"


_DE_DATE_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})$")


def _parse_de_date(raw: str) -> date | None:
    m = _DE_DATE_RE.match((raw or "").strip())
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def inspect_deutsche_bank_csv(raw_bytes: bytes, filename: str) -> ValidationResult | None:
    """Validate and summarize a Deutsche Bank Germany `;`-delimited turnover CSV."""
    text = ""
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return None
    lines = text.splitlines()
    header_idx = -1
    for i, ln in enumerate(lines):
        low = ln.strip().lower()
        if low.startswith("buchungstag;wert;") or low.startswith("booking date;value date;"):
            header_idx = i
            break
    if header_idx < 0:
        return None

    currency = "EUR"
    for ln in lines[:header_idx]:
        cols = [c.strip() for c in ln.split(";")]
        if len(cols) >= 4 and cols[0].lower() in ("aktivkonto", "maxblue depotkonto") and re.fullmatch(r"[A-Z]{3}", cols[3]):
            currency = cols[3]
        if len(cols) >= 6 and cols[0].lower().startswith("letzter kontostand") and re.fullmatch(r"[A-Z]{3}", cols[5]):
            currency = cols[5]

    tx_dates: list[date] = []
    reader = csv.reader(io.StringIO("\n".join(lines[header_idx + 1 :])), delimiter=";")
    for row in reader:
        if not row or not any(c.strip() for c in row):
            continue
        first = row[0].strip()
        if first.lower().startswith(("kontostand", "account balance")):
            if len(row) >= 6 and re.fullmatch(r"[A-Z]{3}", row[5].strip()):
                currency = row[5].strip()
            break
        dt = _parse_de_date(first)
        if dt is None:
            continue
        tx_dates.append(dt)
        if len(row) >= 18 and re.fullmatch(r"[A-Z]{3}", row[17].strip()):
            currency = row[17].strip()

    return ValidationResult(
        valid=True,
        kind="deutsche-bank-csv",
        rows=len(tx_dates),
        date_from=min(tx_dates).isoformat() if tx_dates else "",
        date_to=max(tx_dates).isoformat() if tx_dates else "",
        currency=currency,
    )


def _validate_db_csv(path: Path) -> ValidationResult:
    """Validate Deutsche Bank CSVs (which start with a preamble line like `Umsätze` before the `;` header)."""
    insp = inspect_deutsche_bank_csv(path.read_bytes(), path.name)
    if insp is not None:
        return insp
    return validate_csv(path)


class DeutscheBankProvider:
    """Async `Provider` for Deutsche Bank Germany turnovers (CSV/PDF), card CSVs, and Postfach PDFs."""

    spec = ProviderSpec(
        id="deutsche-bank",
        display_name="Deutsche Bank DE (meine.deutsche-bank.de)",
        target=WebTarget(
            login_url=_LOGIN_URL,
            allowed_hosts=("meine.deutsche-bank.de",),
        ),
        artifacts=(
            ArtifactSpec(
                id="csv",
                default=True,
                description="Account turnovers CSV (Umsätze)",
                validator=_validate_db_csv,
                aliases=("csvs", "umsaetze", "umsätze", "transactions"),
                period_mode="range",
                cadence="monthly",
                category="data_export",
                format="csv",
                max_lookback_days=180,
                content_addressed=False,
            ),
            ArtifactSpec(
                id="pdf",
                default=False,
                description="Account turnovers PDF (Umsätze PDF)",
                validator=validate_pdf,
                aliases=("pdfs", "kontoauszug", "statement", "estatement"),
                period_mode="range",
                cadence="monthly",
                category="data_export",
                format="pdf",
                max_lookback_days=180,
                content_addressed=False,
            ),
            ArtifactSpec(
                id="card_csv",
                default=False,
                description="Credit/virtual card turnovers CSV (Kartenumsätze)",
                validator=_validate_db_csv,
                aliases=("cards", "card", "card-csv"),
                period_mode="range",
                cadence="monthly",
                category="data_export",
                format="csv",
                max_lookback_days=180,
                content_addressed=False,
            ),
            ArtifactSpec(
                id="postbox_kontoauszug",
                default=True,
                description="Postfach monthly statement PDF (Kontoauszug)",
                validator=validate_pdf,
                aliases=("postbox", "postbox-kontoauszug"),
                period_mode="listing",
                cadence="monthly",
                category="statement",
                format="pdf",
            ),
            ArtifactSpec(
                id="postbox_kontoabrechnung",
                default=True,
                description="Postfach quarterly settlement PDF (Kontoabrechnung)",
                validator=validate_pdf,
                aliases=("postbox", "postbox-kontoabrechnung"),
                period_mode="listing",
                cadence="quarterly",
                category="statement",
                format="pdf",
            ),
            ArtifactSpec(
                id="postbox_kontostandsmitteilung",
                default=True,
                description="Postfach year-end balance notice PDF (Kontostandsmitteilung)",
                validator=validate_pdf,
                aliases=("postbox", "postbox-kontostandsmitteilung"),
                period_mode="listing",
                cadence="annual",
                category="statement",
                format="pdf",
            ),
            ArtifactSpec(
                id="postbox_depot_reports",
                default=True,
                description="Postfach depot reports PDF (Jahresdepotauszug / Berichte)",
                validator=validate_pdf,
                aliases=("postbox", "postbox-depot-reports"),
                period_mode="listing",
                cadence="annual",
                category="holdings",
                format="pdf",
                archive=True,
            ),
            ArtifactSpec(
                id="postbox_depot_dividends",
                default=False,
                description="Postfach dividend & corporate action advices PDF",
                validator=validate_pdf,
                aliases=("postbox", "postbox-depot-dividends"),
                period_mode="listing",
                cadence="on_demand",
                category="advice",
                format="pdf",
                archive=True,
            ),
            ArtifactSpec(
                id="postbox_tax_documents",
                default=True,
                description="Postfach annual tax certificates PDF (Erträgnisaufstellung)",
                validator=validate_pdf,
                aliases=("postbox", "tax", "postbox-tax-documents"),
                period_mode="listing",
                cadence="annual",
                category="tax",
                format="pdf",
            ),
            ArtifactSpec(
                id="postbox_notices",
                default=False,
                description="Postfach general notices & attachments PDF",
                validator=validate_pdf,
                aliases=("postbox", "postbox-notices"),
                period_mode="listing",
                cadence="on_demand",
                category="other",
                format="pdf",
                archive=True,
            ),
        ),
        options=(
            OptionSpec(
                name="auto_widen",
                type="str",
                default="auto",
                choices=("auto", "true", "false"),
                help="Auto-widen quiet accounts (-3/-6/-12m) and postbox lookup (auto=enabled for --month).",
            ),
        ),
        supports_accounts=True,
    )

    def is_post_login_url(self, url: str) -> bool:
        return is_allowed_post_login_url(
            url,
            allowed_hosts=("meine.deutsche-bank.de",),
            exclude_substrings=("/login", "/logout"),
            require_fragment=True,
        )

    async def is_logged_in(self, page: Page) -> bool:
        url = await page.url()
        if not is_allowed_post_login_url(url, allowed_hosts=("meine.deutsche-bank.de",)):
            return False
        cur_hash = str(await page.evaluate("() => location.hash || ''") or "")
        if "/login" in cur_hash or "/logout" in cur_hash:
            return False
        return (await page.locator('[data-test="metaNavBarMenuLogout"]').count()) > 0

    async def _dismiss_modal(self, page: Page, selector: str = '[data-test="modalCloseButton"]') -> None:
        btn = page.locator(selector).first()
        if await btn.count() > 0:
            try:
                await btn.click(timeout_ms=3_000, force=True)
                await page.sleep(0.15)
            except SessionClosedError:
                raise
            except Exception:
                pass

    async def _discover_accounts(self, page: Page) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        cur_hash = str(await page.evaluate("() => location.hash || ''") or "")
        if not cur_hash.startswith("#/banking/financial-overview") or "/turnovers/" in cur_hash:
            await page.evaluate("() => { location.hash = '#/banking/financial-overview'; }")
        with contextlib.suppress(Exception):
            await page.wait_for_selector(
                '[data-test="current-account-item"], [data-test="credit-card-item"]',
                timeout_ms=15_000,
            )
        await page.sleep(0.2)
        discovered = await page.evaluate(_DB_DISCOVER_ACCOUNTS_EXPR, timeout_s=30.0)
        if not isinstance(discovered, dict):
            return [], []
        accounts = [a for a in (discovered.get("accounts") or []) if isinstance(a, dict)]
        cards = [c for c in (discovered.get("cards") or []) if isinstance(c, dict)]
        return accounts, cards

    async def accounts(self, page: Page, req: AccountsRequest) -> list[AccountInfo]:
        accounts_raw, cards_raw = await self._discover_accounts(page)
        out: list[AccountInfo] = []
        for acct in accounts_raw:
            rel = str(acct.get("rel") or "")
            acct_hash = str(acct.get("accountHash") or "")
            out.append(
                AccountInfo(
                    id=rel or acct_hash,
                    label=str(acct.get("productName") or "AktivKonto"),
                    kind="current",
                    currency=str(acct.get("currency") or "EUR").upper(),
                    extra={
                        "rel": rel,
                        "account_hash": acct_hash,
                        "is_zero_balance": bool(acct.get("isZeroBalance")),
                    },
                )
            )
        for card in cards_raw:
            rel = str(card.get("rel") or "")
            card_hash = str(card.get("cardHash") or "")
            out.append(
                AccountInfo(
                    id=rel or card_hash,
                    label=str(card.get("productName") or "Deutsche Bank Card"),
                    kind="credit-card",
                    currency=str(card.get("currency") or "EUR").upper(),
                    extra={
                        "rel": rel,
                        "card_hash": card_hash,
                    },
                )
            )
        return out

    async def _export_turnovers_for_item(
        self,
        page: Page,
        stage: Stage,
        *,
        item_hash: str,
        product_name: str,
        currency: str,
        rel: str,
        artifact_id: str,
        export_kind: str,
        start_date: date,
        end_date: date,
        offsets: tuple[int, ...],
        use_card_naming: bool,
        skip_existing: bool,
        used_names: set[str],
    ) -> None:
        if not use_card_naming:
            rel = _normalize_db_rel(rel)
        ext = "csv" if export_kind == "csv" else "pdf"
        export_dt = "csv-export" if export_kind == "csv" else "pdf-export"
        kind_slug = "card-turnovers" if use_card_naming else slugify_doc_part(f"{product_name}-{currency}")
        staged_ok = False

        min_turnover_start = _turnover_floor(end_date)
        seen_starts: set[date] = set()
        effective_steps: list[tuple[int, date]] = []
        for months_back in offsets:
            cur_start = subtract_months(start_date, months_back) if months_back else start_date
            if cur_start < min_turnover_start:
                cur_start = min_turnover_start
            if cur_start in seen_starts:
                continue
            seen_starts.add(cur_start)
            effective_steps.append((months_back, cur_start))

        for step_idx, (_months_back, cur_start) in enumerate(effective_steps):
            period_str = f"{cur_start.isoformat()}_to_{end_date.isoformat()}"
            expected_name = (
                format_artifact_filename("deutsche-bank", kind_slug, period_str, ext, rel=rel)
                if use_card_naming
                else _format_db_filename(
                    rel=rel,
                    product_name=product_name,
                    currency=currency,
                    start_date=cur_start,
                    end_date=end_date,
                    ext=ext,
                )
            )
            item_product = "card" if use_card_naming else _db_account_kind(product_name, rel)

            def _validate_reused_turnover_pdf(
                path: Path,
                *,
                _rel: str = rel,
                _start: date = cur_start,
                _end: date = end_date,
            ) -> ValidationResult:
                if not _check_db_pdf_identity(
                    stage,
                    path,
                    artifact_id=artifact_id,
                    expected_rel=_rel,
                    expected_range=(_start, _end),
                ):
                    return ValidationResult(valid=False, kind="pdf", error="pdf_identity_mismatch")
                return ValidationResult(valid=True, kind="pdf")

            if skip_existing and rel and expected_name not in used_names and stage._reuse_from_manifest(
                expected_name,
                artifact_id=artifact_id,
                kind=kind_slug,
                period=period_str,
                currency=currency,
                validator=_validate_db_csv if export_kind == "csv" else _validate_reused_turnover_pdf,
                scope="one",
                meta={"rel": rel, "scope": "one", "product": item_product, **_db_rel_fact(rel)},
            ) is not None:
                used_names.add(expected_name)
                staged_ok = True
                break

            await self._dismiss_modal(page)
            target_hash = (
                f"#/banking/financial-overview/turnovers/{item_hash}"
                f"?date_start={cur_start.isoformat()}&date_end={end_date.isoformat()}"
            )
            cur_hash = str(await page.evaluate("() => location.hash || ''") or "")
            if f"/turnovers/{item_hash}" not in cur_hash:
                await page.evaluate("(h) => { location.hash = h; }", target_hash)

            await page.wait_for_selector('[data-test="pageHeaderActionMenu"] button', timeout_ms=15_000)
            await page.sleep(0.2)
            await page.locator('[data-test="pageHeaderActionMenu"] button').first().click()
            await page.wait_for_selector(f'[data-test="{export_dt}"]', timeout_ms=8_000)
            await page.locator(f'[data-test="{export_dt}"]').first().click()

            await page.wait_for_selector('[data-test="dateRangeStart"] input', timeout_ms=10_000)
            start_input = page.locator('[data-test="dateRangeStart"] input').first()
            end_input = page.locator('[data-test="dateRangeEnd"] input').first()
            await start_input.click()
            await start_input.fill(cur_start.strftime("%d.%m.%Y"))
            await end_input.click()
            await end_input.fill(end_date.strftime("%d.%m.%Y"))
            await page.evaluate(_DB_DISPATCH_DATE_EVENTS_EXPR)
            await page.keyboard.press("Tab")
            await page.sleep(0.15)

            ok_sel = '[data-test="okButton"] button:not([disabled])'
            await page.wait_for_selector(ok_sel, timeout_ms=8_000)
            try:
                dl = await page.download(Click(ok_sel, timeout_ms=8_000), suffixes=(f".{ext}",), timeout_s=45.0)
            except DownloadTimeoutError:
                continue

            extracted_fn_rel = _extract_rel_from_db_filename(dl.name)
            if not use_card_naming and rel:
                detected_rels: set[str] = set()
                if extracted_fn_rel:
                    detected_rels.add(_normalize_db_rel(extracted_fn_rel))
                if export_kind == "csv":
                    detected_rels.update(_extract_rels_from_db_csv_bytes(dl.read_bytes()))
                detected_rels.discard("")
                if any(d_rel != rel for d_rel in detected_rels):
                    stage.skip(artifact_id, "downloaded_account_mismatch", exhausted=False)
                    stage.error("Turnover account does not match selection", artifact_id=artifact_id)
                    return

            if export_kind == "pdf" and not _check_db_pdf_identity(
                stage,
                dl,
                artifact_id=artifact_id,
                expected_rel=rel,
                expected_range=(cur_start, end_date),
            ):
                dl.unlink(missing_ok=True)
                stage.skip(artifact_id, "pdf_identity_mismatch", exhausted=False)
                stage.error("Turnover PDF identity does not match selection", artifact_id=artifact_id)
                return

            dl_rel = extracted_fn_rel or rel
            dest_name = (
                format_artifact_filename("deutsche-bank", kind_slug, period_str, ext, rel=dl_rel)
                if use_card_naming
                else _format_db_filename(
                    rel=dl_rel,
                    product_name=product_name,
                    currency=currency,
                    start_date=cur_start,
                    end_date=end_date,
                    ext=ext,
                )
            )
            insp = _validate_db_csv(dl) if export_kind == "csv" else None
            if export_kind == "csv" and insp is not None and insp.rows == 0 and step_idx + 1 < len(effective_steps):
                dl.unlink(missing_ok=True)
                continue

            if dest_name in used_names:
                stem, suf = Path(dest_name).stem, Path(dest_name).suffix
                head, sep, tail = stem.partition("_")
                n = 2
                while True:
                    cand = f"{head}-{n}_{tail}{suf}" if sep else f"{stem}-{n}{suf}"
                    if cand not in used_names:
                        dest_name = cand
                        break
                    n += 1

            resolved_currency = (insp.currency if insp is not None else "") or currency
            meta = {"rel": dl_rel, "scope": "one", "product": item_product, **_db_rel_fact(dl_rel)}
            if skip_existing and dest_name != expected_name and stage._reuse_from_manifest(
                dest_name, artifact_id=artifact_id, kind=kind_slug, period=period_str,
                currency=resolved_currency, scope="one", meta=meta, downloaded=dl,
            ) is not None:
                used_names.add(dest_name)
                staged_ok = True
                break
            stage.add(
                dl,
                artifact_id=artifact_id,
                kind=kind_slug,
                period=period_str,
                filename=dest_name,
                scope="one",
                reuse_on_collision=False,
                meta={**meta, "identity_policy": "source-v1"},
                currency=resolved_currency,
            )
            used_names.add(dest_name)
            staged_ok = True
            break

        if not staged_ok:
            stage.skip(artifact_id, f"download_timeout_or_empty:{product_name}", exhausted=False)

    async def _list_postbox_rows(
        self,
        page: Page,
        *,
        start_date: date | None = None,
        max_passes: int = 20,
    ) -> list[dict[str, Any]]:
        cur_hash = str(await page.evaluate("() => location.hash || ''") or "")
        if "/messages/postbox" not in cur_hash:
            await page.wait_for_selector('[data-test="metaNavBarMenuMessagesMetaItem"]', timeout_ms=15_000)
            await page.locator('[data-test="metaNavBarMenuMessagesMetaItem"]').first().click()
        with contextlib.suppress(Exception):
            await page.wait_for_selector("cirrus-file-row", timeout_ms=15_000)
        await page.sleep(0.25)

        rows: list[dict[str, Any]] = []
        prev_count = -1
        stable_passes = 0
        grew_after_expand = False
        self._last_postbox_exhausted = False
        passes = max(1, int(max_passes))
        for pass_idx in range(passes):
            raw_rows = await page.evaluate(_DB_LIST_POSTBOX_EXPR, timeout_s=30.0)
            rows = [r for r in (raw_rows or []) if isinstance(r, dict)]
            if start_date is None or not rows:
                break
            dated = [
                dt
                for r in rows
                if (dt := _parse_postbox_date(str(r.get("date") or ""))) is not None
            ]
            if dated and min(dated) < start_date:
                break
            if len(rows) == prev_count:
                stable_passes += 1
            else:
                stable_passes = 0
                prev_count = len(rows)
            if stable_passes >= 2 or pass_idx + 1 >= passes:
                break
            expanded = False
            load_more_sel = '[data-test="load-more"] button, [data-test="load-more"]'
            with contextlib.suppress(Exception):
                await page.evaluate(
                    """() => {
                      const rows = document.querySelectorAll('cirrus-file-row');
                      const last = rows[rows.length - 1];
                      if (last && typeof last.scrollIntoView === 'function') {
                        last.scrollIntoView({ block: 'end' });
                      }
                    }""",
                    timeout_s=10.0,
                )
            if pass_idx == 0:
                with contextlib.suppress(Exception):
                    await page.wait_for_selector(load_more_sel, timeout_ms=2_500)
            has_load_more = False
            with contextlib.suppress(Exception):
                has_load_more = bool(
                    await page.evaluate(
                        """() => {
                          const el = document.querySelector('[data-test="load-more"] button, [data-test="load-more"]');
                          return Boolean(el && (el.offsetParent !== null || el.getClientRects().length > 0));
                        }""",
                        timeout_s=10.0,
                    )
                )
            if has_load_more:
                try:
                    await page.locator(load_more_sel).first().click(timeout_ms=5_000)
                    expanded = True
                except SessionClosedError:
                    raise
                except Exception:
                    expanded = False
            if not expanded:
                with contextlib.suppress(Exception):
                    expanded = bool(await page.evaluate(_DB_EXPAND_POSTBOX_EXPR, timeout_s=15.0))
            if expanded:
                # Deutsche Bank's Postfach "Mehr anzeigen" XHR takes ~2-2.5s per 50-row page.
                prev_len = len(rows)
                deadline = time.monotonic() + 12.0
                for _ in range(48):
                    await page.sleep(0.25)
                    cur_count = None
                    with contextlib.suppress(Exception):
                        cur_count = await page.evaluate(_DB_POSTBOX_ROW_COUNT_EXPR, timeout_s=10.0)
                    if not isinstance(cur_count, int):
                        break
                    if cur_count > prev_len:
                        grew_after_expand = True
                        break
                    if time.monotonic() >= deadline:
                        break
            else:
                if grew_after_expand:
                    self._last_postbox_exhausted = True
                await page.sleep(0.3)
        return rows

    async def _download_postbox_row(self, page: Page, row_index: int) -> tuple[Path | None, str]:
        await self._dismiss_modal(
            page,
            'cirrus-pdf-viewer [data-test="closeDocumentButton"] button, '
            'cirrus-pdf-viewer [data-test="closeDocumentButton"], '
            'cirrus-pdf-viewer [data-test="closeButton"], '
            '[data-test="modalCloseButton"]',
        )
        with contextlib.suppress(Exception):
            await page.evaluate(
                """(idx) => {
                  const rows = document.querySelectorAll('cirrus-file-row');
                  const el = rows[idx];
                  if (el && typeof el.scrollIntoView === 'function') {
                    el.scrollIntoView({ block: 'center' });
                  }
                }""",
                row_index,
            )
        dl: Path | None = None
        skip_reason = ""
        try:
            row = page.locator("cirrus-file-row").nth(row_index)
            await row.click(timeout_ms=10_000)
            dl_sel = 'cirrus-pdf-viewer [data-test="downloadButton"]'
            await page.wait_for_selector(dl_sel, timeout_ms=20_000)
            dl = await page.download(Click(dl_sel, timeout_ms=10_000), suffixes=(".pdf",), timeout_s=45.0)
        except SessionClosedError:
            raise
        except DownloadTimeoutError:
            dl = None
            skip_reason = "download_timeout"
        except Exception:
            dl = None
            skip_reason = "viewer_timeout"
        finally:
            close_sel = (
                'cirrus-pdf-viewer [data-test="closeDocumentButton"] button, '
                'cirrus-pdf-viewer [data-test="closeDocumentButton"], '
                'cirrus-pdf-viewer [data-test="closeButton"], '
                'cirrus-pdf-viewer [data-test="modalCloseButton"], '
                '[data-test="modalCloseButton"]'
            )
            with contextlib.suppress(Exception):
                close_btn = page.locator(close_sel).first()
                if await close_btn.count() > 0:
                    await close_btn.click(timeout_ms=3_000, force=True)
                else:
                    await page.keyboard.press("Escape")
                await page.sleep(0.15)
        return dl, skip_reason

    async def fetch(self, page: Page, req: FetchRequest, stage: Stage) -> None:
        if req.existing_keys:
            stage.add_existing_keys(req.existing_keys)
        artifacts = self.spec.resolve_artifacts(req.artifacts)
        start_date = req.period_start
        end_date = req.period_end
        widen_enabled = _resolve_auto_widen(req)
        skip_existing = bool(req.skip_existing)

        account_artifacts = [a for a in artifacts if a in ("csv", "pdf")]
        want_card_csv = "card_csv" in artifacts
        postbox_artifacts = [a for a in artifacts if a in POSTBOX_ARTIFACTS]

        selected_accounts: list[dict[str, object]] = []
        selected_cards: list[dict[str, object]] = []
        if account_artifacts or want_card_csv:
            all_accounts, all_cards = await self._discover_accounts(page)
            if want_card_csv and all_accounts and not all_cards:
                # Discovery stops at the first account row; card rows can render after it.
                try:
                    await page.wait_for_selector('[data-test="credit-card-item"]', timeout_ms=5_000)
                except SessionClosedError:
                    raise
                except Exception:
                    pass
                else:
                    all_accounts, all_cards = await self._discover_accounts(page)
            for acct in all_accounts:
                p_low = str(acct.get("productName") or "").lower()
                a_kind = (
                    "depot"
                    if "depot" in p_low
                    else ("savings" if "spar" in p_low else ("card" if "card" in p_low or "karte" in p_low else "current"))
                )
                stage.observe_account(
                    str(acct.get("rel") or ""),
                    kind=a_kind,
                    currency=str(acct.get("currency") or "EUR"),
                )
            for card in all_cards:
                stage.observe_account(
                    str(card.get("rel") or ""),
                    kind="card",
                    currency=str(card.get("currency") or "EUR"),
                )
            selected_accounts = _select_db_accounts(all_accounts, req.accounts)
            selected_cards = _select_db_accounts(all_cards, req.accounts)
            if account_artifacts and not selected_accounts:
                acct_desc = ",".join(req.accounts) if req.accounts else "all"
                if not want_card_csv and not postbox_artifacts:
                    stage.error(f"No Deutsche Bank accounts matched filter {acct_desc!r}.")
                    return
                for art in account_artifacts:
                    stage.skip(art, f"no_accounts_matched:{acct_desc}", exhausted=False)

        widen_offsets = (0, 3, 6, 12) if widen_enabled else (0,)
        used_names: set[str] = set()

        for acct in selected_accounts:
            for art in account_artifacts:
                await self._export_turnovers_for_item(
                    page,
                    stage,
                    item_hash=str(acct.get("accountHash") or ""),
                    product_name=str(acct.get("productName") or "AktivKonto"),
                    currency=str(acct.get("currency") or "EUR").upper(),
                    rel=str(acct.get("rel") or ""),
                    artifact_id=art,
                    export_kind=art,
                    start_date=start_date,
                    end_date=end_date,
                    offsets=widen_offsets if art == "csv" else (0,),
                    use_card_naming=False,
                    skip_existing=skip_existing,
                    used_names=used_names,
                )

        if selected_accounts:
            acct_refs = [str(a.get("rel") or "").strip() for a in selected_accounts if str(a.get("rel") or "").strip()]
            for art in account_artifacts:
                if acct_refs and art not in stage.coverage:
                    art_ok = stage.artifact_clean(art)
                    stage.record_coverage(
                        art,
                        covered_from=max(start_date, _turnover_floor(end_date)).isoformat() if art_ok else "",
                        covered_to=end_date.isoformat() if art_ok else "",
                        exhausted=art_ok,
                        account_refs=acct_refs,
                    )

        if want_card_csv:
            if not selected_cards:
                # A rendered overview without a card item is evidence, unless an account was asked for by name.
                overview_read = bool(all_accounts or all_cards)
                named = any(t not in ("all", "default", "all-accounts", "*") for t in _normalize_account_tokens(req.accounts))
                stage.skip(
                    "card_csv",
                    "no_credit_cards_found" if overview_read else "account_list_not_loaded",
                    exhausted=overview_read and not all_cards and not named,
                )
            for card in selected_cards:
                await self._export_turnovers_for_item(
                    page,
                    stage,
                    item_hash=str(card.get("cardHash") or ""),
                    product_name=str(card.get("productName") or "Deutsche Bank Card"),
                    currency=str(card.get("currency") or "EUR").upper(),
                    rel=str(card.get("rel") or ""),
                    artifact_id="card_csv",
                    export_kind="csv",
                    start_date=start_date,
                    end_date=end_date,
                    offsets=widen_offsets,
                    use_card_naming=True,
                    skip_existing=skip_existing,
                    used_names=used_names,
                )
            card_refs = [str(c.get("rel") or "").strip() for c in selected_cards if str(c.get("rel") or "").strip()]
            if card_refs and "card_csv" not in stage.coverage:
                card_ok = stage.artifact_clean("card_csv")
                stage.record_coverage(
                    "card_csv",
                    covered_from=max(start_date, _turnover_floor(end_date)).isoformat() if card_ok else "",
                    covered_to=end_date.isoformat() if card_ok else "",
                    exhausted=card_ok,
                    account_refs=card_refs,
                )

        if postbox_artifacts:
            postbox_start = time.monotonic()
            postbox_budget_s = 240.0
            self._last_postbox_exhausted = False
            pb_rows = await self._list_postbox_rows(page, start_date=start_date)
            all_pb_dates = [
                dt
                for r in pb_rows
                if (dt := _parse_postbox_date(str(r.get("date") or ""))) is not None
            ]
            oldest_visible_date: date | None = min(all_pb_dates) if all_pb_dates else None
            list_truncated = bool(
                oldest_visible_date is not None
                and oldest_visible_date > start_date
                and not self._last_postbox_exhausted
            )
            list_read = bool(pb_rows) or await page_states_empty(page, _EMPTY_POSTBOX_PATTERN)

            acct_tokens = _normalize_account_tokens(req.accounts)
            filter_postbox = bool(acct_tokens) and not any(
                t in ("all", "default", "all-accounts", "*") for t in acct_tokens
            )
            classified_rows: list[dict[str, Any]] = []
            pb_account_refs: list[str] = []
            observed_pb_arts: set[str] = set()
            unclassified: set[str] = set()
            for row_pos, row in enumerate(pb_rows):
                r_name = str(row.get("name") or "").strip()
                r_cat = str(row.get("category") or "").strip()
                r_acct = str(row.get("account") or "").strip()
                r_rel = _extract_postbox_rel(r_acct, str(row.get("rel") or ""))
                r_ccy = _extract_postbox_currency(r_acct)
                r_date = _parse_postbox_date(str(row.get("date") or ""))
                raw_index = row.get("index", row_pos)
                try:
                    r_index = int(raw_index)
                    if r_index < 0:
                        r_index = -1
                except (TypeError, ValueError):
                    r_index = -1
                r_art = _classify_postbox_row(r_name, r_cat)
                r_unclassifiable = not r_name and r_art == "postbox_notices"
                if r_rel:
                    stage.observe_account(r_rel, kind="postbox", currency=r_ccy)
                stage.observe_item(
                    r_art,
                    key=f"{r_rel}:{r_ccy}:{r_date.isoformat() if isinstance(r_date, date) else ''}:{r_name}:{r_art}",
                    period=r_date.isoformat() if isinstance(r_date, date) else "",
                    account_ref=r_rel,
                )
                observed_pb_arts.add(r_art)
                if r_art == "postbox_notices" and r_cat:
                    stage.observe_unrecognized("postbox_other")
                if filter_postbox and not any(
                    _db_rel_matches_token(r_rel, tok) or tok in r_acct.lower()
                    for tok in acct_tokens
                ):
                    if r_rel or (r_date is not None and not start_date <= r_date <= end_date):
                        continue
                    # A missing relationship cannot establish exclusion or safe filing.
                    r_index = -1
                if r_rel and r_rel not in pb_account_refs:
                    pb_account_refs.append(r_rel)
                if r_unclassifiable:
                    unclassified.add(r_rel)
                    continue
                classified_rows.append(
                    {
                        "index": r_index,
                        "name": r_name,
                        "rel": r_rel,
                        "currency": r_ccy,
                        "date": r_date,
                        "artifact": r_art,
                        "malformed": (r_date is None) or (r_index < 0) or (not r_name),
                    }
                )
            if list_truncated:
                stage.mark_observed_incomplete()
                for obs_art in observed_pb_arts:
                    stage.observe_artifact_complete(obs_art, False)

            for art in postbox_artifacts:
                candidates = [r for r in classified_rows if r["artifact"] == art]
                unresolved = dict.fromkeys(unclassified, "unresolved_row")
                unresolved.update({r["rel"]: "unresolved_row" for r in candidates if r["malformed"]})
                valid_candidates = [r for r in candidates if not r["malformed"]]
                matched = [
                    r
                    for r in valid_candidates
                    if isinstance(r["date"], date) and start_date <= r["date"] <= end_date
                ]
                if not matched and widen_enabled and valid_candidates:
                    latest_dt = max(r["date"] for r in valid_candidates)
                    matched = [r for r in valid_candidates if r["date"] == latest_dt]

                if not matched and not unresolved and not list_read:
                    stage.skip(art, "postbox_list_not_loaded", exhausted=False)
                    stage.observe_artifact_complete(art, False)
                    stage.record_coverage(art, exhausted=False, truncated_reason="postbox_list_not_loaded")
                    continue
                if not matched and not unresolved:
                    stage.skip(art, "no_matching_postbox_documents", exhausted=True)

                kind_slug = POSTBOX_KIND_SLUGS[art]
                ccys_by_rel_date: dict[tuple[str, str], set[str]] = {}
                for row in matched:
                    r_ccy = str(row.get("currency") or "").strip().upper()
                    if r_ccy:
                        r_date_iso = row["date"].isoformat()
                        ccys_by_rel_date.setdefault((str(row["rel"] or ""), r_date_iso), set()).add(r_ccy)

                count_by_base_key: dict[tuple[str, str, str], int] = {}
                for row in matched:
                    row_rel = str(row["rel"] or "")
                    row_ccy = str(row.get("currency") or "").strip().upper()
                    doc_date_iso = row["date"].isoformat()
                    row_kind_slug = (
                        f"{kind_slug}-{row_ccy.lower()}"
                        if row_ccy and len(ccys_by_rel_date.get((row_rel, doc_date_iso), ())) > 1
                        else kind_slug
                    )
                    base_key = (row_rel, row_kind_slug, doc_date_iso)
                    count_by_base_key[base_key] = count_by_base_key.get(base_key, 0) + 1

                any_row_failed = False
                budget_exceeded = False
                staged_digests_by_key: dict[tuple[str, str, str], set[str]] = {}
                for row in matched:
                    if (time.monotonic() - postbox_start) >= postbox_budget_s:
                        budget_exceeded = True
                        stage.skip(art, "budget_truncated:budget_s", exhausted=False)
                        break
                    row_index = int(row["index"])
                    row_rel = str(row["rel"] or "")
                    row_ccy = str(row.get("currency") or "").strip().upper()
                    doc_date_iso = row["date"].isoformat()
                    row_kind_slug = (
                        f"{kind_slug}-{row_ccy.lower()}"
                        if row_ccy and len(ccys_by_rel_date.get((row_rel, doc_date_iso), ())) > 1
                        else kind_slug
                    )
                    base_key = (row_rel, row_kind_slug, doc_date_iso)
                    pb_scope, pb_product = _db_postbox_scope_and_product(art, rel=row_rel, currency=row_ccy)
                    pb_meta: dict[str, str] = {"rel": row_rel, "scope": pb_scope, **_db_rel_fact(row_rel)}
                    if pb_product:
                        pb_meta["product"] = pb_product
                    if row_ccy:
                        pb_meta["currency"] = row_ccy

                    # Re-fetch ambiguous Postfach listings instead of skipping via known filenames
                    # or blindly reusing existing local bytes before comparing fresh digests.
                    dl, skip_reason = await self._download_postbox_row(page, row_index)
                    if dl is None:
                        any_row_failed = True
                        reason_prefix = skip_reason or "viewer_timeout"
                        stage.skip(art, f"{reason_prefix}:{row['name']}:{doc_date_iso}", exhausted=False)
                        continue

                    if not _check_db_pdf_identity(
                        stage,
                        dl,
                        artifact_id=art,
                        expected_rel=row_rel,
                        expected_date=row["date"],
                    ):
                        dl.unlink(missing_ok=True)
                        stage.skip(art, "pdf_identity_mismatch", exhausted=False)
                        stage.error("Postbox PDF identity does not match listing", artifact_id=art)
                        unresolved[row_rel] = "pdf_identity_mismatch"
                        continue

                    outcome = _stage_postbox_download(
                        stage,
                        dl,
                        artifact_id=art,
                        row_kind_slug=row_kind_slug,
                        doc_date_iso=doc_date_iso,
                        row_rel=row_rel,
                        row_ccy=row_ccy,
                        pb_scope=pb_scope,
                        pb_meta=pb_meta,
                        is_multi_same_day=count_by_base_key.get(base_key, 1) > 1,
                        skip_existing=skip_existing,
                        used_names=used_names,
                        staged_digests=staged_digests_by_key.setdefault(base_key, set()),
                    )
                    if outcome == "conflict":
                        unresolved[row_rel] = "local_receipt_conflict"

                reason = ""
                if budget_exceeded:
                    reason = "budget_s"
                elif any_row_failed:
                    reason = "viewer_timeout"
                elif list_truncated:
                    reason = "postbox_list_truncated"
                stage.record_listing_coverage(
                    art, start_date, end_date, account_refs=pb_account_refs,
                    unresolved=unresolved, truncated_reason=reason,
                    oldest=oldest_visible_date if reason == "postbox_list_truncated" else None,
                )

    async def logoff(self, page: Page) -> None:
        await self._dismiss_modal(page)
        logout_btn = page.locator('[data-test="metaNavBarMenuLogout"]').first()
        if await logout_btn.count() > 0:
            await logout_btn.click(timeout_ms=5_000, force=True)
            await page.sleep(0.4)
            return
        with contextlib.suppress(Exception):
            await page.evaluate("() => { location.hash = '#/logout;reason=manual'; }")
            await page.sleep(0.3)


def resolve_db_artifacts(raw: str, *, skip_estatement: bool = False) -> tuple[str, ...]:
    """Resolve comma-separated Deutsche Bank artifact names/aliases via `DeutscheBankProvider.spec`."""
    tokens = [t.strip().lower().replace("-", "_") for t in (raw or "").split(",") if t.strip()]
    resolved = list(DeutscheBankProvider.spec.resolve_artifacts(tokens))
    if skip_estatement:
        resolved = [a for a in resolved if a != "pdf"]
    if not resolved:
        raise ValueError("No Deutsche Bank artifacts selected (choose csv, pdf, card_csv, postbox, or all).")
    return tuple(resolved)
