"""Riigi Teataja (Estonia) reader for the act XML (schema tyviseadus_*): peatykk → jagu → paragrahv → loige → alampunkt.

Getting the XML: the site is a JavaScript app whose data API is not documented, so:
  - `translation_id: 510072014009` fetches the English translation XML (https://www.riigiteataja.ee/en/tolge/xml/<id>);
    note these ids are per translated version, so update the id when a new translation is published;
  - or `mode: manual` + `docai upload ID act.xml` with the XML saved from the act page ("Download → XML").
Paths: '§ 13', '§ 13¹', '§ 13(2)', '§ 13(2) pt 4'; 'Chapter 2', 'Chapter 2 Division 1'.
"""


from lxml import etree

from ..model import Node, ParsedDoc, clean
from .base import Reader, Target, register

SUP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


def _strip_ns(root):
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def _num(el) -> str:
    if el is None:
        return ""
    n = (el.text or "").strip()
    sup = el.get("ylaIndeks")
    return n + (sup.translate(SUP) if sup else "")


def _text(el) -> str:
    """Text of a sisuTekst: tavatekst pieces, line breaks kept as spaces."""
    if el is None:
        return ""
    for br in el.iter("reavahetus"):
        br.tail = " " + (br.tail or "")
    for sup in el.iter("sup"):
        if (sup.text or "").strip().isdigit():
            sup.text = sup.text.strip().translate(SUP)
    return clean("".join(el.itertext()))


@register
class RiigiTeataja(Reader):
    site = "riigiteataja"
    jurisdiction = "EE"

    def targets(self, entry: dict) -> list[Target]:
        if entry.get("translation_id"):
            return [Target(f"https://www.riigiteataja.ee/en/tolge/xml/{entry['translation_id']}", "html", "en")]
        return []

    def clean_hash(self, data: bytes, content_type: str | None) -> str:
        import hashlib
        root = _strip_ns(etree.fromstring(data))
        body = [t for t in root.itertext()] if root is not None else []
        meta = root.find("metaandmed")
        skip = set(meta.itertext()) if meta is not None else set()
        return hashlib.sha256(clean(" ".join(t for t in body if t not in skip)).encode()).hexdigest()

    def parse(self, data: bytes, entry: dict, language: str) -> ParsedDoc:
        root = _strip_ns(etree.fromstring(data))
        title = clean(" ".join(root.xpath("./aktinimi/nimi/pealkiri//text()"))) or entry.get("title", "")
        meta = root.find("metaandmed")
        info = {}
        if meta is not None:
            for k in ("valjaandja", "dokumentLiik", "globaalID", "terviktekstiGrupiID"):
                v = meta.findtext(k)
                if v:
                    info[k] = v.strip()
            info["valid_from"] = (meta.findtext("kehtivus/kehtivuseAlgus") or "")[:10] or None
            info["valid_to"] = (meta.findtext("kehtivus/kehtivuseLopp") or "")[:10] or None
            info["effective_from"] = info["valid_from"]
            if info.get("globaalID"):
                info["official_version"] = info["globaalID"]      # one id per consolidated text
        nodes: list[Node] = []
        for el in root:
            nodes.extend(self._walk(el, ""))
        return ParsedDoc(title=title, nodes=nodes, short_title=entry.get("title"),
                         eli=f"https://www.riigiteataja.ee/akt/{info.get('globaalID', '')}" if info.get("globaalID") else None,
                         doc_type=entry.get("doc_type") or {"seadus": "law", "määrus": "regulation"}.get(
                             info.get("dokumentLiik", ""), "act"), meta=info)

    def _walk(self, el, prefix: str) -> list[Node]:
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag in ("osa", "peatykk", "jagu", "jaotis"):
            kind = {"osa": ("Part", "part"), "peatykk": ("Chapter", "chapter"), "jagu": ("Division", "section"),
                    "jaotis": ("Subdivision", "section")}[tag]
            num = _num(el.find(f"{tag}Nr"))
            path = f"{prefix} {kind[0]} {num}".strip()
            n = Node(path, kind[1], label=clean(el.findtext("kuvatavNr") or f"{kind[0]} {num}"),
                     heading=clean(el.findtext(f"{tag}Pealkiri")) or None)
            for ch in el:
                n.children.extend(self._walk(ch, path if tag != "peatykk" else path))
            return [n]
        if tag == "paragrahv":
            return [self._paragraph(el)]
        if tag in ("sisu", "HTMLKonteiner"):
            out = []
            for ch in el:
                out.extend(self._walk(ch, prefix))
            return out
        return []

    def _paragraph(self, el) -> Node:
        num = _num(el.find("paragrahvNr"))
        path = f"§ {num}"
        p = Node(path, "article", label=clean(el.findtext("kuvatavNr")) or f"§ {num}.",
                 heading=clean(el.findtext("paragrahvPealkiri")) or None)
        p.text = _text(el.find("sisuTekst"))
        loiged = el.findall("loige")
        for i, lg in enumerate(loiged, 1):
            ln = _num(lg.find("loigeNr"))
            if not ln and len(loiged) == 1:          # unnumbered single subsection = the § text itself
                p.text = "\n".join(x for x in [p.text, _text(lg.find("sisuTekst"))] if x)
                for ap in lg.findall("alampunkt"):
                    pn = _num(ap.find("alampunktNr"))
                    p.children.append(Node(f"{path} pt {pn}", "point", label=clean(ap.findtext("kuvatavNr")),
                                           text=_text(ap.find("sisuTekst"))))
                continue
            ln = ln or str(i)
            sub = Node(f"{path}({ln})", "paragraph", label=clean(lg.findtext("kuvatavNr")) or f"({ln})",
                       text=_text(lg.find("sisuTekst")))
            for ap in lg.findall("alampunkt"):
                pn = _num(ap.find("alampunktNr"))
                sub.children.append(Node(f"{sub.path} pt {pn}", "point", label=clean(ap.findtext("kuvatavNr")),
                                         text=_text(ap.find("sisuTekst"))))
            p.children.append(sub)
        for ap in el.findall("alampunkt"):          # points directly under a §
            pn = _num(ap.find("alampunktNr"))
            p.children.append(Node(f"{path} pt {pn}", "point", label=clean(ap.findtext("kuvatavNr")),
                                   text=_text(ap.find("sisuTekst"))))
        return p


