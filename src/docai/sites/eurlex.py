"""EUR-Lex reader for acts in the Official Journal HTML format (CONVEX, 2023+ and most older acts).

Structure ids used by EUR-Lex: cpt_III (chapter), cpt_III.sct_1 (section), tis_I (title), prt_I (part),
art_5 (article), 005.001 (paragraph 1 of art 5), rct_12 (recital), anx_III (annex).
Points are 2-column tables: label cell '(a)' + content cell (which may nest more tables).
Paths are language-neutral, so 'Art. 5(1)(a)' is the same clause in EN and LV.
"""
import re

from lxml import html as lhtml

from ..model import Node, ParsedDoc, clean
from .base import Reader, Target, register

BASE = "https://eur-lex.europa.eu/legal-content/{lang}/TXT/{fmt}/?uri=CELEX:{celex}"
DOC_TYPES = {"R": "regulation", "L": "directive", "D": "decision", "H": "recommendation"}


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
        celex = entry["celex"]
        out = []
        for lang in entry.get("languages", ["en"]):
            L = lang.upper()
            out.append(Target(BASE.format(lang=L, fmt="HTML", celex=celex), "html", lang))
            if entry.get("pages", True):
                out.append(Target(BASE.format(lang=L, fmt="PDF", celex=celex), "pdf", lang))
        return out

    # ── parsing ──
    def parse(self, data: bytes, entry: dict, language: str) -> ParsedDoc:
        doc = lhtml.fromstring(data)
        for bad in doc.xpath("//script|//style|//comment()"):
            if bad.getparent() is not None:
                bad.drop_tree()
        canon = doc.xpath("//link[@rel='canonical']/@href")
        title_ps = doc.xpath("(//p[contains(@class,'oj-doc-ti')])[position() <= 3]")
        title = clean(" ".join(_text(p) for p in title_ps)) or entry.get("title") or entry["celex"]

        nodes: list[Node] = []
        recitals = [self._recital(d) for d in doc.xpath("//div[starts-with(@id,'rct_')]")]
        if recitals:
            nodes.append(Node("Recitals", "recitals", heading="Recitals", children=recitals))

        enacting = doc.xpath("//div[starts-with(@id,'enc_')]")
        root = enacting[0] if enacting else doc
        nodes.extend(self._containers(root, ""))
        for anx in doc.xpath("//div[starts-with(@id,'anx_')]"):
            nodes.append(self._annex(anx))

        celex = entry["celex"]
        nodes = apply_parts(nodes, entry.get("parts"))
        return ParsedDoc(
            title=title, nodes=nodes, short_title=entry.get("title"),
            eli=canon[0] if canon else None,
            doc_type=entry.get("doc_type") or DOC_TYPES.get(celex[5:6], "act"),
            meta={"celex": celex},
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
                heads = d.xpath("./p[contains(@class,'oj-ti-section-1')]")
                tit = d.xpath(f"./div[@id='{did}.tit_1']")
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
        lab = d.xpath("./p[contains(@class,'oj-ti-art')]")
        sti = d.xpath(".//p[contains(@class,'oj-sti-art')]")
        art = Node(path, "article", label=_text(lab[0]) if lab else f"Article {num}",
                   heading=_text(sti[0]) if sti else None)
        own: list[str] = []
        for ch in d:
            cls, cid = _cls(ch), _id(ch)
            if "oj-ti-art" in cls or "eli-title" in cls:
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
        art.text = "\n".join(t for t in own if t)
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
                elif ch.tag == "div":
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
        heads = d.xpath("./p[contains(@class,'oj-doc-ti')]")
        node = Node(f"Annex {num}", "annex", label=_text(heads[0]) if heads else f"Annex {num}",
                    heading=_text(heads[1]) if len(heads) > 1 else None)
        self._content(d, node, node.path, annex=True)
        return node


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
            conv = (lambda x: int(x) if x.isdigit() else _roman(x))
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
