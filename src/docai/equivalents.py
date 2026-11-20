"""Clause-level equivalents between a national law and the EU acts it transposes.

The national law already says, document-wide, which directives it transposes (`clause.references`, kind 'transposes',
from likumi.lv). This finds, for each national clause, the EU provision it implements: the nearest clause by meaning
in the EU act's text **in the same language** (LV law ↔ the LV version of the directive), kept only when it is close
and clearly better than the runner-up in that act. The match is then copied to the act's other languages by path.

Thresholds were checked by hand on the pyrotechnics law ↔ Directive 2013/29/EU (Art. 12(9) ↔ Art. 7(4): 0.866, margin
0.125) and the consumer rights law ↔ Directive 2011/83/EU (Art. 1 pt 3 'patērētājs' ↔ Art. 2(1): 0.798, 0.049);
ambiguous neighbours (e.g. Art. 12(3), margin 0.009, nearest is the wrong paragraph) fall out on the margin.
`docai equivalents --check` prints the pairs so they can be re-checked after changing the model or thresholds.
"""
import logging

from . import graph
from .db import conn

log = logging.getLogger(__name__)

MIN_SIM = 0.78
MIN_MARGIN = 0.045
METHOD = "embedding"

# national docs that transpose a loaded EU act, with that act's current doc in the national doc's language
PAIRS_SQL = """
SELECT DISTINCT nd.id AS nat_doc, ed.id AS eu_doc, ed.source_id AS eu_source
FROM source.documents nd
JOIN clause.clauses rc ON rc.doc_id = nd.id
JOIN clause.references r ON r.from_clause_id = rc.id AND r.kind = 'transposes'
JOIN source.documents ed ON (ed.external_id = r.to_external_id OR ed.meta->>'celex' = r.to_external_id)
                         AND ed.valid_to IS NULL AND ed.language = nd.language AND ed.id <> nd.id
WHERE nd.valid_to IS NULL AND (nd.id = %(doc)s OR ed.id = %(doc)s OR %(doc)s IS NULL)"""

MATCH_SQL = """
SELECT a.id AS nat_id, t.id AS eu_id, t.path AS eu_path, t.sim
FROM clause.clauses a JOIN vector.embeddings ea ON ea.clause_id = a.id
CROSS JOIN LATERAL (
    SELECT cb.id, cb.path, 1 - (e.embedding <=> ea.embedding) AS sim
    FROM clause.clauses cb JOIN vector.embeddings e ON e.clause_id = cb.id
    WHERE cb.doc_id = %(eu)s AND cb.level <> 'recital' AND cb.path NOT LIKE 'Recital%%'
    ORDER BY e.embedding <=> ea.embedding LIMIT 2) t
WHERE a.doc_id = %(nat)s AND a.is_unit AND a.path NOT LIKE 'EU references%%'"""


def _best(c, nat_doc: int, eu_doc: int) -> list[dict]:
    """Nearest EU clause per national clause, kept when close and clearly ahead of the runner-up."""
    top: dict[int, list[dict]] = {}
    for r in c.execute(MATCH_SQL, {"nat": nat_doc, "eu": eu_doc}):
        top.setdefault(r["nat_id"], []).append(r)
    out = []
    for nat_id, rs in top.items():
        rs.sort(key=lambda r: -r["sim"])
        margin = rs[0]["sim"] - (rs[1]["sim"] if len(rs) > 1 else 0.0)
        if rs[0]["sim"] >= MIN_SIM and margin >= MIN_MARGIN:
            out.append(rs[0])
    return out


def _write_edges(c, nat_doc: int, eu_ids: list[int], fwd: list[tuple]) -> None:
    """Mirror the matches as `equivalent` graph edges (proposed, provenance embedding) between canonical ids. Earlier
    proposed edges for this pair are replaced; confirmed or rejected ones are left alone."""
    try:
        with c.transaction():
            c.execute("""DELETE FROM clause.edges e WHERE e.type='equivalent' AND e.provenance='embedding'
                           AND e.status='proposed'
                           AND e.from_canonical IN (SELECT canonical_id FROM clause.clauses WHERE doc_id=%s)
                           AND e.to_canonical IN (SELECT canonical_id FROM clause.clauses WHERE id = ANY(%s))""",
                      (nat_doc, eu_ids))
            canon = {r["id"]: r["canonical_id"] for r in c.execute(
                "SELECT id, canonical_id FROM clause.clauses WHERE canonical_id IS NOT NULL AND (doc_id=%s OR id = ANY(%s))",
                (nat_doc, eu_ids))}
            for a, b, sim in fwd:
                if a in canon and b in canon:
                    graph.upsert_edge(c, canon[a], canon[b], "equivalent", "embedding", float(sim), "proposed",
                                      {"method": METHOD})
    except Exception as e:                       # migration 010 not applied yet
        log.warning("equivalent edges not written: %s", e)


