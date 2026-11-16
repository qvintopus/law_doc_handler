"""likumi.lv reader (Latvian laws and Cabinet regulations, current consolidated version).

Markup (class names on div/p inside div.doc-body):
  TV207 title · TV212 chapter ('I nodaļa<br>Heading' or 'I. Heading') · TV214 'Pārejas noteikumi'
  TV213[data-pfx=p][data-num=8_1] article (law: '8.¹ pants. Heading') or point (MK rules: '1. text')
  TV213[data-pfx=pn] transitional provision · TV403/TV208 'Informatīva atsauce uz ES direktīvām'
  TV218 annex start ('1. pielikums'), followed by P218 blocks (TV212 heading, TV444 tables, TV213 points)
  inside an article: p.TV213 '(1) …' = part (daļa), p.limenis2 '1) …' = point, p.limenis3 'a) …' = subpoint;
  MK rules use '1.1.' / '1.1.1.' numbering instead. p.labojumu_pamats = amendment note (kept in meta).
robots.txt forbids the historic-version URLs, so versions are built from our own snapshots over time.

Paths keep Latvian superscripts for inserted units (no collision between point 3¹ and sub-point 3.1):
'Art. 8¹', 'Art. 8¹(1¹)', 'Art. 8¹(1¹) pt 2', 'Art. 8¹(1¹) pt 2(a)'; MK rules: 'Pt 1', 'Pt 1.1', 'Pt 3¹';
'Chapter III¹'; 'Transitional 35'; 'Annex 1'. tools.get_clauses also accepts '8.1' for '8¹'.
"""
import re

from lxml import html as lhtml

from ..model import Node, ParsedDoc, clean
from .base import Reader, Target, register

SUP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
UNSUP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
SUPS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
ART_RE = re.compile(rf"^(\d+)\.?([{SUPS}]*)\.?\s*pants\.?\s*(.*)$")      # '8. pants. X', '4.¹ pants X'
LEAD_NUM = re.compile(rf"^(\d+)\.?([{SUPS}]*)\.?\s*")                      # '3.¹ Text', '12. Text'


def _lead(head: str) -> tuple[str, str]:
    """('3.1', 'Text') from '3.¹ Text'."""
    m = LEAD_NUM.match(head)
    if not m:
        return "", head
    return m[1] + m[2], head[m.end():]
CELEX_TYPES = {"direktīv": "L", "regul": "R", "lēmum": "D"}


def _cls(el) -> str:
    return el.get("class") or ""


def _num(s: str) -> str:
    """Path form of a number: superscripts kept ('8¹', '1¹'), trailing dot dropped."""
    return s.strip().rstrip(".")


def _datanum(s: str) -> str:
    """data-num '8_1' → '8¹'."""
    if "_" in s:
        a, _, b = s.partition("_")
        return a + b.translate(SUP)
    return s


def _supify(doc) -> None:
    for sup in doc.iter("sup"):
        t = (sup.text or "")
        if t.strip().isdigit():
            sup.text = t.strip().translate(SUP)
        sup.drop_tag()


def _text(el) -> str:
    return clean(el.text_content())


def _celex(text: str) -> list[str]:
    """'direktīvas 2008/48/EK', 'direktīvas 99/44/EK', 'Regulas (ES) 2019/1020', 'Regulas (EK) Nr. 765/2008' → CELEX."""
    out = []
    pat = r"(direktīv|regul|lēmum)\w*\s+(?:\((?:ES|EK|EEK|ES, Euratom)\)\s*)?(Nr\.\s*)?(\d{1,4})/(\d{1,4})"
    for m in re.finditer(pat, text, re.I):
        kind, nr, a, b = m[1].lower(), m[2], m[3], m[4]
        year, num = (b, a) if nr and not kind.startswith("direkt") else (a, b)   # 'Nr. 765/2008' = number/year
        if len(year) == 2:
            year = ("19" if int(year) > 50 else "20") + year
        if len(year) != 4:
            continue
        out.append(f"3{year}{CELEX_TYPES[kind]}{int(num):04d}")
    return list(dict.fromkeys(out))


