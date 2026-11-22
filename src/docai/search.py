"""Scope filter + hybrid search (keyword ∪ meaning, merged with reciprocal rank fusion).

The scope is applied as a SQL WHERE before ranking, identically in every mode, so `within`
and `exclude` are guarantees, not post-filters.
"""
import math
import re
import time
from datetime import date, datetime
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from . import embed, equivalents, links, synonyms
from .db import conn


class Within(BaseModel):
    source_id: str | None = Field(None, description="manifest id, e.g. 'eu-ai-act'")
    doc_id: int | None = None
    path: str | None = Field(None, description="clause path prefix, e.g. 'Chapter III', 'Art. 5', 'Annex III'")


class Scope(BaseModel):
    """Which clauses a query may see. Empty scope = all current documents."""
    source_ids: list[str] = Field(default_factory=list, description="include only these sources")
    doc_ids: list[int] = Field(default_factory=list)
    collection: str | None = None
    tags: list[str] = Field(default_factory=list, description="document has ANY of these tags")
    jurisdiction: list[str] = Field(default_factory=list, description="EU, LV, LT, EE, platform:...")
    doc_type: list[str] = Field(default_factory=list)
    language: list[str] = Field(default_factory=list, description="en, lv, ...; empty = all")
    within: list[Within] = Field(default_factory=list, description="restrict to parts of documents (OR)")
    exclude_source_ids: list[str] = Field(default_factory=list)
    exclude_doc_ids: list[int] = Field(default_factory=list)
    exclude_clause_ids: list[int] = Field(default_factory=list, description="e.g. results already seen")
    exclude_tags: list[str] = Field(default_factory=list)
    exclude_paths: list[str] = Field(default_factory=list, description="path prefixes to drop, e.g. 'Recitals'")
    kinds: list[Literal["operative", "recital", "annex"]] = Field(
        default_factory=list, description="only these kinds of text; empty = all. operative = articles and their parts")
    as_of: date | None = Field(None, description="read the law as in force on this date (legal axis, effective dates); "
                                                 "default = current")
    observed_at: datetime | None = Field(None, description="read what docai held at this moment (crawl axis); "
                                                           "combine with as_of for 'in force on X as we knew it on Y'")


def scope_sql(s: Scope, c: str = "c", d: str = "d") -> tuple[str, list]:
    w, p = [], []
    if s.as_of:
        w.append(f"({d}.effective_from IS NULL OR {d}.effective_from <= %s) AND "
                 f"({d}.effective_to IS NULL OR {d}.effective_to > %s)")
        p += [s.as_of, s.as_of]
    if s.observed_at:
        w.append(f"{d}.observed_from <= %s AND ({d}.observed_to IS NULL OR {d}.observed_to > %s)")
        p += [s.observed_at, s.observed_at]
    if not s.as_of and not s.observed_at:
        w.append(f"{d}.valid_to IS NULL")
    for col, vals in (("source_id", s.source_ids), ("id", s.doc_ids), ("jurisdiction", s.jurisdiction),
                      ("doc_type", s.doc_type), ("language", s.language)):
        if vals:
            w.append(f"{d}.{col} = ANY(%s)")
            p.append(vals)
    if s.tags:
        w.append(f"{d}.tags && %s")
        p.append(s.tags)
    if s.collection:
        w.append(f"{d}.source_id IN (SELECT source_id FROM source.collection_documents WHERE collection_id=%s)")
        p.append(s.collection)
    if s.within:
        ors = []
        for x in s.within:
            conds = []
            if x.source_id:
                conds.append(f"{d}.source_id = %s")
                p.append(x.source_id)
            if x.doc_id:
                conds.append(f"{d}.id = %s")
                p.append(x.doc_id)
            if x.path:
                sql, pp = part_sql(x.path, c)
                conds.append(sql)
                p += pp
            if conds:
                ors.append("(" + " AND ".join(conds) + ")")
        if ors:
            w.append("(" + " OR ".join(ors) + ")")
    if s.exclude_source_ids:
        w.append(f"NOT ({d}.source_id = ANY(%s))")
        p.append(s.exclude_source_ids)
    if s.exclude_doc_ids:
        w.append(f"NOT ({d}.id = ANY(%s))")
        p.append(s.exclude_doc_ids)
    if s.exclude_clause_ids:
        w.append(f"NOT ({c}.id = ANY(%s))")
        p.append(s.exclude_clause_ids)
    if s.exclude_tags:
        w.append(f"NOT ({d}.tags && %s)")
        p.append(s.exclude_tags)
    for path in s.exclude_paths:
        sql, pp = part_sql(path, c)
        w.append(f"NOT {sql}")
        p += pp
    if s.kinds and set(s.kinds) != ALL_KINDS:
        w.append(kinds_sql(c)); p.append(list(s.kinds))
    return " AND ".join(w), p


ALL_KINDS = {"operative", "recital", "annex"}


def kinds_sql(c: str = "c") -> str:
    """Kind of a clause: recital, annex (anything under an annex) or operative (articles and their parts)."""
    return (f"(CASE WHEN {c}.level IN ('recital','recitals') THEN 'recital' "
            f"WHEN {c}.path LIKE 'Annex%%' THEN 'annex' ELSE 'operative' END) = ANY(%s)")


ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII", 8: "VIII", 9: "IX", 10: "X", 11: "XI",
         12: "XII", 13: "XIII", 14: "XIV", 15: "XV", 16: "XVI", 17: "XVII", 18: "XVIII", 19: "XIX", 20: "XX"}
