"""Reader-neutral parse result: a tree of legal units, flattened into clause rows."""
import hashlib
import re
from dataclasses import dataclass, field

UNIT_PARENTS = {"article", "annex", "annex_part"}


@dataclass
class Node:
    path: str                     # stable, language-neutral: 'Art. 5(1)(a)', 'Annex III 1', 'Chapter III'
    level: str                    # title, part, chapter, section, article, paragraph, point, recital, annex
    label: str | None = None      # as printed in the document language: 'Article 5', '(a)', '5. pants'
    heading: str | None = None
    text: str = ""                # own text only
    children: list["Node"] = field(default_factory=list)


@dataclass
class ParsedDoc:
    title: str
    nodes: list[Node]
    short_title: str | None = None
    eli: str | None = None
    doc_type: str | None = None
    meta: dict = field(default_factory=dict)


def clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def full_text(n: Node) -> str:
    parts = [n.text] if n.text else []
    for ch in n.children:
        t = full_text(ch)
        if t:
            parts.append(f"{ch.label} {t}" if ch.level == "point" and ch.label else t)
    return "\n".join(parts)


def is_unit(n: Node, parent: Node | None) -> bool:
    if n.level == "chunk":
        return True
    if n.level in ("paragraph", "recital"):
        return not (n.children and n.children[0].level == "chunk")
    if n.level == "point":
        return parent is not None and parent.level in UNIT_PARENTS
    if n.level in ("article", "annex", "annex_part", "section"):
        return not n.children
    return False


CHUNK = 1800          # long leaf units (annex prose, long policy sections) are split into chunks of ~this size


def split_long(n: Node) -> None:
    """A leaf with very long text becomes a container of paragraph-sized chunks ('Annex VII ¶3'), so search ranks
    the relevant passage instead of one giant block, and embeddings are not truncated."""
    for ch in n.children:
        split_long(ch)
    if n.children or len(n.text) <= CHUNK * 1.5:
        return
    parts, buf = [], ""
    for line in n.text.split("\n"):
        if buf and len(buf) + len(line) > CHUNK:
            parts.append(buf)
            buf = ""
        buf = f"{buf}\n{line}" if buf else line
    if buf:
        parts.append(buf)
    if len(parts) < 2:
        return
    lead = parts[0] if len(parts[0]) < 300 else ""
    n.text = lead
    n.children = [Node(f"{n.path} ¶{i}", "chunk", label=f"¶{i}", text=t)
                  for i, t in enumerate(parts[1:] if lead else parts, 1)]


def flatten(nodes: list[Node]) -> list[dict]:
    """Depth-first rows with parent index, ancestors (for `within`), full text, unit flag and hash."""
    rows: list[dict] = []
    seen: dict[str, int] = {}

    def walk(n: Node, parent: Node | None, parent_idx: int | None, ancestors: list[str]):
        path = n.path
        if path in seen:                       # e.g. dash lists without labels
            seen[path] += 1
            path = f"{path}#{seen[path]}"
        else:
            seen[path] = 1
        ft = full_text(n)
        idx = len(rows)
        rows.append({
            "ord": idx, "parent_idx": parent_idx, "path": path, "ancestors": list(ancestors),
            "level": n.level, "label": n.label, "heading": n.heading, "text": n.text, "full_text": ft,
            "is_unit": is_unit(n, parent),
            "content_hash": hashlib.sha256(f"{n.heading or ''}\x1f{ft}".encode()).hexdigest(),
        })
        for ch in n.children:
            walk(ch, n, idx, ancestors + [path])

    for n in nodes:
        split_long(n)
        walk(n, None, None, [])
    return rows


def structure_hash(rows: list[dict]) -> str:
    h = hashlib.sha256()
    for r in rows:
        h.update(r["path"].encode())
        h.update(r["content_hash"].encode())
    return h.hexdigest()
