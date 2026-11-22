"""EUR-Lex reader for acts in the Official Journal HTML format (CONVEX, 2023+ and most older acts).

Structure ids used by EUR-Lex: cpt_III (chapter), cpt_III.sct_1 (section), tis_I (title), prt_I (part),
art_5 (article), 005.001 (paragraph 1 of art 5), rct_12 (recital), anx_III (annex).
Points are 2-column tables: label cell '(a)' + content cell (which may nest more tables).
Paths are language-neutral, so 'Art. 5(1)(a)' is the same clause in EN and LV.

Three layouts come out of EUR-Lex/Cellar:
  - OJ (oj-* classes, 2014+ and many older acts),
  - consolidated texts (CELEX 0YYYY…-YYYYMMDD: title-article-norm, div.norm + span.no-parag, grid-list points),
  - old flat HTML (pre-~2008 acts: a run of <p> with "Article 1", "1. …", "(a) …") → `_linear`.
"""
import datetime as dt
import logging
import re

import httpx
from lxml import html as lhtml

from ..config import settings

from ..model import Node, ParsedDoc, clean
from .base import Reader, Target, html_doc, register

BASE = "https://eur-lex.europa.eu/legal-content/{lang}/TXT/{fmt}/?uri=CELEX:{celex}"
# eur-lex.europa.eu answers automated requests with an AWS WAF challenge (HTTP 202, Nov 2026). The same files come
# from the Publications Office's Cellar, its documented machine-access endpoint, by content negotiation.
# The EUR-Lex link stays the URL we track and cite; Cellar is only where the bytes come from.
CELLAR = "https://publications.europa.eu/resource/celex/{celex}"
# some acts only have PDF/A-1a manifestations: a bare application/pdf gets 404 for those
ACCEPT = {"html": "application/xhtml+xml, text/html;q=0.9",
          "pdf": "application/pdf, application/pdf;type=pdfa1a;q=0.9, application/pdf;type=pdfa1b;q=0.8, "
                 "application/pdf;type=pdfa2a;q=0.7"}
LANG3 = {"en": "eng", "lv": "lav", "lt": "lit", "et": "est", "pl": "pol", "de": "deu", "fr": "fra", "ru": "rus",
         "fi": "fin", "sv": "swe", "es": "spa", "it": "ita", "nl": "nld", "cs": "ces", "sk": "slk"}
DOC_TYPES = {"R": "regulation", "L": "directive", "D": "decision", "H": "recommendation"}
SPARQL = "https://publications.europa.eu/webapi/rdf/sparql"
log = logging.getLogger(__name__)
_resolved: dict[str, str] = {}


def latest_consolidated(celex: str, today: dt.date | None = None) -> str | None:
    """Newest consolidated version (CELEX 0YYYY…-YYYYMMDD) already in force, from the Publications Office SPARQL
    endpoint. '32014R0833' → '02014R0833-20260724'. None if there is none or the endpoint is unreachable."""
    base = "0" + celex[1:]
    q = ("PREFIX cdm: <http://publications.europa.eu/ontology/cdm#> SELECT DISTINCT ?c WHERE { "
         "?w cdm:resource_legal_id_celex ?c . FILTER(STRSTARTS(STR(?c), \"%s-\")) } ORDER BY DESC(?c) LIMIT 20" % base)
    try:
        r = httpx.get(SPARQL, params={"query": q}, timeout=60,
                      headers={"Accept": "application/sparql-results+json", "User-Agent": settings().user_agent})
        r.raise_for_status()
        rows = [b["c"]["value"] for b in r.json()["results"]["bindings"]]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        log.warning("consolidated lookup for %s failed: %s", celex, e)
        return None
    cutoff = (today or dt.date.today()).strftime("%Y%m%d")
    rows = [c for c in rows if re.fullmatch(rf"{base}-\d{{8}}", c) and c[-8:] <= cutoff]
    return max(rows, key=lambda c: c[-8:]) if rows else None


def _last_consolidated(entry: dict) -> str | None:
    """Lookup failed: keep the consolidated text fetched before (crawl.urls) rather than fall back to the act as
    adopted, which would silently drop every later amendment."""
    base = "0" + entry["celex"][1:]
    try:
        from ..db import conn
        with conn() as c:
            urls = [r["url"] for r in c.execute("SELECT url FROM crawl.urls WHERE source_id=%s AND url LIKE %s",
                                                 (entry["id"], f"%CELEX:{base}-%"))]
    except Exception:      # no database (tests)
        return None
    found = sorted({m.group(0) for u in urls if (m := re.search(rf"{base}-\d{{8}}", u))}, key=lambda c: c[-8:])
    if found:
        log.warning("consolidated lookup for %s failed: using last known %s", entry["celex"], found[-1])
    return found[-1] if found else None