_PART_WORDS = [(r"art(?:icle|\.)?|pants|panta|p\.", "Art."), (r"chap(?:ter|\.)?|nodaļa|nod\.", "Chapter"),
               (r"sec(?:tion|\.)?|sadaļa", "Section"), (r"annex|pielikums", "Annex"), (r"recital|preambula", "Recital"),
               (r"title|tit\.", "Title"), (r"point|pt\.?|punkts", "Pt"), (r"transitional|pārejas", "Transitional")]


def part_variants(text: str) -> list[str]:
    """'article 5' / 'art 5' / '5. pants' → 'Art. 5'; 'chapter 3' → 'Chapter 3' and 'Chapter III'."""
    t = " ".join(text.strip().split())
    out = [t]
    m = re.match(r"^(\w+\.?)\s*(.*)$", t, re.I) if t else None
    lv = re.match(r"^(\d+\w*)\.?\s+(pants|panta|nodaļa|pielikums|punkts)$", t, re.I)
    if lv:
        m = re.match(r"^(\w+)\s*(.*)$", f"{lv[2]} {lv[1]}")
    if m:
        for pat, canon in _PART_WORDS:
            if re.fullmatch(pat, m[1], re.I):
                rest = m[2].strip()
                out.append(f"{canon} {rest}".strip())
                n = re.match(r"^(\d+)(.*)$", rest)
                if canon in ("Chapter", "Title", "Annex", "Section") and n and int(n[1]) in ROMAN:
                    out.append(f"{canon} {ROMAN[int(n[1])]}{n[2]}")
                break
    return list(dict.fromkeys(out))


def part_sql(text: str, c: str = "c") -> tuple[str, list]:
    """Clause is that part or inside it: path or an ancestor equals it, continues it ('Art. 5' → 'Art. 5(1)')
    or ends with it ('Chapter 4' inside 'Title XII Chapter 4'). Case-insensitive; never 'Art. 5' → 'Art. 50'."""
    ors, p = [], []
    for v in part_variants(text):
        rx = r"(^|\s)" + re.escape(v.lower()) + r"($|[\s(#¶])"
        ors.append(f"(lower({c}.path) ~ %s OR EXISTS (SELECT 1 FROM unnest({c}.ancestors) a WHERE lower(a) ~ %s))")
        p += [rx, rx]
    return "(" + " OR ".join(ors) + ")", p


STOP = set("""a an and any are as at be by can do does for from has have how i if in into is it its may must
no not of on or shall should that the their them there these this those to under use used using was what when
where which who whom why will with within without would un vai ir kas ka kā par uz ar no līdz pie lai bet arī
šā šo tā tās tie to tikai drīkst var jā nav и в во не что как на с со по к ко у о об от до за для из или же ли
бы это то такой кто какие какой нужно ли""".split())


def _stem(w: str) -> str:
    """Crude multilingual prefix stem: 'prohibited' → 'prohibit', 'practices' → 'practic', 'spilvenus' → 'spilven'."""
    n = len(w)
    if n >= 8:
        return w[:-3]
    if n >= 6:
        return w[:-2]
    if n >= 5:
        return w[:-1]
    return w


RECITAL_WEIGHT = 0.6     # recitals explain, articles bind: rank operative text first (still searchable)
KEYWORD_WEIGHT = 0.10    # hybrid: word matches count less than meaning; tuned on full GPU data (`docai eval --url`)


# Question in Latvian (LT, ET) → that country's own law ranks a little higher. Tuned with `docai eval` on full data:
# 1.2 fixes "kas ir patērētājs" (Latvian definition over EU ones) without moving English questions. Tried and left
# out (no gain or worse): preferring the question's language, down-weighting sanctions annexes, an exact-term boost.
NATIONAL_LAW_WEIGHT = 1.2

# An EU provision and the national clause that transposes it (clause.equivalents) lend each other this share of
# their score, so a hit on Directive Art. 7(4) brings the Latvian law's Art. 12(9) along, and vice versa.
# Tuned on full GPU data (golden set): 0.909/0.932/0.695 → 0.932/0.955/0.716 (r@5/r@10/MRR); 0.25–0.3 is a plateau,
# lending from more than the top 10 adds noise. With it, NATIONAL_LAW_WEIGHT no longer changes the scores (kept).
EQUIV_SHARE = 0.25
EQUIV_FROM_TOP = 10      # only the strongest hits lend

