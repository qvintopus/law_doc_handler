"""A reader knows one site: which URLs make up a source, how to hash content stably, how to parse it."""
import hashlib
import re
from dataclasses import dataclass

from lxml import html as lhtml

from ..model import ParsedDoc


@dataclass
class Target:
    url: str             # identity in crawl.urls and the link shown to people
    role: str            # html | pdf
    language: str
    fetch: str | None = None      # where to actually download it, when that differs (e.g. an official API)
    headers: dict | None = None   # extra request headers for `fetch` (content negotiation)


class Reader:
    site: str = ""
    jurisdiction: str = ""

    def targets(self, entry: dict) -> list[Target]:
        raise NotImplementedError

    def parse(self, data: bytes, entry: dict, language: str) -> ParsedDoc:
        raise NotImplementedError

    # Stable hash: ignore scripts, comments and whitespace so per-request noise is not a "change".
    def clean_hash(self, data: bytes, content_type: str | None) -> str:
        ct = (content_type or "").lower()
        if "pdf" in ct or data[:5] == b"%PDF-":
            from ..pages import pdf_text_hash
            return pdf_text_hash(data)
        if "html" in ct or "xml" in ct or data.lstrip()[:1] == b"<":
            doc = html_doc(data)
            for bad in doc.xpath("//script|//style|//noscript|//comment()"):
                if bad.getparent() is not None:
                    bad.drop_tree()
            text = re.sub(r"\s+", " ", doc.text_content()).strip()
            return hashlib.sha256(text.encode()).hexdigest()
        return hashlib.sha256(data).hexdigest()

    def content_hash(self, data: bytes, content_type: str | None, entry: dict, language: str) -> str:
        """Hash of the main content as parsed (clause paths + text): navigation, banners, session ids and other page
        chrome outside the parsed document never count as a change. Falls back to clean_hash() for PDFs and when
        the parser finds no clauses (e.g. an error page), so those are still compared."""
        ct = (content_type or "").lower()
        if "pdf" in ct or data[:5] == b"%PDF-":
            return self.clean_hash(data, content_type)
        try:
            from ..model import flatten, structure_hash
            rows = flatten(self.parse(data, entry, language).nodes)
        except Exception:
            rows = []
        return f"c:{structure_hash(rows)}" if rows else self.clean_hash(data, content_type)


def html_doc(data: bytes):
    """Parse HTML bytes. Valid UTF-8 is decoded as UTF-8 whatever the page declares (old EUR-Lex pages say
    'UNICODE-1-1-UTF-8', which lxml does not know and reads as Latin-1); otherwise the declared charset is used,
    and pages without one are read as UTF-8 with replacement (not lxml's Latin-1 default)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        head = data[:4096].lower()
        if b"charset" in head or b"encoding=" in head:
            return lhtml.fromstring(data)
        text = data.decode("utf-8", errors="replace")
    return lhtml.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text.lstrip("\ufeff")))


_READERS: dict[str, Reader] = {}


def register(cls):
    _READERS[cls.site] = cls()
    return cls


def get_reader(site: str) -> Reader:
    try:
        return _READERS[site]
    except KeyError:
        raise ValueError(f"no reader for site '{site}' (known: {', '.join(sorted(_READERS))})") from None
