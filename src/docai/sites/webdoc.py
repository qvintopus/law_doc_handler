"""Generic document reader: marketplace terms, policies, competitor seller terms, client documents.

Input: a fetched web page (`url:`) or an uploaded file (`docai upload`): HTML, PDF, TXT/MD.
Structure comes from headings (h1–h6, or numbered/§ lines in PDFs and text) and explicit numbering:
  section path = its own number when it has one ('§ 4', '4.2', 'Załącznik 1', 'Art. 3'), else a slug of
  the heading ('prohibited-items'); paragraph path = '<section> 4.2' when the paragraph is numbered, else
  '<section> ¶3'. Slugs/numbers (not positions) keep paths stable when sections are added, so diffs stay clean.
"""
import io
import re
import unicodedata


from ..model import Node, ParsedDoc, clean
from .base import Reader, Target, html_doc, register

DROP = "//script|//style|//noscript|//nav|//header|//footer|//aside|//form|//svg|//button|//comment()"
# Content the page does not show (lazy widgets, collapsed help panels): differs between fetches, never the document.
HIDDEN = ("//*[@hidden] | //*[@aria-hidden='true'] | //template | "
          "//*[contains(concat(' ', normalize-space(@class), ' '), ' hide ') or "
          "contains(concat(' ', normalize-space(@class), ' '), ' hidden ')] | "
          "//*[contains(translate(@style, ' ', ''), 'display:none')]")
HEADING_NUM = re.compile(
    r"^\s*(?:(§+\s*\d+[a-z]?)|((?:Article|Artykuł|Art\.|Pants|Straipsnis|Paragrahv|Статья)\s*\d+[a-z]?)"
    r"|((?:Załącznik|Annex|Appendix|Pielikums|Priedas|Lisa|Приложение)\s*(?:nr\.?\s*)?\d+)|(\d+(?:\.\d+)*))\.?(?=\s|$)",
    re.I)
# A page's own table of contents repeats the headings below it: not clauses.
TOC = re.compile(r"(?i)^(?:table of contents|contents|on this page|spis treści|satura rādītājs|turinys|sisukord|"
                 r"содержание|inhaltsverzeichnis)$")
NUM_ONLY = re.compile(r"^\s*(?:\d+(?:\.\d+)*[.)]?|[a-z][.)]|\(\w{1,4}\))\s*$")   # '4.1.' alone, its text follows
PARA_NUM = re.compile(r"^\s*(\d+(?:\.\d+)+|\d+(?=[.)]))[.)]?\s+")    # '4.1. ', '4) ', '11.3.1 ' (not '2023 ')
PSEUDO_HEADING = re.compile(r"^[^\n]{1,100}$(?<![.;:!?)\]])")                # short line, no closing punctuation


def _content_roots(doc) -> list:
    """<main> / <article> / role=main when it really holds the document; some sites (Allegro) put only breadcrumbs
    in <main> and the terms beside it, so a landmark with under a third of the page text falls back to <body>."""
    body = (doc.xpath("//body") or [doc])[0]
    total = len(clean(body.text_content()))
    for xp in ("//main", "//article", "//*[@role='main']"):
        found = doc.xpath(xp)
        if found and sum(len(clean(e.text_content())) for e in found) >= max(200, total / 3):
            return found
    return [body]


_TRANSLIT = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ß": "ss", "æ": "ae", "œ": "oe", "ı": "i"})


def slug(s: str, n: int = 48) -> str:
    s = unicodedata.normalize("NFKD", s.lower().translate(_TRANSLIT))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9а-яё]+", "-", s).strip("-")
    return s[:n].rstrip("-") or "section"


def _section_path(heading: str) -> str:
    m = HEADING_NUM.match(heading)
    if m:
        tok = next(g for g in m.groups() if g)
        tok = re.sub(r"\s+", " ", tok).strip().rstrip(".")
        if re.match(r"(?i)^(article|artykuł|art\.)", tok):
            tok = "Art. " + re.sub(r"\D*", "", tok, count=1)
        return tok
    return slug(heading)