# Hub correction. Some clauses are close to almost any question in meaning space: long lists such as the sanctions
# annexes' tariff tables come up for "P1 kategorijas pirotehniskie izstrādājumi … nospriegošanas sistēmas". Ranking
# by cos(q, x) − CENTER·(x · centroid) lowers what is close to everything; it is the same ranking as searching with
# q − CENTER·centroid, so it costs nothing (vector.centroids, refreshed after embedding).
# Full GPU data (rare_df 25): center 0 / 0.2 / 0.3 / 0.4 / 0.6 → MRR 0.718 / 0.711 / 0.737 / 0.738 / 0.758, but 0.6
# loses a top-5 hit (r@5 0.955 → 0.932). It does not move those tariff tables (they are not near the mean); see FULL_MATCH.
CENTER = 0.3
# A short query whose words are all rare ("autokapsēta") is a lookup: the clause that contains the word is the answer
# and the meaning model is guessing. Then word matches count LOOKUP_KEYWORD_WEIGHT instead of KEYWORD_WEIGHT.
# Full GPU data: rare_df 0 → 25 fixes "autokapsēta" with nothing lost (0.932/0.955/0.726 → 0.955/0.977/0.737 at center 0.3).
RARE_DF = 25             # a word is rare when at most this many clauses contain it (0 = off)
LOOKUP_MAX_WORDS = 3
LOOKUP_KEYWORD_WEIGHT = 1.0
# A clause that contains (nearly) the whole question — at least FULL_MATCH of its idf weight, in any word form or
# synonym — is the answer more often than a meaning hit: such clauses count FULL_MATCH_WEIGHT instead of
# KEYWORD_WEIGHT. Needed for "P1 kategorijas pirotehniskie izstrādājumi drošības jostu nospriegošanas sistēmas", where
# Art. 12(9) and Directive 7(4) match every word but meaning search returns only tariff tables (centring doesn't
# move them). Full GPU data (center 0.3, rare_df 25): see `docai eval --set full_match=…`.
# below this best similarity (question vs clause, uncentred) results are flagged weak (`weak`, a note): a hint, not a
# verdict. Golden set Nov 2026: negatives ≤ 0.49, answerable ≥ 0.51 (rare-word lookups and citations are exempt);
# `docai eval` prints the best cut for the current corpus
WEAK_SIMILARITY = 0.5
# share of the question's word weight (0 = off); needs at least 2 words. Off since the Nov 2026 eval on the full
# corpus (180 questions): 0.9 cost five questions a rank or two and gained one
FULL_MATCH = 0.0
FULL_MATCH_WEIGHT = 1.0
FULL_MATCH_MAX = 5       # only when this few clauses match that fully ("deployer AI system" matches dozens: no boost)
# …and only when the question has a rare word (df ≤ RARE_DF, synonyms included): without one, clauses that happen to
# contain all of "definition", "provider", "AI", "act" were pushed above the right answer (local MRR 0.798 → 0.734).

_LV_CHARS = set("āčēģīķļņšūž")
_LV_WORDS = {"kas", "ir", "vai", "par", "uz", "ar", "kā", "kad", "kur", "drīkst", "jā", "nav", "var", "tiesības", "likums"}
_EN_WORDS = {"what", "is", "are", "the", "can", "be", "to", "of", "for", "must", "how", "when", "who", "which", "may"}


def query_language(q: str) -> str | None:
    """Rough guess at the language of a question: 'ru' (Cyrillic), 'lv' (Latvian letters or words), 'en' (English
    function words); None when unsure, e.g. a single term."""
    low = q.lower()
    if re.search(r"[а-яё]", low):
        return "ru"
    words = set(re.findall(r"\w+", low))
    if _LV_CHARS.intersection(low) or words & _LV_WORDS:
        return "lv"
    if words & _EN_WORDS:
        return "en"
    return None


def _keep(w: str) -> bool:
    return len(w) > 2 and w not in STOP and not w.isdigit()


def _tsquery(q: str, op: str = "|") -> str | None:
    words = [w for w in re.findall(r"\w+", q.lower()) if len(w) > 2 and w not in STOP and not w.isdigit()]
    terms = list(dict.fromkeys(f"{_stem(w)}:*" if len(w) >= 5 else w for w in words))
    return f" {op} ".join(terms[:24]) or None


# ── query language (Google-like) ─────────────────────────────────────────────────────────────────────────
# free words      approximate: word forms + meaning, ranked            airbag sale consumers
# "exact phrase"  must appear as written (any case)                     "placing on the market"
# -word -"phrase" must not appear                                       -recital  -"motor vehicle"
# source:X        only that law (id or short title); -source:X drops it  source:gdpr  source:"AI Act"
# lang:lv         only that language                                    lang:en
# in:"Art. 5"     only inside that part (article, chapter, annex...)    in:"Chapter III"  in:"annex 2"
# type:recital    only that kind of text: article | recital | annex     -type:recital
_TOKEN = re.compile(r'(?P<neg>-)?(?:(?P<key>[A-Za-z]+):)?(?:"(?P<q>[^"]*)"?|(?P<w>[^\s"]+))')
KEYS = {"source": "source", "src": "source", "law": "source", "lang": "lang", "language": "lang",
        "in": "in", "within": "in", "part": "in", "type": "type", "is": "type", "kind": "type"}
TYPES = {"article": "operative", "articles": "operative", "art": "operative", "operative": "operative",
         "recital": "recital", "recitals": "recital", "annex": "annex", "annexes": "annex"}


class ParsedQuery(BaseModel):
    text: str = ""                                     # free words, for ranking
    words: list[str] = Field(default_factory=list)     # free words (lowercase, stop words dropped)
    phrases: list[str] = Field(default_factory=list)   # must contain
    exclude: list[str] = Field(default_factory=list)   # must not contain (words or phrases)
    sources: list[str] = Field(default_factory=list)
    not_sources: list[str] = Field(default_factory=list)
    langs: list[str] = Field(default_factory=list)
    parts: list[str] = Field(default_factory=list)
    not_parts: list[str] = Field(default_factory=list)
    kinds: list[str] = Field(default_factory=list)
    not_kinds: list[str] = Field(default_factory=list)


# in:art 5 / in:chapter III (unquoted) → in:"art 5"
_BARE_PART = re.compile(r'(?<!\S)(-?(?:in|within|part):)((?:art(?:icle)?|chapter|chap|section|annex|recital|title|pt|point)'
                        r'\.?)\s+([0-9IVXLC]+[a-z]?(?:\(\w+\))*)(?=\s|$)', re.I)