def effective_celex(entry: dict) -> str:
    """`consolidated: true` → the latest consolidated text (resolved once per process), else the act as adopted."""
    celex = entry["celex"]
    if not entry.get("consolidated"):
        return celex
    if celex not in _resolved:
        _resolved[celex] = latest_consolidated(celex) or _last_consolidated(entry) or celex
    return _resolved[celex]


def _cls(el) -> str:
    return el.get("class") or ""


def _id(el) -> str:
    return (el.get("id") or "").replace("\xa0", "").strip()


def _text(el) -> str:
    return clean(el.text_content())


def _label_key(label: str) -> str:
    """'(a)' → 'a', '1.' → '1', '(iv)' → 'iv', '—' → '' (caller numbers it)."""
    key = re.sub(r"[()\.\s]", "", label).strip()
    return key if key.isalnum() else ""


def _point_table(tbl) -> tuple[str, object] | None:
    """A 2-cell table row = point: returns (label, content_td)."""
    rows = tbl.xpath("./tbody/tr|./tr")
    if len(rows) != 1:
        return None
    tds = rows[0].xpath("./td")
    if len(tds) != 2:
        return None
    label = _text(tds[0])
    if len(label) > 12:
        return None
    return label, tds[1]


@register
class EurLex(Reader):
    site = "eurlex"
    jurisdiction = "EU"

    def targets(self, entry: dict) -> list[Target]:
        celex = effective_celex(entry)
        out = []
        for lang in entry.get("languages", ["en"]):
            L = lang.upper()
            # consolidated texts have no PDF in Cellar (and no Official Journal page numbers to cite)
            pages = entry.get("pages", True) and celex == entry["celex"]
            for role, fmt in [("html", "HTML")] + ([("pdf", "PDF")] if pages else []):
                out.append(Target(BASE.format(lang=L, fmt=fmt, celex=celex), role, lang,
                                  fetch=CELLAR.format(celex=celex),
                                  headers={"Accept": ACCEPT[role], "Accept-Language": LANG3.get(lang, lang)}))
        return out

    # ── parsing ──
    def parse(self, data: bytes, entry: dict, language: str) -> ParsedDoc:
        doc = html_doc(data)
        for bad in doc.xpath("//script|//style|//comment()"):
            if bad.getparent() is not None:
                bad.drop_tree()
        canon = doc.xpath("//link[@rel='canonical']/@href")
        title_ps = doc.xpath("(//p[contains(@class,'oj-doc-ti') or contains(@class,'title-doc-first')])"
                             "[position() <= 3]")
        title_parts: list[str] = []
        for tp in map(_text, title_ps):
            if tp in title_parts or (title_parts and tp.startswith(title_parts[0][:20])):
                break       # consolidated texts repeat the title block for each amending act
            title_parts.append(tp)
        title = clean(" ".join(title_parts)) or entry.get("title") or entry["celex"]
        for bad in doc.xpath("//p[contains(@class,'modref') or contains(@class,'arrow')]|//*[@class='footnote']"):
            bad.drop_tree()     # consolidated texts: ▼M2 amendment markers and footnotes

        nodes: list[Node] = []
        if not doc.xpath("//div[starts-with(@id,'art_')]"):
            _wrap_flat_consolidated(doc)
        if not doc.xpath("//div[starts-with(@id,'art_')]"):
            nodes, old_title = _linear(doc)
            title = old_title or title
        else:
            recitals = [self._recital(d) for d in doc.xpath("//div[starts-with(@id,'rct_')]")]
            if recitals:
                nodes.append(Node("Recitals", "recitals", heading="Recitals", children=recitals))
            enacting = doc.xpath("//div[starts-with(@id,'enc_')]")
            root = enacting[0] if enacting else (doc.xpath("//body") or [doc])[0]
            nodes.extend(self._containers(root, ""))
            for anx in doc.xpath("//div[starts-with(@id,'anx_')]"):
                nodes.append(self._annex(anx))

        celex = entry["celex"]
        used = effective_celex(entry)
        meta = {"celex": celex, "official_version": celex}
        if used != celex:
            d = f"{used[-8:-4]}-{used[-4:-2]}-{used[-2:]}"
            meta |= {"consolidated_celex": used, "consolidated_date": d, "official_version": used, "effective_from": d}
        nodes = apply_parts(nodes, entry.get("parts"))
        return ParsedDoc(
            title=title, nodes=nodes, short_title=entry.get("title"),
            eli=canon[0] if canon else None,
            doc_type=entry.get("doc_type") or DOC_TYPES.get(celex[5:6], "act"),
            meta=meta,
        )

    def _containers(self, el, prefix: str) -> list[Node]:
        """Walk divs under el, turning chapter/section/title/part/article divs into nodes."""
        out: list[Node] = []
        for d in el.xpath("./div"):
            did = _id(d)
            if did.startswith("art_"):
                out.append(self._article(d))
            elif m := re.fullmatch(r"(?:.*\.)?(cpt|sct|tis|prt)_([^.]+)", did):
                kind, num = m.groups()
                level = {"cpt": "chapter", "sct": "section", "tis": "title", "prt": "part"}[kind]
                name = {"cpt": "Chapter", "sct": "Section", "tis": "Title", "prt": "Part"}[kind]
                path = f"{prefix} {name} {num}".strip()
                heads = d.xpath("./p[contains(@class,'oj-ti-section-1') or contains(@class,'title-division-1')]")
                tit = d.xpath(f"./div[@id='{did}.tit_1']") or d.xpath("./p[contains(@class,'title-division-2')]")
                n = Node(path, level, label=_text(heads[0]) if heads else f"{name} {num}",
                         heading=_text(tit[0]) if tit else None)
                n.children = self._containers(d, path if kind != "cpt" else path)
                out.append(n)
            elif "eli-title" in _cls(d):
                continue
            else:
                out.extend(self._containers(d, prefix))
        return out

    def _article(self, d) -> Node:
        num = _id(d)[4:]
        path = f"Art. {num}"
        lab = d.xpath("./p[contains(@class,'oj-ti-art') or contains(@class,'title-article-norm')]")
        sti = d.xpath(".//p[contains(@class,'oj-sti-art') or contains(@class,'stitle-article-norm')]")
        art = Node(path, "article", label=_text(lab[0]) if lab else f"Article {num}",
                   heading=_text(sti[0]) if sti else None)
        own: list[str] = []
        for ch in d:
            cls, cid = _cls(ch), _id(ch)
            if "oj-ti-art" in cls or "eli-title" in cls or "title-article-norm" in cls:
                continue
            # consolidated: <div class="norm"><span class="no-parag">1. </span>…</div>
            if ch.tag == "div" and (np := ch.xpath("./span[contains(@class,'no-parag')]")):
                pnum = _label_key(_text(np[0])) or str(sum(1 for c in art.children if c.level == "paragraph") + 1)
                np[0].drop_tree()
                para = Node(f"{path}({pnum})", "paragraph", label=f"{pnum}.")
                self._content(ch, para, para.path)
                art.children.append(para)
                continue
            if ch.tag == "div" and "grid-list" in cls:
                self._grid_point(ch, art, path)
                continue
            if ch.tag == "div" and "norm" in cls.split():
                self._content(ch, art, path)
                continue
            if ch.tag == "div" and re.fullmatch(r"\d{3}\.\d{3}", cid):
                pnum = str(int(cid.split(".")[1]))
                para = Node(f"{path}({pnum})", "paragraph", label=f"{pnum}.")
                self._content(ch, para, para.path)
                # drop the leading '1.' the OJ prints inside the paragraph text
                para.text = re.sub(rf"^{pnum}\.\s*", "", para.text)
                art.children.append(para)
            elif ch.tag == "p":
                if "oj-note" not in cls:
                    own.append(_text(ch))
            elif ch.tag == "table":
                self._table(ch, art, path)
            elif ch.tag == "div":   # older consolidated texts: indented points in unclassed <div style=…>
                own.extend(_text(x) for x in ch.iter("p"))
        own = [t for t in own if t]
        if not art.children and any(_PARA.match(t) or _POINT.match(t) for t in own):
            _structure_lines(art, own)      # numbering typed inline: '1. …', 'a) …'
        else:
            art.text = "\n".join(own)
        return art

    def _content(self, el, node: Node, path: str, annex: bool = False):
        """Collect own text from <p>s and turn point tables into children (recursing through divs)."""
        own: list[str] = []

        def walk(e):
            for ch in e:
                cls = _cls(ch)
                if ch.tag == "p":
                    if "oj-note" not in cls and "oj-doc-ti" not in cls:
                        own.append(_text(ch))
                elif ch.tag == "table":
                    self._table(ch, node, path, annex)
                elif ch.tag == "div" and "grid-list" in cls and "grid-list-column" not in cls:
                    self._grid_point(ch, node, path, annex)
                elif ch.tag == "div" and not ch.xpath(".//p|.//div|.//table"):
                    own.append(_text(ch))       # consolidated: <div class="norm inline-element">text</div>
                elif ch.tag == "div":
                    if (ch.text or "").strip():
                        own.append(clean(ch.text))
                    walk(ch)

        walk(el)
        node.text = "\n".join(t for t in [node.text, *own] if t)

    def _table(self, tbl, parent: Node, path: str, annex: bool = False):
        pt = _point_table(tbl)
        if pt is None:   # a real data table: keep as text
            rows = [" | ".join(_text(td) for td in tr.xpath("./td|./th")) for tr in tbl.xpath(".//tr")]
            parent.text = "\n".join(t for t in [parent.text, *rows] if t)
            return
        label, td = pt
        key = _label_key(label) or str(sum(1 for c in parent.children if c.level == "point") + 1)
        child_path = f"{path} {key}" if annex and parent.level == "annex" else f"{path}({key})"
        node = Node(child_path, "point", label=label)
        self._content(td, node, child_path)
        parent.children.append(node)

    def _grid_point(self, el, parent: Node, path: str, annex: bool = False):
        """Consolidated texts: <div class="grid-container grid-list"> column-1 = label, column-2 = content."""
        lab = el.xpath("./div[contains(@class,'grid-list-column-1')]")
        body = el.xpath("./div[contains(@class,'grid-list-column-2')]")
        label = _text(lab[0]) if lab else ""
        key = _label_key(label) or str(sum(1 for c in parent.children if c.level == "point") + 1)
        child_path = f"{path} {key}" if annex and parent.level == "annex" else f"{path}({key})"
        node = Node(child_path, "point", label=label or None)
        self._content(body[0] if body else el, node, child_path)
        parent.children.append(node)

    def _recital(self, d) -> Node:
        num = _id(d)[4:]
        node = Node(f"Recital {num}", "recital", label=f"({num})")
        pt = d.xpath("./table")
        if pt and (p := _point_table(pt[0])):
            node.text = clean(" ".join(_text(x) for x in p[1].xpath(".//p")))
        else:
            node.text = _text(d)
        return node

    def _annex(self, d) -> Node:
        num = _id(d)[4:]
        heads = d.xpath("./p[contains(@class,'oj-doc-ti') or contains(@class,'title-annex')"
                        " or contains(@class,'title-gr-seq-level-1')]")
        node = Node(f"Annex {num}", "annex", label=_text(heads[0]) if heads else f"Annex {num}",
                    heading=_text(heads[1]) if len(heads) > 1 else None)
        self._content(d, node, node.path, annex=True)
        return node