@register
class LikumiLv(Reader):
    site = "likumilv"
    jurisdiction = "LV"

    def targets(self, entry: dict) -> list[Target]:
        return [Target(f"https://likumi.lv/ta/id/{entry['likumi_id']}", "html", "lv")]

    def parse(self, data: bytes, entry: dict, language: str) -> ParsedDoc:
        doc = lhtml.fromstring(data)
        for bad in doc.xpath("//script|//style|//comment()"):
            if bad.getparent() is not None:
                bad.drop_tree()
        _supify(doc)
        body = doc.xpath("//div[contains(@class,'doc-body')]")
        if not body:
            raise ValueError("likumi.lv: no doc-body found (page layout changed?)")
        body = body[0]
        title_el = body.xpath("./div[contains(@class,'TV207')]")
        title = _text(title_el[0]) if title_el else entry.get("title", "")
        intro = body.xpath("./div[contains(@class,'TV206')]")
        is_law = bool(intro) and "saeim" in _text(intro[0]).lower()
        meta: dict = {"likumi_id": entry["likumi_id"], "amendments": {}, "references": []}
        basis = body.xpath("./div[contains(@class,'TV900')]")
        if basis:
            meta["issued_under"] = _text(basis[0])

        roots: list[Node] = []
        chapter: Node | None = None
        container: Node | None = None      # transitional / EU refs / annex
        annex_n = 0

        def add(n: Node):
            (container or chapter).children.append(n) if (container or chapter) else roots.append(n)

        for el in body.xpath("./div"):
            cls = _cls(el)
            if "TV218" in cls:                                  # annex start
                annex_n += 1
                lab = _text(el)
                m = re.match(r"(\d+)\.\s*pielikums", lab)
                num = m[1] if m else str(annex_n)
                container = Node(f"Annex {num}", "annex", label=f"{num}. pielikums")
                roots.append(container)
                chapter = None
                continue
            if "P218" in cls and container is not None and container.level == "annex":
                if "TV212" in cls and not container.heading:
                    container.heading = _text(el)
                elif "TV213" in cls:
                    self._block(el, container, is_law=False)
                else:
                    t = self._table_text(el) or _text(el)
                    container.text = "\n".join(x for x in [container.text, t] if x)
                continue
            if "TV212" in cls:
                container = None
                for note in el.xpath(".//p[contains(@class,'labojumu_pamats')]"):
                    note.drop_tree()
                raw = clean(" ".join(el.itertext()))
                m = re.match(r"^([IVXLC]+|\d+)([⁰¹²³⁴⁵⁶⁷⁸⁹]*)\.?\s*(?:nodaļa)?\s*(.*)$", raw)
                if m:
                    num = m[1] + m[2]
                    head = m[3]
                else:
                    num, head = str(len(roots) + 1), raw
                if re.search(r"apakšnodaļa", raw) and chapter is not None:
                    sec = Node(f"{chapter.path} Section {num}", "section", label=raw.split(" ", 1)[0], heading=head)
                    chapter.children.append(sec)
                    continue
                chapter = Node(f"Chapter {num}", "chapter", label=raw.split(" nodaļa")[0] + " nodaļa" if " nodaļa" in raw else f"{num}.",
                               heading=head or None)
                roots.append(chapter)
                continue
            if "TV214" in cls:
                container = Node("Transitional", "part", label="Pārejas noteikumi", heading="Pārejas noteikumi")
                roots.append(container)
                chapter = None
                continue
            if "TV403" in cls:
                container = Node("EU references", "part", label="Informatīva atsauce",
                                 heading="Informatīva atsauce uz Eiropas Savienības direktīvām")
                roots.append(container)
                chapter = None
                continue
            if "TV208" in cls and container is not None:
                text = "\n".join(_text(p) for p in el.xpath(".//p[not(contains(@class,'labojumu_pamats'))]"))
                container.text = "\n".join(x for x in [container.text, text] if x)
                for celex in _celex(text):
                    meta["references"].append({"from_path": container.path, "celex": celex, "kind": "transposes"})
                continue
            if "TV213" in cls and el.get("data-pfx") in ("p", "pn"):
                target = container if el.get("data-pfx") == "pn" else (container or chapter)
                first = el.xpath("./p")
                block_is_article = bool(first) and bool(ART_RE.match(_text(first[0])))
                n = self._block(el, target, is_law=block_is_article and el.get("data-pfx") == "p",
                                transitional=el.get("data-pfx") == "pn")
                if target is None:
                    roots.append(n)
                note = el.xpath(".//p[contains(@class,'labojumu_pamats')]")
                if note and n is not None:
                    meta["amendments"][n.path] = _text(note[0])
        return ParsedDoc(title=title, nodes=roots, short_title=entry.get("title"),
                         eli=f"https://likumi.lv/ta/id/{entry['likumi_id']}",
                         doc_type=entry.get("doc_type") or ("law" if is_law else "regulation"), meta=meta)

    # ── one article / MK point / transitional provision ──
    def _block(self, el, parent: Node | None, is_law: bool, transitional: bool = False) -> Node | None:
        num = _datanum(el.get("data-num") or "")
        ps = [p for p in el.xpath("./p") if "labojumu_pamats" not in _cls(p)]
        if not ps:
            return None
        head = _text(ps[0])
        lead_num, rest = _lead(head)
        num = num or lead_num
        if transitional:
            node = Node(f"Transitional {num}", "article", label=f"{num}.", text=rest)
        elif parent is not None and parent.level == "annex":
            node = Node(f"{parent.path} pt {num}", "point", label=f"{num}.", text=rest)
        elif is_law and (m := ART_RE.match(head)):
            anum = m[1] + m[2]
            node = Node(f"Art. {anum}", "article", label=f"{m[1]}.{m[2]} pants" if m[2] else f"{m[1]}. pants",
                        heading=m[3] or None)
        else:
            node = Node(f"Pt {num}", "article", label=f"{num}.", text=rest)
        if parent is not None:
            parent.children.append(node)
        self._body(ps[1:], node, mk=not is_law)
        return node

    def _body(self, ps, art: Node, mk: bool):
        part: Node | None = None       # current daļa
        point: Node | None = None      # current point
        for p in ps:
            cls, t = _cls(p), _text(p)
            if not t:
                continue
            lvl3 = "limenis3" in cls
            lvl2 = "limenis2" in cls
            if mk and (m := re.match(r"^((?:\d+[⁰¹²³⁴⁵⁶⁷⁸⁹]*\.){2,})\s*(.*)$", t)):
                # MK numbering: '1.1.' → Pt 1.1, '1.1.1.' → Pt 1.1.1 (child of Pt 1.1)
                key = _num(m[1].rstrip("."))
                depth = key.count(".")
                parent = art if depth == 1 or point is None else point
                n = Node(f"Pt {key}", "point", label=m[1], text=m[2])
                parent.children.append(n)
                if depth == 1:
                    point = n
                continue
            if not mk and not lvl2 and not lvl3 and (m := re.match(r"^\(([\d⁰¹²³⁴⁵⁶⁷⁸⁹]+)\)\s*(.*)$", t)):
                part = Node(f"{art.path}({_num(m[1])})", "paragraph", label=f"({m[1]})", text=m[2])
                art.children.append(part)
                point = None
                continue
            if lvl2 and (m := re.match(r"^([\d⁰¹²³⁴⁵⁶⁷⁸⁹]+)\)\s*(.*)$", t)):
                host = part or art
                point = Node(f"{host.path} pt {_num(m[1])}", "point", label=f"{m[1]})", text=m[2])
                host.children.append(point)
                continue
            if lvl3 and point is not None and (m := re.match(r"^([a-zāčēģīķļņšūž]+[⁰¹²³⁴⁵⁶⁷⁸⁹]*)\)\s*(.*)$", t)):
                point.children.append(Node(f"{point.path}({_num(m[1])})", "point", label=f"{m[1]})", text=m[2]))
                continue
            # continuation text: attach to the innermost open unit
            host = point if (lvl2 or lvl3) and point is not None else (part or art)
            host.text = "\n".join(x for x in [host.text, t] if x)

    def _table_text(self, el) -> str:
        rows = []
        for tr in el.xpath(".//tr"):
            cells = [clean(td.text_content()) for td in tr.xpath("./td|./th")]
            if any(cells):
                rows.append(" | ".join(c for c in cells if c))
        return "\n".join(rows)