_ALIASES: tuple[float, dict[str, str]] = (0.0, {})
_ART_REF = re.compile(r"(?i)\b(?:art(?:icle|s?\.)?|pants|panta|статья|ст\.)\s*(\d+[a-z]?(?:[¹²³⁴⁵⁶⁷⁸⁹]+)?)\b"
                      r"|\b(\d+[a-z]?(?:[¹²³⁴⁵⁶⁷⁸⁹]+)?)\.?\s*(?:pants|panta|pantā)\b")


def law_aliases(c=None) -> dict[str, str]:
    """lower-case name → source_id for citations ('DSA', 'GDPR', 'AI Act', 'PTAL', 'eu-crd'); an alias that fits
    several sources is dropped. Cached for 10 minutes."""
    global _ALIASES
    if time.monotonic() - _ALIASES[0] < 600 and _ALIASES[1]:
        return _ALIASES[1]
    owners: dict[str, set[str]] = {}
    with (conn() if c is None else _nullctx(c)) as cc:
        rows = cc.execute("SELECT DISTINCT source_id, short_title FROM source.documents WHERE valid_to IS NULL").fetchall()
    for r in rows:
        sid, st = r["source_id"], (r["short_title"] or "")
        names = {sid, re.sub(r"^(eu|lv|lt|ee)-", "", sid), re.sub(r"^(eu|lv|lt|ee)-", "", sid).replace("-", " ")}
        if st and len(st) <= 40:
            names.add(st)
        names |= set(re.findall(r"\b[A-Z][A-Z0-9]{1,7}\b", st))                       # GDPR, PTAL, PSD2, ADR
        caps = [w for w in re.findall(r"[A-Za-z]+", re.sub(r"\(.*?\)", "", st)) if w[0].isupper()]
        if len(caps) >= 2:
            names.add("".join(w[0] for w in caps))                               # Digital Services Act → DSA
        for n in names:
            if len(n) >= 3:                     # 'EU', 'AI', 'MK' are too ambiguous on their own
                owners.setdefault(n.lower(), set()).add(sid)
    _ALIASES = (time.monotonic(), {n: next(iter(o)) for n, o in owners.items() if len(o) == 1})
    return _ALIASES[1]


class _nullctx:
    def __init__(self, c):
        self.c = c

    def __enter__(self):
        return self.c

    def __exit__(self, *a):
        return False


def cite_rewrite(q: str, aliases: dict[str, str]) -> tuple[str, str | None]:
    """'Art. 30 DSA' / 'GDPR Article 17' / 'PTAL 12. pants' → ('source:eu-dsa in:"Art. 30"', 'eu-dsa Art. 30').
    Only when the query has no operators of its own and names exactly one article and one law."""
    if not q or re.search(r"\b(source|src|law|in|within|part):", q, re.I):
        return q, None
    refs = list(_ART_REF.finditer(q))
    if len(refs) != 1:
        return q, None
    num = refs[0][1] or refs[0][2]
    rest = (q[:refs[0].start()] + " " + q[refs[0].end():])
    hits = []
    for name, sid in aliases.items():
        m = re.search(r"(?i)(?<![\w-])" + re.escape(name) + r"(?![\w-])", rest)
        if m:
            hits.append((len(name), sid, m))
    if not hits or len({h[1] for h in hits}) > 1 and len({h[1] for h in hits if h[0] == max(x[0] for x in hits)}) > 1:
        return q, None
    _, sid, m = max(hits, key=lambda h: h[0])
    left = " ".join((rest[:m.start()] + " " + rest[m.end():]).split())
    left = re.sub(r"(?i)^(of|the|under|in)\b\s*|\s*\b(of|the|under|in)$", "", left).strip(" ,.?")
    return f'source:{sid} in:"Art. {num}" {left}'.strip(), f"{sid} Art. {num}"


def parse_query(q: str) -> ParsedQuery:
    pq, free = ParsedQuery(), []
    q = _BARE_PART.sub(lambda m: f'{m[1]}"{m[2]} {m[3]}"', q or "")
    for m in _TOKEN.finditer(q):
        neg, key, val = bool(m["neg"]), m["key"], (m["q"] if m["q"] is not None else m["w"]) or ""
        val = " ".join(val.split())
        k = KEYS.get((key or "").lower())
        if key and not k:                       # 'e.g:' or 'http:' — not an operator, keep as text
            val, quoted = f"{key}:{val}", False
        else:
            quoted = m["q"] is not None
        if not val:
            continue
        if k == "source":
            (pq.not_sources if neg else pq.sources).append(val)
        elif k == "lang":
            pq.langs.append(val.lower()[:2])
        elif k == "in":
            (pq.not_parts if neg else pq.parts).append(val)
        elif k == "type" and val.lower() in TYPES:
            (pq.not_kinds if neg else pq.kinds).append(TYPES[val.lower()])
        elif neg:
            pq.exclude.append(val)
        elif quoted:
            pq.phrases.append(val)
        else:
            free.append(val)
    pq.text = " ".join(free)
    pq.words = [w for w in re.findall(r"\w+", pq.text.lower()) if len(w) > 2 and w not in STOP and not w.isdigit()]
    return pq


def _phrase_rx(p: str) -> str:
    """Whole words/phrase, any case, any whitespace between words."""
    return r"(^|[^[:alnum:]_])" + r"\s+".join(re.escape(w) for w in p.lower().split()) + r"($|[^[:alnum:]_])"