# ── older consolidated converter (fmx2xhtml): articles/annexes are flat <p> runs, not divs ──
def _wrap_flat_consolidated(doc):
    """Group each <p class="title-article-norm"> (and title-annex-1) with its following siblings into
    <div id="art_N"> / <div id="anx_N">, so the regular consolidated parser can read them."""
    starts = [p for p in doc.xpath("//p[@class]")
              if {"title-article-norm", "title-annex-1"} & set(_cls(p).split())]
    if not starts:
        return
    stop_cls = ("title-article-norm", "title-annex-1", "title-division-1", "separator-annex")
    for st in starts:
        txt = _text(st)
        if "title-article-norm" in _cls(st).split():
            m = re.search(r"(\d+)\s*\.?\s*([a-z]{0,3})\b", txt)
            if not m:
                continue
            did = f"art_{m[1]}{m[2]}"
        else:
            m = re.search(r"\b([IVXLC]+[a-z]?)\b", txt)
            did = f"anx_{m[1] if m else 'I'}"
        parent = st.getparent()
        div = lhtml.Element("div", id=did)
        parent.insert(parent.index(st), div)
        sib = st
        while sib is not None:
            nxt = sib.getnext()
            div.append(sib)
            if nxt is None or set(_cls(nxt).split()) & set(stop_cls):     # exact tokens: not 'stitle-article-norm'
                break
            sib = nxt