class _Builder:
    """Collects headings and blocks into a section tree."""

    def __init__(self):
        self.title: str | None = None
        self.roots: list[Node] = []
        self.stack: list[tuple[int, Node]] = []
        self.counters: dict[str, int] = {}
        self.toc_level: int | None = None          # inside a table of contents (skipped)
        self.pending: str | None = None            # a paragraph number printed apart from its text

    def heading(self, level: int, text: str):
        text = clean(text)
        if not text:
            return
        self.pending = None
        if self.toc_level is not None:
            if level > self.toc_level:
                return
            self.toc_level = None
        if TOC.match(text.rstrip(":")):
            self.toc_level = level
            return
        if level == 1 and self.title is None and not self.roots:
            self.title = text            # the page's h1 is the document title, not a section
            return
        while self.stack and self.stack[-1][0] >= level:
            self.stack.pop()
        own = _section_path(text)
        parent = self.stack[-1][1] if self.stack else None
        # numbered headings are global ('§ 4', '4.2'); slugs nest under their parent for uniqueness
        path = own if (own != slug(text) or parent is None) else f"{parent.path}/{own}"
        n = Node(path, "section", label=text[:120], heading=text)
        (parent.children if parent else self.roots).append(n)
        self.stack.append((level, n))

    def block(self, text: str, kind: str = "paragraph"):
        text = clean(text) if kind == "paragraph" else "\n".join(clean(x) for x in text.splitlines() if clean(x))
        if not text or self.toc_level is not None:
            return
        if kind == "paragraph" and NUM_ONLY.match(text):
            self.pending = text
            return
        if self.pending:
            text, self.pending = f"{self.pending} {text}", None
        parent = self.stack[-1][1] if self.stack else None
        siblings = parent.children if parent else self.roots
        if kind == "list" and siblings and siblings[-1].level == "paragraph" and siblings[-1].text.endswith(":"):
            siblings[-1].text += "\n" + text      # 'The following may not be listed:' + its list = one unit
            return
        base = parent.path if parent else ""
        m = PARA_NUM.match(text) if kind == "paragraph" else None
        if (not m and siblings and siblings[-1].level == "paragraph" and siblings[-1].label
                and not (kind == "paragraph" and PSEUDO_HEADING.match(text))):
            siblings[-1].text += "\n" + text     # continuation of '5.4. …' (its points, follow-on sentences)
            return
        if m:
            num = m[1]
            path = f"{base} {num}".strip() if not (base and num.startswith(base.split()[-1] + ".")) else num
        else:
            k = self.counters[base] = self.counters.get(base, 0) + 1
            path = f"{base} ¶{k}".strip()
        n = Node(path, "paragraph", label=m[1] if m else None, text=text)
        (parent.children if parent else self.roots).append(n)


@register
class WebDoc(Reader):
    site = "webdoc"
    jurisdiction = ""

    def targets(self, entry: dict) -> list[Target]:
        if entry.get("url"):
            return [Target(entry["url"], "html", entry.get("language", "en"))]
        return []   # manual: files arrive through `docai upload`

    def parse(self, data: bytes, entry: dict, language: str) -> ParsedDoc:
        if data[:5] == b"%PDF-":
            title, nodes = self._parse_text(self._pdf_text(data), entry)
        elif data.lstrip()[:1] == b"<":
            title, nodes = self._parse_html(data, entry)
        else:
            title, nodes = self._parse_text(data.decode("utf-8", errors="replace"), entry)
        return ParsedDoc(title=entry.get("title") or title or entry["id"], nodes=nodes, short_title=entry.get("title"),
                         doc_type=entry.get("doc_type", "terms"), meta={"url": entry.get("url")})

    # ── HTML ──
    def _parse_html(self, data: bytes, entry: dict) -> tuple[str, list[Node]]:
        doc = html_doc(data)
        title = clean(" ".join(doc.xpath("//title//text()")))
        # manifest `exclude: [css, ...]`: page parts that are not the document (help widgets, "related" boxes)
        excluded = [el for css in entry.get("exclude") or [] for el in doc.cssselect(css)]
        for bad in [*doc.xpath(DROP), *doc.xpath(HIDDEN), *excluded]:
            if bad.getparent() is not None:
                bad.drop_tree()
        sel = entry.get("content_selector")
        roots = doc.cssselect(sel) if sel else _content_roots(doc)
        b = _Builder()

        def walk(el):
            for ch in el:
                tag = ch.tag if isinstance(ch.tag, str) else ""
                if re.fullmatch(r"h[1-6]", tag):
                    b.heading(int(tag[1]), ch.text_content())
                elif tag in ("p", "blockquote", "pre"):
                    b.block(ch.text_content())
                elif tag in ("ul", "ol", "dl"):
                    items = [clean(li.text_content()) for li in ch.xpath("./li|./dt|./dd")]
                    b.block("\n".join(f"• {i}" for i in items if i), "list")
                elif tag == "table":
                    rows = [" | ".join(clean(td.text_content()) for td in tr.xpath("./td|./th"))
                            for tr in ch.xpath(".//tr")]
                    b.block("\n".join(r for r in rows if r.strip(" |")), "table")
                elif tag in ("div", "section", "article", "main", "span", "font", "center", "body"):
                    if ch.xpath("./p|./h1|./h2|./h3|./h4|./h5|./h6|./ul|./ol|./table|./div|./section"):
                        walk(ch)
                    else:
                        b.block(ch.text_content())
        for r in roots:
            walk(r)
        return b.title or title, b.roots

    # ── PDF / text ──
    def _pdf_text(self, data: bytes) -> str:
        from pypdf import PdfReader
        return "\n\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)

    def _parse_text(self, text: str, entry: dict) -> tuple[str, list[Node]]:
        b = _Builder()
        buf: list[str] = []
        title = ""

        def flush():
            if buf:
                b.block(" ".join(buf))
                buf.clear()

        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                flush()
                continue
            md = re.match(r"^(#{1,6})\s+(.*)$", line)
            if md:
                flush()
                b.heading(len(md[1]), md[2])
                title = title or md[2]
                continue
            short = len(line) < 90 and not line.endswith((".", ",", ";", ":"))
            if short and re.match(r"^(§+\s*\d+|Art(?:icle|ykuł)?\.?\s*\d+|Załącznik|Annex|Pielikums)", line, re.I):
                flush()
                b.heading(2, line)
                continue
            if PARA_NUM.match(line):
                flush()
            buf.append(line)
        flush()
        return title, b.roots