def _word_rx(w: str) -> str:
    """A word in any of its forms: starts with the stem ('consumers' → consum…)."""
    w = w.lower()
    return r"(^|[^[:alnum:]_])" + re.escape(_stem(w) if len(w) >= 5 else w)


def query_sql(pq: ParsedQuery, c, words_required: bool = False, c_alias: str = "c", d: str = "d") -> tuple[str, list]:
    """Text conditions of a parsed query (phrases, exclusions, operators) as SQL. Free words become required
    only for refinement (words_required); otherwise they rank."""
    w, p = [], []
    for ph in pq.phrases:
        w.append(f"{c_alias}.full_text ~* %s"); p.append(_phrase_rx(ph))
    if words_required:
        for x in pq.words:
            w.append(f"{c_alias}.full_text ~* %s"); p.append(_word_rx(x))
    for x in pq.exclude:
        w.append(f"{c_alias}.full_text !~* %s"); p.append(_phrase_rx(x) if " " in x else _word_rx(x))
    for vals, neg in ((pq.sources, False), (pq.not_sources, True)):
        if vals:
            ids = resolve_sources(c, vals)
            w.append(f"{'NOT ' if neg else ''}({d}.source_id = ANY(%s))"); p.append(ids)
    if pq.langs:
        w.append(f"{d}.language = ANY(%s)"); p.append(pq.langs)
    if pq.parts:
        ors = [part_sql(x, c_alias) for x in pq.parts]
        w.append("(" + " OR ".join(o[0] for o in ors) + ")"); p += [v for o in ors for v in o[1]]
    for x in pq.not_parts:
        sql, pp = part_sql(x, c_alias); w.append(f"NOT {sql}"); p += pp
    kinds = set(pq.kinds or ALL_KINDS) - set(pq.not_kinds)
    if kinds != ALL_KINDS:
        w.append(kinds_sql(c_alias)); p.append(sorted(kinds))
    return " AND ".join(w), p


def resolve_sources(c, names: list[str]) -> list[str]:
    """source:gdpr / source:"AI Act" / source:eu-ai-act → manifest ids (id or short title, then partial)."""
    out = []
    for n in names:
        rows = c.execute("""SELECT DISTINCT source_id FROM source.documents WHERE valid_to IS NULL AND
                              (lower(source_id) = lower(%s) OR lower(short_title) = lower(%s))""", (n, n)).fetchall()
        if not rows:
            like = "%" + n.replace("%", "").replace("_", "\\_") + "%"
            rows = c.execute("""SELECT DISTINCT source_id FROM source.documents WHERE valid_to IS NULL AND
                                  (source_id ILIKE %s OR short_title ILIKE %s OR title ILIKE %s)""",
                             (like, like, like)).fetchall()
        out += [r["source_id"] for r in rows] or [f"(none:{n})"]
    return out


def describe(pq: ParsedQuery) -> list[dict]:
    """How the query was understood, for the UI's chips."""
    out = []
    if pq.text:
        out.append({"kind": "words", "value": pq.text})
    out += [{"kind": "phrase", "value": x} for x in pq.phrases]
    out += [{"kind": "exclude", "value": x} for x in pq.exclude]
    out += [{"kind": "source", "value": x} for x in pq.sources]
    out += [{"kind": "not_source", "value": x} for x in pq.not_sources]
    out += [{"kind": "lang", "value": x} for x in pq.langs]
    out += [{"kind": "in", "value": x} for x in pq.parts]
    out += [{"kind": "not_in", "value": x} for x in pq.not_parts]
    out += [{"kind": "type", "value": x} for x in pq.kinds]
    out += [{"kind": "not_type", "value": x} for x in pq.not_kinds]
    return out


SNIPPET = 1200


def _snippet(text: str, query: str) -> str:
    """Up to SNIPPET chars; for long clauses the window starts at the line holding the first query word."""
    if len(text) <= SNIPPET:
        return text
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2 and w not in STOP and not w.isdigit()]
    stems = sorted({_stem(w) if len(w) >= 5 else w for w in words}, key=len, reverse=True)
    m = re.search(r"(?<!\w)(?:" + "|".join(map(re.escape, stems)) + ")", text, re.I) if stems else None
    start = 0
    if m and m.end() > SNIPPET - 200:
        nl = text.rfind("\n", 0, m.start())
        start = max(nl + 1, m.start() - 300)
    out = text[start:start + SNIPPET]
    return ("… " if start else "") + out + ("…" if start + SNIPPET < len(text) else "")


def citation(r: dict) -> str:
    page = ""
    if r.get("page_start"):
        page = f", p. {r['page_start']}" + (f"–{r['page_end']}" if r.get("page_end") and r["page_end"] != r["page_start"] else "")
    return f"{r.get('short_title') or r.get('external_id') or r.get('title', '')[:60]} {r['path']}{page}"


_centroids: dict = {"at": 0.0, "by_lang": {}}


def centroid(c, languages: list[str] | None):
    """Mean clause vector for a one-language scope, else over all languages (cached for 10 minutes)."""
    if time.monotonic() - _centroids["at"] > 600:
        have = c.execute("SELECT to_regclass('vector.centroids') IS NOT NULL AS ok").fetchone()["ok"]
        _centroids["by_lang"] = {r["language"]: r["embedding"] for r in
                                 c.execute("SELECT language, embedding FROM vector.centroids")} if have else {}
        _centroids["at"] = time.monotonic()
    lang = languages[0] if languages and len(languages) == 1 else ""
    return _centroids["by_lang"].get(lang, _centroids["by_lang"].get(""))