# ── old flat layout (pre-~2008 acts): a stream of <p> ──
_ART = re.compile(r"^(?:Article\s+(\d+[a-z]?)|(\d+[a-z]?)\.\s*pants)$", re.I)
_CPT = re.compile(r"^(?:(CHAPTER|TITLE|PART|SECTION)\s+([IVXLC]+|\d+)|([IVXLC]+|\d+)\.?\s+(NODAĻA|SADAĻA|DAĻA|IEDAĻA))$", re.I)
_ANX = re.compile(r"^(?:ANNEX(?:\s+([IVXLC]+|\d+))?|(?:([IVXLC]+|\d+)\.?\s+)?PIELIKUMS)$", re.I)
_PARA = re.compile(r"^(\d+[a-z]?)\.\s+(.*)$", re.S)
_POINT = re.compile(r"^\(?([a-z]{1,2}|[ivx]+|\d+)\)\s+(.*)$", re.S)      # '(a) …' (EN) or 'a) …' (LV)
_ADOPTED = re.compile(r"HAVE ADOPTED|HAS ADOPTED|IR PIEŅĒMUŠI|IR PIEŅĒMUSI", re.I)
_END = re.compile(r"^(Done at|.{0,40}, \d{1,2}\.?\s?\w+ \d{4}\.?$|Briselē|Luksemburgā|Strasbūrā)", re.I)
_LEVEL = {"chapter": "Chapter", "title": "Title", "part": "Part", "section": "Section",
          "nodaļa": "Chapter", "sadaļa": "Title", "daļa": "Part", "iedaļa": "Section"}