def build(doc_id: int | None = None) -> dict:
    """(Re)build equivalents for every national doc ↔ transposed EU act pair touching `doc_id` (all when None).
    Needs both sides embedded; pairs without vectors simply produce nothing."""
    out = {"pairs": 0, "equivalents": 0}
    with conn() as c:
        c.execute("SET LOCAL hnsw.ef_search = 100")
        for p in c.execute(PAIRS_SQL, {"doc": doc_id}).fetchall():
            matches = _best(c, p["nat_doc"], p["eu_doc"])
            # all current language versions of the EU act, by path, so EN results link to the LV law too
            versions = c.execute("""SELECT cl.id, cl.path FROM clause.clauses cl JOIN source.documents d ON d.id = cl.doc_id
                                    WHERE d.source_id = %s AND d.valid_to IS NULL""", (p["eu_source"],)).fetchall()
            by_path: dict[str, list[int]] = {}
            for v in versions:
                by_path.setdefault(v["path"], []).append(v["id"])
            eu_ids = [v["id"] for v in versions]
            c.execute("""DELETE FROM clause.equivalents WHERE (clause_id IN (SELECT id FROM clause.clauses WHERE doc_id=%s)
                         AND equivalent_id = ANY(%s)) OR (equivalent_id IN (SELECT id FROM clause.clauses WHERE doc_id=%s)
                         AND clause_id = ANY(%s))""", (p["nat_doc"], eu_ids, p["nat_doc"], eu_ids))
            rows, fwd = [], []
            for m in matches:
                for eid in by_path.get(m["eu_path"], [m["eu_id"]]):
                    rows += [(m["nat_id"], eid, m["sim"]), (eid, m["nat_id"], m["sim"])]
                    fwd.append((m["nat_id"], eid, m["sim"]))
            _write_edges(c, p["nat_doc"], eu_ids, fwd)
            if rows:
                with c.cursor() as cur:
                    cur.executemany("""INSERT INTO clause.equivalents (clause_id, equivalent_id, sim, method)
                                       VALUES (%s,%s,%s,'embedding') ON CONFLICT (clause_id, equivalent_id)
                                       DO UPDATE SET sim = EXCLUDED.sim""", rows)
            out["pairs"] += 1
            out["equivalents"] += len(matches)
    return out


def check(source_id: str | None = None) -> list[dict]:
    """Stored pairs (national side first) for eyeballing."""
    with conn() as c:
        return c.execute(
            """SELECT nd.source_id AS national, a.path AS national_path, ed.source_id AS eu, ed.language,
                      b.path AS eu_path, round(q.sim::numeric, 3) AS sim
               FROM clause.equivalents q
               JOIN clause.clauses a ON a.id = q.clause_id JOIN source.documents nd ON nd.id = a.doc_id
               JOIN clause.clauses b ON b.id = q.equivalent_id JOIN source.documents ed ON ed.id = b.doc_id
               WHERE nd.jurisdiction <> 'EU' AND ed.jurisdiction = 'EU' AND nd.valid_to IS NULL AND ed.valid_to IS NULL
                 AND ed.language = nd.language AND (%s::text IS NULL OR nd.source_id = %s)
               ORDER BY nd.source_id, a.ord""", (source_id, source_id)).fetchall()


def of(c, clause_ids) -> dict[int, list[dict]]:
    """Equivalents of many clauses at once: {clause_id: [{clause_id, doc_id, source_id, path, jurisdiction,
    language, short_title, sim}]}, best first."""
    ids = sorted({int(i) for i in clause_ids})
    if not ids:
        return {}
    out: dict[int, list[dict]] = {}
    for r in c.execute(
            """SELECT q.clause_id AS of_id, b.id AS clause_id, b.doc_id, d.source_id, b.path, d.jurisdiction, d.language,
                      d.short_title, d.title, b.page_start, q.sim
               FROM clause.equivalents q JOIN clause.clauses b ON b.id = q.equivalent_id
               JOIN source.documents d ON d.id = b.doc_id
               WHERE q.clause_id = ANY(%s) AND d.valid_to IS NULL ORDER BY q.sim DESC""", (ids,)):
        out.setdefault(r["of_id"], []).append(dict(r))
    return out