def _semantic_ids(c, qv, where: str, params: list, pool_n: int) -> list[tuple[int, float]]:
    """Nearest clauses by meaning, best first, with cosine similarity."""
    c.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
    c.execute("SET LOCAL hnsw.ef_search = 200")
    rows = c.execute(
        f"""WITH hits AS MATERIALIZED (
              SELECT c.id, e.embedding <=> %s AS dist
              FROM vector.embeddings e JOIN clause.clauses c ON c.id=e.clause_id
              JOIN source.documents d ON d.id=c.doc_id
              WHERE {where} ORDER BY e.embedding <=> %s LIMIT %s)
            SELECT id, dist FROM hits ORDER BY dist""",
        [qv, *params, qv, pool_n]).fetchall()
    return [(r["id"], 1 - float(r["dist"])) for r in rows]


def search(query: str, scope: Scope | None = None, mode: Literal["hybrid", "semantic", "keyword"] = "hybrid",
           level: Literal["clause", "document"] = "clause", limit: int = 10,
           collapse_languages: bool = True, client: str = "api", keyword_weight: float | None = None,
           refine: str | None = None, strictness: float = 0.0, center: float | None = None,
           rare_df: int | None = None, full_match: float | None = None) -> dict:
    """`strictness` (0..1) is how many of the free words a word match needs: 0 = any (rare words weigh most),
    1 = all. `query` understands the query language above; `refine` narrows the same results further: every word in it
    must appear (in any word form), plus its phrases, exclusions and operators.
    `keyword_weight`, `center`, `rare_df` and `full_match` override the tuned constants (`docai eval --set`)."""
    t0 = time.monotonic()
    scope = scope or Scope()
    cited = None
    try:
        query_eff, cited = cite_rewrite(query, law_aliases())
    except Exception:          # no documents table yet
        query_eff = query
    pq, rq = parse_query(query_eff), parse_query(refine or "")
    where, params = scope_sql(scope)
    # what ranks: free words, else the quoted phrases
    rank_q = pq.text or " ".join(pq.phrases)
    pool_n = max(50, limit * 5)
    ranked: dict[int, float] = {}
    matched: dict[int, list[str]] = {}
    sims: dict[int, float] = {}        # cosine similarity to the raw question (meaning hits only)
    fulls: set[int] = set()
    notes: list[str] = []
    if cited:
        notes.append(f"Read as a citation: {cited} (search source:… in:… to choose yourself).")
    lookup = False

    with conn() as c:
        for q_, req in ((pq, False), (rq, True)):
            sql, pp = query_sql(q_, c, words_required=req)
            if sql:
                where += " AND " + sql; params += pp
        if not rank_q.strip() or not (_tsquery(rank_q) or mode != "keyword"):
            # only operators (e.g. source:gdpr in:"Art. 5"): list matching clauses in document order
            for r in c.execute(f"""SELECT c.id FROM clause.clauses c JOIN source.documents d ON d.id=c.doc_id
                                   WHERE c.is_unit AND {where} ORDER BY d.source_id, d.language, c.ord LIMIT %s""",
                               [*params, pool_n]):
                ranked[r["id"]] = 1 / (60 + len(ranked))
                matched[r["id"]] = ["filter"]
            mode_used = "filter"
        else:
            mode_used = mode
        query_for_rank = rank_q
        qv = None
        syn_used: list[dict] = []
        if mode_used != "filter" and mode in ("hybrid", "semantic"):
            try:
                qv = embed.embed_query(query_for_rank)
            except embed.EmbedUnavailable as e:
                notes.append("Meaning search is offline (embedding service not reachable), so these are word "
                             f"matches only, ranked by how many of your key words they contain. Detail: {e}")
                if mode == "hybrid":
                    mode_used = "keyword"
        if mode_used != "filter" and mode in ("hybrid", "keyword") and _tsquery(query_for_rank):
            # Word matching with partial matches. Each word weighs idf² (rare words count most, so "airbags"
            # outweighs "sold" + "consumers"); a clause needs `strictness` of the total weight: 0 = any word,
            # 1 = every word. Clauses with more of the weight rank first and count more in hybrid.
            # each slot is one query word, or a run of words, with its synonyms in other languages (synonyms.yaml)
            slots = synonyms.slots(query_for_rank, _keep)
            syn_used = [{"word": x.text, "also": x.synonyms} for x in slots if x.synonyms]
            terms = [x.tsquery for x in slots]
            n_all = c.execute("SELECT count(*) AS n FROM clause.clauses WHERE is_unit").fetchone()["n"] or 1
            weights, dfs = [], []
            for t in terms:
                df = c.execute("SELECT count(*) AS n FROM clause.clauses WHERE is_unit AND tsv @@ "
                               "to_tsquery('simple', %s)", (t,)).fetchone()["n"]
                dfs.append(df)
                weights.append(math.log((n_all + 1) / (df + 1)) ** 2 if df else 0.0)
            total = sum(weights) or 1.0
            st = min(max(strictness, 0.0), 1.0)
            cover = " + ".join(["(c.tsv @@ to_tsquery('simple', %s))::int * %s::float"] * len(terms))
            cover_p = [x for t, w in zip(terms, weights) for x in (t, w)]
            rows = c.execute(
                f"""SELECT id, cover FROM (
                      SELECT c.id, ({cover}) AS cover, ts_rank_cd(c.tsv, q, 1|32) AS dens
                      FROM clause.clauses c JOIN source.documents d ON d.id=c.doc_id,
                           to_tsquery('simple', %s) q
                      WHERE c.is_unit AND c.tsv @@ q AND {where}) x
                    WHERE cover >= %s ORDER BY cover DESC, dens DESC LIMIT %s""",
                [*cover_p, (" & " if st >= 1 else " | ").join(terms), *params,
                 total * st - 1e-6, pool_n]).fetchall()
            kw = 1.0 if mode == "keyword" else (KEYWORD_WEIGHT if keyword_weight is None else keyword_weight)
            rare = RARE_DF if rare_df is None else rare_df
            if mode == "hybrid" and rare and len(slots) <= LOOKUP_MAX_WORDS and kw < LOOKUP_KEYWORD_WEIGHT \
                    and is_lookup(_own_dfs(c, slots), rare):
                kw = LOOKUP_KEYWORD_WEIGHT
                lookup = True
                notes.append("Rare term: clauses containing the exact word are listed first.")
            full = FULL_MATCH if full_match is None else full_match
            # only questions with a rare word: "definition of provider under the AI Act" is all common words
            full = full if mode == "hybrid" and len(slots) >= 2 and rare and any(0 < d <= rare for d in dfs) else 0
            fulls = {r["id"] for r in rows if full and r["cover"] / total >= full - 1e-9}
            if len(fulls) > FULL_MATCH_MAX:
                fulls = set()
            for rank, r in enumerate(rows):
                share = r["cover"] / total
                w = max(kw, FULL_MATCH_WEIGHT) if r["id"] in fulls else kw
                ranked[r["id"]] = ranked.get(r["id"], 0) + w * share / (60 + rank)
                matched.setdefault(r["id"], []).append("keyword")
        if qv is not None:
            lam = CENTER if center is None else center
            cen = centroid(c, scope.language or pq.langs) if lam else None
            sem_q = centered(qv, cen, lam)
            hits = _semantic_ids(c, sem_q, where, params, pool_n)
            if lam and hits:          # centring moves the scale: report similarity to the question as asked
                raw = c.execute("SELECT clause_id, 1 - (embedding <=> %s) AS s FROM vector.embeddings "
                                "WHERE clause_id = ANY(%s)", (qv, [h[0] for h in hits])).fetchall()
                sims.update({r["clause_id"]: float(r["s"]) for r in raw})
            else:
                sims.update(dict(hits))
            for rank, (cid, _) in enumerate(hits):
                ranked[cid] = ranked.get(cid, 0) + 1 / (60 + rank)
                matched.setdefault(cid, []).append("meaning")

        if ranked and mode_used != "filter":
            qlang = query_language(query_for_rank)
            for r in c.execute("""SELECT c.id, c.level, d.jurisdiction
                                  FROM clause.clauses c JOIN source.documents d ON d.id=c.doc_id
                                  WHERE c.id = ANY(%s)""", (list(ranked),)):
                w = RECITAL_WEIGHT if r["level"] == "recital" else 1.0
                if qlang and qlang != "en" and r["jurisdiction"] == qlang.upper():
                    w *= NATIONAL_LAW_WEIGHT        # asked in Latvian → Latvian law first
                ranked[r["id"]] *= w
            _lend_to_equivalents(c, ranked, matched, where, params)
        ids = sorted(ranked, key=ranked.get, reverse=True)
        details, sources = {}, {}
        if ids:
            for r in c.execute(
                """SELECT c.id, c.doc_id, c.path, c.level, c.label, c.heading, c.text, c.full_text, c.ancestors,
                          c.page_start, c.page_end, d.source_id, d.external_id, d.title, d.short_title, d.language,
                          d.jurisdiction, d.doc_type, d.valid_from, d.valid_to,
                          (SELECT string_agg(coalesce(a.label,'') || coalesce(' ' || a.heading, ''), ' › ' ORDER BY a.ord)
                             FROM clause.clauses a WHERE a.doc_id=c.doc_id AND a.path = ANY(c.ancestors)
                               AND a.level <> 'recitals') AS context
                   FROM clause.clauses c JOIN source.documents d ON d.id=c.doc_id WHERE c.id = ANY(%s)""",
                    (ids[: pool_n * 2],)):
                details[r["id"]] = r
            sources = links.doc_sources(c, {r["doc_id"] for r in details.values()})

    results, seen = [], set()
    for cid in ids:
        r = details.get(cid)
        if not r:
            continue
        key = (r["source_id"], r["path"]) if collapse_languages else cid
        if level == "document":
            key = (r["source_id"], r["language"]) if not collapse_languages else r["source_id"]
        if key in seen:
            continue
        seen.add(key)
        src, view = links.clause_links(sources.get(r["doc_id"]), r["doc_id"], r["id"], r["path"], r["page_start"],
                                       " ".join(x for x in (query, refine) if x))
        results.append({
            "clause_id": r["id"], "doc_id": r["doc_id"], "source_id": r["source_id"], "language": r["language"],
            "doc_title": r["title"], "short_title": r["short_title"], "jurisdiction": r["jurisdiction"],
            "doc_type": r["doc_type"], "level": r["level"], "label": r["label"],
            "path": r["path"], "heading": r["heading"], "context": r["context"],
            "text": _snippet(r["full_text"], " ".join([rank_q, rq.text, *rq.phrases])),
            "page_start": r["page_start"], "page_end": r["page_end"], "citation": citation(r),
            "score": round(ranked[cid], 5), "matched_by": matched.get(cid, []),
            "similarity": round(sims[cid], 4) if cid in sims else None,
            "source": src, "viewer_url": view,
        })
        if len(results) >= limit:
            break
    attach_equivalents(results, " ".join(x for x in (query, refine) if x))
    confidence = max((r["similarity"] for r in results if r["similarity"] is not None), default=None)
    # a clause holding (nearly) all the question's words is a real answer even when meaning is far
    # rare-word lookups and citations are answered by the words themselves
    weak = confidence is not None and confidence < WEAK_SIMILARITY and not (fulls or lookup or cited)
    if weak:
        notes.append(f"Nothing closely matches (best meaning similarity {confidence:.2f} < {WEAK_SIMILARITY}): "
                     "these may not answer the question; try other words or check the law is loaded.")

    ms = int((time.monotonic() - t0) * 1000)
    log_query(client, "search", {"query": query, "scope": scope.model_dump(mode="json", exclude_defaults=True),
                                 "mode": mode, "level": level, "limit": limit, "refine": refine},
              [r["clause_id"] for r in results], ms)
    return {"query": query, "refine": refine, "mode": mode_used, "count": len(results), "results": results,
            "confidence": confidence, "weak": weak,
            "understood": describe(pq) + [{"kind": "synonyms", "value": f"{x['word']} = " + ", ".join(x["also"])}
                                          for x in syn_used],
            "synonyms": syn_used, "refine_understood": describe(rq), "notes": notes, "ms": ms}