_ROMAN_PTS = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii"}


def _structure_lines(art: Node, lines: list[str]):
    """Split an article's lines into paragraphs ('1. …') and points ('(a) …' / 'a) …', roman sub-points)."""
    para = point = None
    for line in lines:
        if m := _PARA.match(line):
            para = Node(f"{art.path}({m[1]})", "paragraph", label=f"{m[1]}.", text=m[2])
            art.children.append(para); point = None
            continue
        if m := _POINT.match(line):
            key, host = m[1], para or art
            if point is not None and key in _ROMAN_PTS and not (key == "i" and point.label == "(h)") \
                    and not (key in ("v", "x") and point.label in ("(u)", "(w)")):
                point.children.append(Node(f"{point.path}({key})", "point", label=f"({key})", text=m[2]))
                continue
            point = Node(f"{host.path}({key})", "point", label=f"({key})", text=m[2])
            host.children.append(point)
            continue
        target = (point.children[-1] if point is not None and point.children else point) or para or art
        target.text = "\n".join(x for x in [target.text, line] if x)


def _linear(doc) -> tuple[list[Node], str | None]:
    body = doc.xpath("//body")[0] if doc.xpath("//body") else doc
    ps = [clean(p.text_content()) for p in body.iter("p")]
    ps = [p for p in ps if p]
    title = None
    nodes: list[Node] = []
    recitals: list[Node] = []
    containers: list[Node] = []      # open chapter/section stack
    art = para = point = annex = None
    pending_heading = False
    phase = "preamble"

    def attach(n: Node):
        (containers[-1].children if containers else nodes).append(n)

    for i, p in enumerate(ps):
        if phase == "preamble":
            if title is None and re.match(r"^(DIRECTIVE|REGULATION|COUNCIL|COMMISSION|EIROPAS|PADOMES|KOMISIJAS)\b", p, re.I):
                title = p
            if _ADOPTED.search(p):
                phase = "body"
                continue
            if m := re.match(r"^\((\d+)\)\s+(.*)$", p, re.S):
                recitals.append(Node(f"Recital {m[1]}", "recital", label=f"({m[1]})", text=m[2]))
            continue
        if phase == "end":
            if m := _ANX.match(p):
                phase = "body"
            else:
                continue
        if _END.match(p) and art is not None and not annex:
            phase = "end"
            continue
        if m := _ANX.match(p):
            num = (m[1] or m[2] or "").upper()
            annex = Node(f"Annex {num}".strip(), "annex", label=p)
            nodes.append(annex)
            containers.clear(); art = para = point = None
            pending_heading = True
            continue
        if annex is not None:
            if pending_heading and len(p) < 150 and not p.endswith((".", ":", ";", ",")):
                annex.heading = p; pending_heading = False
                continue
            pending_heading = False
            annex.text = "\n".join(x for x in [annex.text, p] if x)
            continue
        if m := _CPT.match(p):
            word = (m[1] or m[4]).lower(); num = (m[2] or m[3]).upper()
            level = {"chapter": "chapter", "nodaļa": "chapter", "section": "section", "iedaļa": "section",
                     "title": "title", "sadaļa": "title", "part": "part", "daļa": "part"}[word]
            order = ["part", "title", "chapter", "section"]
            while containers and order.index(containers[-1].level) >= order.index(level):
                containers.pop()
            prefix = containers[-1].path if containers and level == "section" else ""
            n = Node(f"{prefix} {_LEVEL[word]} {num}".strip(), level, label=p)
            attach(n); containers.append(n)
            art = para = point = None
            pending_heading = True
            continue
        if m := _ART.match(p):
            num = m[1] or m[2]
            art = Node(f"Art. {num}", "article", label=p)
            attach(art); para = point = None
            pending_heading = True
            continue
        if pending_heading:
            pending_heading = False
            if len(p) < 150 and not p.endswith((".", ":", ";", ",")) and not _PARA.match(p) and not _POINT.match(p):
                (art or (containers[-1] if containers else None) or Node("", "x")).heading = p
                continue
        if art is None:
            continue
        if m := _PARA.match(p):
            para = Node(f"{art.path}({m[1]})", "paragraph", label=f"{m[1]}.", text=m[2])
            art.children.append(para); point = None
            continue
        if m := _POINT.match(p):
            key = m[1]
            host = para or art
            if point is not None and key in _ROMAN_PTS and not (key == "i" and point.label == "(h)") \
                    and not (key in ("v", "x") and point.label in ("(u)", "(w)")):
                sub_ = Node(f"{point.path}({key})", "point", label=f"({key})", text=m[2])
                point.children.append(sub_)
                continue
            point = Node(f"{host.path}({key})", "point", label=f"({key})", text=m[2])
            host.children.append(point)
            continue
        target = (point.children[-1] if point is not None and point.children else point) or para or art
        target.text = "\n".join(x for x in [target.text, p] if x)

    if recitals:
        nodes.insert(0, Node("Recitals", "recitals", heading="Recitals", children=recitals))
    return nodes, title


