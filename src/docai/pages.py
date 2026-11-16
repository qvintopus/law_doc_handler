"""Split the official PDF into pages and map each clause to the page(s) it is printed on."""
import hashlib
import io
import logging
import unicodedata

from pypdf import PdfReader

log = logging.getLogger(__name__)


def pdf_pages(data: bytes) -> list[str]:
    reader = PdfReader(io.BytesIO(data))
    out = []
    for p in reader.pages:
        try:
            out.append(p.extract_text() or "")
        except Exception as e:  # damaged page: keep numbering stable
            log.warning("page text extraction failed: %s", e)
            out.append("")
    return out


def pdf_text_hash(data: bytes) -> str:
    """PDFs are often regenerated per request (timestamps, ids) — hash the text, not the bytes."""
    try:
        text = "\n".join(pdf_pages(data))
    except Exception:
        return hashlib.sha256(data).hexdigest()
    return hashlib.sha256(_norm(text).encode()).hexdigest()


def _norm(s: str) -> str:
    """Letters and digits only, lower case: survives line breaks, hyphenation and spacing in PDFs."""
    s = unicodedata.normalize("NFKC", s).lower()
    return "".join(ch for ch in s if ch.isalnum())


def map_pages(rows: list[dict], pages: list[str]) -> None:
    """Set page_start/page_end on clause rows (document order) by locating their text in the PDF."""
    if not pages:
        return
    normed = [_norm(p) for p in pages]
    starts, pos = [], 0
    for p in normed:
        starts.append(pos)
        pos += len(p)
    blob = "".join(normed)

    def page_at(offset: int) -> int:
        lo, hi = 0, len(starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    cursor, last_page = 0, 1
    for r in rows:
        key_src = r["text"] or r["heading"] or r["full_text"]
        key = _norm(key_src)[:60]
        if len(key) < 12:
            r["page_start"] = r["page_end"] = last_page
            continue
        at = blob.find(key, cursor)
        if at < 0:
            at = blob.find(key[:25], cursor)
        if at < 0:
            r["page_start"] = r["page_end"] = last_page
            continue
        r["page_start"] = page_at(at)
        tail = _norm(r["full_text"])[-40:]
        end = blob.find(tail, at) if len(tail) >= 12 else -1
        r["page_end"] = page_at(end + len(tail) - 1) if end >= 0 else r["page_start"]
        cursor, last_page = at, r["page_start"]