def _own_dfs(c, slots) -> list[int]:
    """How many clauses contain each word as typed (synonyms left out: 'autokapsēta' is rare even though its
    synonym 'apstrādes uzņēmums' is common)."""
    out = []
    for x in slots:
        toks = synonyms._W.findall(x.text.lower())
        tsq = synonyms._own_tsq(toks[0]) if len(toks) == 1 else synonyms._tsq(toks)
        out.append(c.execute("SELECT count(*) AS n FROM clause.clauses WHERE is_unit AND tsv @@ "
                             "to_tsquery('simple', %s)", (tsq,)).fetchone()["n"])
    return out


def is_lookup(dfs: list[int], rare_df: int) -> bool:
    """A few words, each found in at least one and at most `rare_df` clauses."""
    return bool(rare_df) and 0 < len(dfs) <= LOOKUP_MAX_WORDS and all(0 < df <= rare_df for df in dfs)


def centered(qv, cen, lam: float):
    """q − λ·centroid: cosine search with it ranks like cos(q, x) − λ·(x · centroid)."""
    if cen is None or not lam:
        return qv
    return (np.asarray(qv, dtype=np.float32) - lam * np.asarray(cen.to_numpy() if hasattr(cen, "to_numpy") else cen,
                                                                       dtype=np.float32)).astype(np.float32)


