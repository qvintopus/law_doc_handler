"""Cross-language synonym groups (synonyms.yaml) for word matching: a query word that matches a group term is
searched as all of the group's terms, counted as one word."""
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

_W = re.compile(r"\w+")


def synonyms_path() -> Path | None:
    for p in [Path(__file__).resolve().parents[2] / "synonyms.yaml", Path("/app/synonyms.yaml"), Path("synonyms.yaml")]:
        if p.is_file():
            return p
    return None


def _tstem(t: str) -> str:
    """Gentler than search._stem, for curated terms: 'consumer' → 'consum' (not 'consu', which hits 'consult');
    'patērētājs' → 'patērēt'; 'drošības' → 'drošīb'. Words under 4 letters stay exact."""
    n = len(t)
    return t[:-3] if n >= 10 else t[:-2] if n >= 7 else t[:-1] if n >= 5 else t


def _tsq(tokens: list[str]) -> str:
    """'drošības spilvens' → 'drošīb:* <-> spilve:*' (adjacent words, any ending); 3-letter words exact."""
    return " <-> ".join(f"{_tstem(t)}:*" if len(t) >= 4 else t for t in tokens)


def _own_tsq(w: str) -> str:
    from .search import _stem
    return f"{_stem(w)}:*" if len(w) >= 5 else w


@dataclass
class Group:
    id: str
    terms: list[list[str]]                     # each term as lowercase tokens
    labels: list[str]                          # each term as written


@dataclass
class Slot:
    """One 'word' of the query for word matching: the query's own words plus any synonyms."""
    text: str                                  # as in the query
    tsquery: str                               # 'a:*' or '(a:* | b <-> c:*)'
    synonyms: list[str] = field(default_factory=list)   # terms added from a group (for chips and highlights)
    group: str | None = None


@lru_cache(maxsize=1)
def groups() -> tuple[Group, ...]:
    p = synonyms_path()
    if not p:
        return ()
    out = []
    for g in yaml.safe_load(p.read_text("utf-8")).get("groups") or []:
        labels = [t for k, v in g.items() if k != "id" for t in (v or [])]
        out.append(Group(g["id"], [_W.findall(t.lower()) for t in labels], labels))
    return tuple(out)


def _matches(q_tokens: list[str], i: int, term: list[str]) -> bool:
    if i + len(term) > len(q_tokens):
        return False
    for q, t in zip(q_tokens[i:i + len(term)], term):
        if not q.startswith(_tstem(t)) or (len(t) < 5 and len(q) - len(t) > 2):
            return False
    return True


def slots(text: str, keep) -> list[Slot]:
    """Split free query text into word-matching slots. `keep(word)` says whether a lone word counts (not a stop
    word, long enough); synonym terms are matched on all words, so 'air bag' and 'ai system' still work."""
    toks = _W.findall(text.lower())
    out, i = [], 0
    while i < len(toks):
        best = None                              # (n tokens, specificity, group, term index)
        for g in groups():
            for k, term in enumerate(g.terms):
                if term and _matches(toks, i, term):
                    spec = (len(term), sum(len(_tstem(t)) for t in term))
                    if not best or spec > best[0]:
                        best = (spec, g, k)
        if best:
            (n, _), g, k = best
            alts = list(dict.fromkeys(_tsq(t) for t in g.terms if t))
            own = " ".join(toks[i:i + n])
            out.append(Slot(own, "(" + " | ".join(alts) + ")" if len(alts) > 1 else alts[0],
                            [lab for lab, t in zip(g.labels, g.terms)
                             if not _matches(toks[i:i + n], 0, t) and len(t) and lab.lower() != own], g.id))
            i += n
            continue
        w = toks[i]
        if keep(w):
            out.append(Slot(w, _own_tsq(w)))     # same as search without synonyms
        i += 1
    seen, uniq = set(), []
    for s in out:
        if s.tsquery not in seen:
            seen.add(s.tsquery)
            uniq.append(s)
    return uniq[:24]


def expand(text: str) -> list[str]:
    """The text plus every term of the synonym group it names as a whole ('consumer' → patērētājs, vartotojas, …)."""
    toks = _W.findall(text.lower())
    out = [text]
    for g in groups():
        if any(len(t) == len(toks) and _matches(toks, 0, t) for t in g.terms):
            out += [lab for lab in g.labels if lab.lower() != text.lower()]
    return list(dict.fromkeys(out))