# ── `parts:` filter from the manifest ──
def _roman(s: str) -> int | None:
    vals = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
    if not s or any(ch not in vals for ch in s.upper()):
        return None
    total = 0
    for a, b in zip(s.upper(), s.upper()[1:] + " "):
        v = vals[a]
        total += -v if b != " " and vals.get(b, 0) > v else v
    return total


def _in_ranges(value: str, spec: str) -> bool:
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            # '2a' sorts with 2 (so art:1-20 includes 2a, 3k …); roman numerals for chapters/annexes
            conv = (lambda x: int(m[1]) if (m := re.match(r"(\d+)[a-z]*$", x)) else _roman(x))
            v, lo, hi = conv(value), conv(a), conv(b)
            if v is not None and lo is not None and hi is not None and lo <= v <= hi:
                return True
        elif part.upper() == value.upper():
            return True
    return False


def apply_parts(nodes: list[Node], parts: list[str] | None) -> list[Node]:
    """parts: ['art:1-50', 'chapter:III', 'annex:I-III', 'recitals']. None/empty → everything."""
    if not parts:
        return nodes
    rules: dict[str, list[str]] = {}
    for p in parts:
        k, _, v = p.partition(":")
        rules.setdefault(k.strip().lower(), []).append(v.strip())

    def keep(n: Node, in_chapter: bool = False) -> Node | None:
        if n.level == "recitals":
            return n if "recitals" in rules else None
        if n.level == "annex":
            num = n.path.split(" ", 1)[1]
            return n if any(_in_ranges(num, s) for s in rules.get("annex", [])) else None
        if n.level == "chapter":
            num = n.path.split(" ")[-1]
            in_chapter = any(_in_ranges(num, s) for s in rules.get("chapter", []))
        if n.level == "article":
            num = n.path.split(" ", 1)[1]
            return n if in_chapter or any(_in_ranges(num, s) for s in rules.get("art", [])) else None
        kids = [k for k in (keep(ch, in_chapter) for ch in n.children) if k]
        if not kids:
            return None
        n.children = kids
        return n

    return [k for k in (keep(n) for n in nodes) if k]