def _lend_to_equivalents(c, ranked: dict, matched: dict, where: str, params: list) -> None:
    if not EQUIV_SHARE or not ranked:
        return
    top = sorted(ranked, key=ranked.get, reverse=True)[:EQUIV_FROM_TOP]
    try:
        eq = equivalents.of(c, top)
    except Exception:                                  # table missing before migration 004
        return
    bonus: dict[int, float] = {}
    for src in top:
        for e in eq.get(src, []):
            bonus[e["clause_id"]] = max(bonus.get(e["clause_id"], 0.0), EQUIV_SHARE * ranked[src])
    if not bonus:
        return
    allowed = {r["id"] for r in c.execute(              # only what the scope lets this search see
        f"""SELECT c.id FROM clause.clauses c JOIN source.documents d ON d.id=c.doc_id
            WHERE c.id = ANY(%s) AND {where}""", [list(bonus), *params])}
    for cid, b in bonus.items():
        if cid in allowed:
            ranked[cid] = ranked.get(cid, 0.0) + b
            matched.setdefault(cid, []).append("equivalent")


def attach_equivalents(results: list[dict], query: str | None) -> None:
    """results[i]['equivalents']: the EU provision / national clauses this clause corresponds to, one per source
    (in the result's language when that version exists)."""
    if not results:
        return
    try:
        with conn() as c:
            eq = equivalents.of(c, [r["clause_id"] for r in results])
            all_docs = {e["doc_id"] for es in eq.values() for e in es}
            sources = links.doc_sources(c, all_docs)
    except Exception:
        return
    for r in results:
        per_source: dict[str, dict] = {}
        for e in eq.get(r["clause_id"], []):
            cur = per_source.get(e["source_id"])
            if cur is None or (e["language"] == r["language"] and cur["language"] != r["language"]):
                per_source[e["source_id"]] = e
        out = []
        for e in per_source.values():
            src, view = links.clause_links(sources.get(e["doc_id"]), e["doc_id"], e["clause_id"], e["path"],
                                           e["page_start"], query)
            out.append({"clause_id": e["clause_id"], "doc_id": e["doc_id"], "citation": citation(e), "jurisdiction": e["jurisdiction"],
                        "language": e["language"], "similarity": round(e["sim"], 3),
                        "online_url": src["online_url"], "viewer_url": view})
        r["equivalents"] = out


def log_query(client: str, tool: str, args: dict, result_ids: list[int], ms: int | None = None) -> None:
    try:
        with conn() as c:
            c.execute("INSERT INTO ops.query_log (client, tool, args, result_ids, duration_ms) VALUES (%s,%s,%s,%s,%s)",
                      (client, tool, Jsonb(args), result_ids, ms))
    except Exception:
        pass
