"""Scope filter + hybrid search (keyword ∪ meaning, merged with reciprocal rank fusion).

The scope is applied as a SQL WHERE before ranking, identically in every mode, so `within`
and `exclude` are guarantees, not post-filters.
"""
import re
import time
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from . import embed, links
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
    as_of: date | None = Field(None, description="read the law as it stood on this date; default = current")


def scope_sql(s: Scope, c: str = "c", d: str = "d") -> tuple[str, list]:
    w, p = [], []
    if s.as_of:
        w.append(f"({d}.valid_from IS NULL OR {d}.valid_from <= %s) AND ({d}.valid_to IS NULL OR {d}.valid_to > %s)")
        p += [s.as_of, s.as_of]
    else:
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
                conds.append(f"({c}.path = %s OR %s = ANY({c}.ancestors) OR {c}.path LIKE %s)")
                p += [x.path, x.path, x.path + "#%"]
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
        w.append(f"NOT ({c}.path = %s OR %s = ANY({c}.ancestors))")
        p += [path, path]
    return " AND ".join(w), p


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
KEYWORD_WEIGHT = 0.15    # hybrid: keyword (all terms must match) counts less than meaning; tuned with `docai eval`


def _tsquery(q: str, op: str = "|") -> str | None:
    words = [w for w in re.findall(r"\w+", q.lower()) if len(w) > 2 and w not in STOP and not w.isdigit()]
    terms = list(dict.fromkeys(f"{_stem(w)}:*" if len(w) >= 5 else w for w in words))
    return f" {op} ".join(terms[:24]) or None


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


def search(query: str, scope: Scope | None = None, mode: Literal["hybrid", "semantic", "keyword"] = "hybrid",
           level: Literal["clause", "document"] = "clause", limit: int = 10,
           collapse_languages: bool = True, client: str = "api", keyword_weight: float | None = None) -> dict:
    t0 = time.monotonic()
    scope = scope or Scope()
    where, params = scope_sql(scope)
    pool_n = max(50, limit * 5)
    ranked: dict[int, float] = {}
    matched: dict[int, list[str]] = {}
    notes: list[str] = []

    with conn() as c:
        if mode in ("hybrid", "keyword") and _tsquery(query):
            # all terms first (precise); in hybrid, loosen to any term only for pure keyword mode
            rows = []
            for op in (("&", "|") if mode == "keyword" else ("&",)):
                rows = c.execute(
                    f"""SELECT c.id FROM clause.clauses c JOIN source.documents d ON d.id=c.doc_id,
                               to_tsquery('simple', %s) q
                        WHERE c.is_unit AND c.tsv @@ q AND {where}
                        ORDER BY ts_rank_cd(c.tsv, q, 1|32) DESC LIMIT %s""",
                    [_tsquery(query, op), *params, pool_n]).fetchall()
                if len(rows) >= 3:
                    break
            kw = 1.0 if mode == "keyword" else (KEYWORD_WEIGHT if keyword_weight is None else keyword_weight)
            for rank, r in enumerate(rows):
                ranked[r["id"]] = ranked.get(r["id"], 0) + kw / (60 + rank)
                matched.setdefault(r["id"], []).append("keyword")
        if mode in ("hybrid", "semantic"):
            try:
                qv = embed.embed_query(query)
                c.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                c.execute("SET LOCAL hnsw.ef_search = 200")
                rows = c.execute(
                    f"""WITH hits AS MATERIALIZED (
                          SELECT c.id, e.embedding <=> %s AS dist
                          FROM vector.embeddings e JOIN clause.clauses c ON c.id=e.clause_id
                          JOIN source.documents d ON d.id=c.doc_id
                          WHERE {where} ORDER BY e.embedding <=> %s LIMIT %s)
                        SELECT id FROM hits ORDER BY dist""",
                    [qv, *params, qv, pool_n]).fetchall()
                for rank, r in enumerate(rows):
                    ranked[r["id"]] = ranked.get(r["id"], 0) + 1 / (60 + rank)
                    matched.setdefault(r["id"], []).append("meaning")
            except embed.EmbedUnavailable as e:
                notes.append(f"semantic search unavailable, keyword only: {e}")

        if ranked and RECITAL_WEIGHT != 1:
            for r in c.execute("SELECT id FROM clause.clauses WHERE id = ANY(%s) AND level='recital'", (list(ranked),)):
                ranked[r["id"]] *= RECITAL_WEIGHT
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
                                       query)
        results.append({
            "clause_id": r["id"], "doc_id": r["doc_id"], "source_id": r["source_id"], "language": r["language"],
            "doc_title": r["title"], "short_title": r["short_title"], "jurisdiction": r["jurisdiction"],
            "doc_type": r["doc_type"], "level": r["level"], "label": r["label"],
            "path": r["path"], "heading": r["heading"], "context": r["context"],
            "text": _snippet(r["full_text"], query),
            "page_start": r["page_start"], "page_end": r["page_end"], "citation": citation(r),
            "score": round(ranked[cid], 5), "matched_by": matched.get(cid, []),
            "source": src, "viewer_url": view,
        })
        if len(results) >= limit:
            break

    ms = int((time.monotonic() - t0) * 1000)
    log_query(client, "search", {"query": query, "scope": scope.model_dump(mode="json", exclude_defaults=True),
                                 "mode": mode, "level": level, "limit": limit},
              [r["clause_id"] for r in results], ms)
    return {"query": query, "mode": mode, "count": len(results), "results": results, "notes": notes, "ms": ms}


def log_query(client: str, tool: str, args: dict, result_ids: list[int], ms: int | None = None) -> None:
    try:
        with conn() as c:
            c.execute("INSERT INTO ops.query_log (client, tool, args, result_ids, duration_ms) VALUES (%s,%s,%s,%s,%s)",
                      (client, tool, Jsonb(args), result_ids, ms))
    except Exception:
        pass
