"""Stable clause identity and the shared clause graph.

`match_clauses` pairs the clauses of a new document version with the previous one, so a clause keeps its canonical id
when it is edited, renumbered or moved. Order of evidence: same path + same text; same text elsewhere (moved, unique on
both sides); similar text (edited, renumbered or moved); same path with other text (changed). Left over: added / deleted.
Edges (typed, with provenance and a review state) and tags hang on canonical ids, so they survive new versions.
"""
import difflib
import logging
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from .db import conn

log = logging.getLogger(__name__)

EDGE_TYPES = ("references", "annex_of", "amends", "transposes", "implements", "depends_on", "conflicts_with",
              "equivalent", "derived_from_template", "supersedes")
FUZZY_MIN = 0.85          # text similarity to treat an unmatched pair as "same clause, moved and edited"
FUZZY_MAX_PAIRS = 400_000
KIND_MAP = {"refers_to": "references", "amends": "amends", "implements": "implements", "transposes": "transposes"}


def match_clauses(old: list[dict], new: list[dict]) -> dict[str, Any]:
    """old rows: path, content_hash, canonical_id, full_text; new rows: path, content_hash, full_text.
    Returns {'pairs': {new_idx: old_idx}, 'added': [new_idx], 'deleted': [old_idx]}."""
    pairs: dict[int, int] = {}
    free_old = set(range(len(old)))
    free_new = set(range(len(new)))

    def take(ni: int, oi: int) -> None:
        pairs[ni] = oi
        free_old.discard(oi)
        free_new.discard(ni)

    # 1. same path, same text
    old_by_path = {r["path"]: i for i, r in enumerate(old)}
    for ni, r in enumerate(new):
        oi = old_by_path.get(r["path"])
        if oi is not None and oi in free_old and old[oi]["content_hash"] == r["content_hash"]:
            take(ni, oi)
    # 2. same text under another path, only when the text is unique among the unmatched on both sides
    oh: dict[str, list[int]] = {}
    nh: dict[str, list[int]] = {}
    for i in free_old:
        oh.setdefault(old[i]["content_hash"], []).append(i)
    for i in free_new:
        nh.setdefault(new[i]["content_hash"], []).append(i)
    for h, nis in nh.items():
        ois = oh.get(h, [])
        if len(nis) == 1 and len(ois) == 1:
            take(nis[0], ois[0])
    # 3. similar text (edited, possibly renumbered or moved); a shared path breaks ties; skipped on huge leftovers
    if len(free_new) * len(free_old) <= FUZZY_MAX_PAIRS:
        cands = []
        for ni in free_new:
            a = new[ni]["full_text"]
            if len(a) < 40:
                continue
            for oi in free_old:
                b = old[oi]["full_text"]
                if len(b) < 40 or min(len(a), len(b)) / max(len(a), len(b)) < FUZZY_MIN:
                    continue
                sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
                if sm.real_quick_ratio() >= FUZZY_MIN and sm.quick_ratio() >= FUZZY_MIN and sm.ratio() >= FUZZY_MIN:
                    cands.append((sm.ratio() + (0.05 if old[oi]["path"] == new[ni]["path"] else 0), ni, oi))
        for _, ni, oi in sorted(cands, reverse=True):
            if ni in free_new and oi in free_old:
                take(ni, oi)
    # 4. same path, text changed beyond recognition
    for ni in sorted(free_new):
        oi = old_by_path.get(new[ni]["path"])
        if oi is not None and oi in free_old:
            take(ni, oi)
    return {"pairs": pairs, "added": sorted(free_new), "deleted": sorted(free_old)}


def assign_canonical(c, source_id: str, language: str, rows: list[dict], prev_doc_id: int | None) -> dict:
    """Set rows[i]['canonical_id'] (and 'moved_from') by matching against the previous version. Creates canonical
    rows for new clauses and retires those that vanished. Returns the unit-level diff keyed by canonical id."""
    old: list[dict] = []
    if prev_doc_id:
        old = c.execute("""SELECT canonical_id, path, content_hash, full_text, is_unit FROM clause.clauses
                           WHERE doc_id=%s AND canonical_id IS NOT NULL ORDER BY ord""", (prev_doc_id,)).fetchall()
    m = match_clauses(old, rows)
    for ni, oi in m["pairs"].items():
        rows[ni]["canonical_id"] = old[oi]["canonical_id"]
        rows[ni]["moved_from"] = old[oi]["path"] if old[oi]["path"] != rows[ni]["path"] else None
    fresh = [uuid.uuid4() for _ in m["added"]]
    for ni, u in zip(m["added"], fresh):
        rows[ni]["canonical_id"] = u
        rows[ni]["moved_from"] = None
    if fresh:
        with c.cursor() as cur:
            cur.executemany("INSERT INTO clause.canonical (id, source_id, language) VALUES (%s,%s,%s)",
                            [(u, source_id, language) for u in fresh])
    gone = [old[oi]["canonical_id"] for oi in m["deleted"]]
    if gone:
        c.execute("UPDATE clause.canonical SET retired_at=now() WHERE id = ANY(%s) AND retired_at IS NULL", (gone,))
    revived = [rows[ni]["canonical_id"] for ni in m["pairs"]]
    if revived and old:
        c.execute("UPDATE clause.canonical SET retired_at=NULL WHERE id = ANY(%s) AND retired_at IS NOT NULL", (revived,))

    diff: dict[str, list] = {"added": [], "removed": [], "changed": [], "moved": []}
    for ni in m["added"]:
        if rows[ni]["is_unit"]:
            diff["added"].append(rows[ni]["path"])
    for oi in m["deleted"]:
        if old[oi]["is_unit"]:
            diff["removed"].append(old[oi]["path"])
    for ni, oi in m["pairs"].items():
        r, o = rows[ni], old[oi]
        if not (r["is_unit"] or o["is_unit"]):
            continue
        edited = r["content_hash"] != o["content_hash"]
        if edited:
            diff["changed"].append(r["path"])
        if o["path"] != r["path"]:
            diff["moved"].append({"from": o["path"], "to": r["path"], "edited": edited,
                                  "canonical_id": str(r["canonical_id"])})
    for k in ("added", "removed", "changed"):
        diff[k].sort()
    diff["moved"].sort(key=lambda x: x["to"])
    return diff


# ── edges ──
def sync_parser_edges(c, doc_id: int, rows: list[dict], refs: list[dict]) -> None:
    """Parser references of this version become edges on canonical ids; edges the new version no longer has are closed."""
    by_path = {r["path"]: r["canonical_id"] for r in rows}
    wanted = {}
    for r in refs:
        cid = by_path.get(r.get("from_path"))
        if cid:
            wanted[(cid, KIND_MAP.get(r.get("kind", "refers_to"), "references"), r["celex"], r.get("to_path") or "")] = 1
    if wanted:
        with c.cursor() as cur:
            cur.executemany("""INSERT INTO clause.edges (from_canonical, type, to_external, to_path, provenance, status,
                                                         valid_from_doc)
                               VALUES (%s,%s,%s,NULLIF(%s,''),'parser','confirmed',%s)
                               ON CONFLICT (from_canonical, type, coalesce(to_canonical, '00000000-0000-0000-0000-000000000000'),
                                            coalesce(to_external, ''), coalesce(to_path, ''))
                               DO UPDATE SET valid_to_doc = NULL""",
                            [(f, t, e, p, doc_id) for (f, t, e, p) in wanted])
    canon = list(by_path.values())
    keep = [k for k in wanted]
    c.execute("""UPDATE clause.edges SET valid_to_doc=%s
                 WHERE provenance='parser' AND valid_to_doc IS NULL AND from_canonical = ANY(%s)
                   AND NOT ((from_canonical, type, to_external, coalesce(to_path, '')) IN (
                            SELECT * FROM unnest(%s::uuid[], %s::text[], %s::text[], %s::text[])))""",
              (doc_id, canon, [k[0] for k in keep], [k[1] for k in keep], [k[2] for k in keep], [k[3] for k in keep]))


def resolve_edges(c, doc_id: int | None = None) -> int:
    """Edges to a loaded act (to_external + to_path) get the target's canonical id, in the source clause's language
    (falling back to any current language)."""
    r = c.execute("""
        WITH tgt AS (
          SELECT DISTINCT ON (e.id) e.id AS eid, k.canonical_id
          FROM clause.edges e
          JOIN clause.clauses f ON f.canonical_id = e.from_canonical
          JOIN source.documents fd ON fd.id = f.doc_id AND fd.valid_to IS NULL
          JOIN source.documents td ON (td.external_id = e.to_external OR td.meta->>'celex' = e.to_external)
                                  AND td.valid_to IS NULL
          JOIN clause.clauses k ON k.doc_id = td.id AND k.path = e.to_path
          WHERE e.to_canonical IS NULL AND e.to_path IS NOT NULL AND k.canonical_id IS NOT NULL
            AND (%(doc)s::bigint IS NULL OR f.doc_id = %(doc)s OR td.id = %(doc)s)
          ORDER BY e.id, (td.language = fd.language) DESC, td.language)
        UPDATE clause.edges e SET to_canonical = tgt.canonical_id
        FROM tgt WHERE e.id = tgt.eid
          AND NOT EXISTS (SELECT 1 FROM clause.edges x WHERE x.from_canonical = e.from_canonical AND x.type = e.type
                          AND x.to_canonical = tgt.canonical_id)""", {"doc": doc_id})
    return r.rowcount or 0


def upsert_edge(c, from_c, to_c, type_: str, provenance: str, confidence: float | None = None,
                status: str = "proposed", meta: dict | None = None, to_external: str | None = None) -> None:
    """Insert an edge; an existing edge keeps its status (a rejected or confirmed edge is never reset)."""
    if type_ not in EDGE_TYPES:
        raise ValueError(f"unknown edge type {type_}")
    c.execute("""INSERT INTO clause.edges (from_canonical, to_canonical, to_external, type, provenance, confidence, status,
                                           meta)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                 ON CONFLICT (from_canonical, type, coalesce(to_canonical, '00000000-0000-0000-0000-000000000000'),
                              coalesce(to_external, ''), coalesce(to_path, ''))
                 DO UPDATE SET confidence = EXCLUDED.confidence""",
              (from_c, to_c, to_external, type_, provenance, confidence, status, Jsonb(meta or {})))


def _node(c, kind: str, ref: str, source_id: str, language: str = "") -> str:
    """Canonical id of a template / generated-document node, created on first use."""
    r = c.execute("""INSERT INTO clause.canonical (source_id, language, kind, ref) VALUES (%s,%s,%s,%s)
                     ON CONFLICT (kind, ref) WHERE ref IS NOT NULL DO UPDATE SET ref = EXCLUDED.ref RETURNING id""",
                  (source_id, language, kind, ref)).fetchone()
    return r["id"]


def link_template(c, template_id: str, language: str, clause_ids: list[int]) -> None:
    """Template depends_on the clauses of its legal basis (authored: confirmed)."""
    node = _node(c, "template", template_id, f"template:{template_id}", language)
    for cid in _canon_of(c, clause_ids):
        upsert_edge(c, node, cid, "depends_on", "human", None, "confirmed")


def link_generated(c, gen_id: int, template_id: str, clause_ids: list[int]) -> None:
    """A draft is derived_from_template and depends_on every clause it cites."""
    node = _node(c, "generated", str(gen_id), f"generated:{gen_id}")
    tmpl = _node(c, "template", template_id, f"template:{template_id}")
    upsert_edge(c, node, tmpl, "derived_from_template", "parser", None, "confirmed")
    for cid in _canon_of(c, clause_ids):
        upsert_edge(c, node, cid, "depends_on", "parser", None, "confirmed")


def _canon_of(c, clause_ids: list[int]) -> list:
    if not clause_ids:
        return []
    return [r["canonical_id"] for r in c.execute(
        "SELECT DISTINCT canonical_id FROM clause.clauses WHERE id = ANY(%s) AND canonical_id IS NOT NULL", (clause_ids,))]


# ── reading ──
def _label(c, ids: list) -> dict:
    """Canonical id → {source_id, path, title, kind} from the newest stored version (or the node itself)."""
    out: dict = {}
    if not ids:
        return out
    for r in c.execute("""SELECT DISTINCT ON (k.id) k.id, k.kind, k.source_id, k.ref, k.language, k.retired_at,
                                 cl.id AS clause_id, cl.path, cl.heading, d.title, d.short_title, d.rev, d.valid_to
                          FROM clause.canonical k
                          LEFT JOIN clause.clauses cl ON cl.canonical_id = k.id
                          LEFT JOIN source.documents d ON d.id = cl.doc_id
                          WHERE k.id = ANY(%s) ORDER BY k.id, d.rev DESC NULLS LAST""", (ids,)):
        out[r["id"]] = {"canonical_id": str(r["id"]), "kind": r["kind"], "source_id": r["source_id"], "ref": r["ref"],
                        "language": r["language"], "path": r["path"], "heading": r["heading"], "clause_id": r["clause_id"],
                        "title": r["short_title"] or r["title"], "retired": r["retired_at"] is not None}
    return out


def _edge_row(r: dict, labels: dict) -> dict:
    return {"id": r["id"], "type": r["type"], "status": r["status"], "provenance": r["provenance"],
            "confidence": r["confidence"], "confirmed_by": r["confirmed_by"],
            "from": labels.get(r["from_canonical"]) or {"canonical_id": str(r["from_canonical"])},
            "to": labels.get(r["to_canonical"]) if r["to_canonical"] else
                  {"external": r["to_external"], "path": r["to_path"]}}


def canonical_for(c, clause_id: int | None = None, canonical_id: str | None = None):
    if canonical_id:
        return uuid.UUID(str(canonical_id))
    r = c.execute("SELECT canonical_id FROM clause.clauses WHERE id=%s", (clause_id,)).fetchone()
    if not r or not r["canonical_id"]:
        raise LookupError(f"clause {clause_id} has no canonical id (run migration 010)")
    return r["canonical_id"]


def list_edges(clause_id: int | None = None, canonical_id: str | None = None, type: str | None = None,
               status: str | None = None, direction: str = "both", limit: int = 200) -> list[dict]:
    with conn() as c:
        k = canonical_for(c, clause_id, canonical_id) if (clause_id or canonical_id) else None
        rows = c.execute(
            """SELECT * FROM clause.edges e WHERE (%(k)s::uuid IS NULL OR
                      (%(dir)s <> 'in' AND e.from_canonical = %(k)s) OR (%(dir)s <> 'out' AND e.to_canonical = %(k)s))
                 AND (%(t)s::text IS NULL OR e.type = %(t)s) AND (%(s)s::text IS NULL OR e.status = %(s)s)
                 AND e.valid_to_doc IS NULL
               ORDER BY e.created_at DESC LIMIT %(n)s""",
            {"k": k, "dir": direction, "t": type, "s": status, "n": limit}).fetchall()
        ids = list({x for r in rows for x in (r["from_canonical"], r["to_canonical"]) if x})
        labels = _label(c, ids)
    return [_edge_row(r, labels) for r in rows]


def get_graph(clause_id: int | None = None, canonical_id: str | None = None, depth: int = 1,
              types: list[str] | None = None, include_rejected: bool = False) -> dict:
    """Breadth-first neighbourhood of a clause (both directions) up to `depth` hops (max 3)."""
    depth = max(1, min(depth, 3))
    with conn() as c:
        start = canonical_for(c, clause_id, canonical_id)
        seen, frontier, edges = {start}, {start}, {}
        for _ in range(depth):
            if not frontier:
                break
            rows = c.execute(
                """SELECT * FROM clause.edges e WHERE (e.from_canonical = ANY(%(f)s) OR e.to_canonical = ANY(%(f)s))
                     AND e.valid_to_doc IS NULL AND (%(t)s::text[] IS NULL OR e.type = ANY(%(t)s))
                     AND (%(rej)s OR e.status <> 'rejected') LIMIT 2000""",
                {"f": list(frontier), "t": types, "rej": include_rejected}).fetchall()
            frontier = set()
            for r in rows:
                edges[r["id"]] = r
                for x in (r["from_canonical"], r["to_canonical"]):
                    if x and x not in seen:
                        seen.add(x)
                        frontier.add(x)
        labels = _label(c, list(seen))
    return {"root": str(start), "nodes": list(labels.values()), "edges": [_edge_row(r, labels) for r in edges.values()]}


def review_edge(edge_id: int, status: str, reviewer: str = "claude") -> dict:
    if status not in ("confirmed", "rejected", "proposed"):
        raise ValueError("status must be confirmed, rejected or proposed")
    with conn() as c:
        r = c.execute("""UPDATE clause.edges SET status=%s, confirmed_by=%s, confirmed_at=now() WHERE id=%s
                         RETURNING id, type, status, confirmed_by""", (status, reviewer, edge_id)).fetchone()
    if not r:
        raise LookupError(f"edge {edge_id} not found")
    return r


def add_edge(from_clause_id: int, to_clause_id: int, type: str, created_by: str = "claude",
             provenance: str = "ai", confidence: float | None = None) -> dict:
    """Propose an edge between two clauses (AI) or record one (human, status confirmed)."""
    if provenance not in ("ai", "human"):
        raise ValueError("provenance must be ai or human")
    with conn() as c:
        a, b = canonical_for(c, from_clause_id), canonical_for(c, to_clause_id)
        upsert_edge(c, a, b, type, provenance, confidence, "confirmed" if provenance == "human" else "proposed",
                    {"created_by": created_by})
        if provenance == "human":
            c.execute("""UPDATE clause.edges SET confirmed_by=%s, confirmed_at=now() WHERE from_canonical=%s
                         AND to_canonical=%s AND type=%s""", (created_by, a, b, type))
    return {"from": str(a), "to": str(b), "type": type}


# ── tags ──
def list_vocabulary() -> list[dict]:
    with conn() as c:
        return c.execute("""SELECT v.id, v.term, v.definition, v.owner,
                                   (SELECT count(*) FROM clause.tags t WHERE t.term_id = v.id AND t.status='confirmed') AS clauses
                            FROM clause.vocabulary v ORDER BY v.term""").fetchall()


def add_term(term: str, definition: str | None = None, owner: str | None = None) -> dict:
    with conn() as c:
        return c.execute("""INSERT INTO clause.vocabulary (term, definition, owner) VALUES (%s,%s,%s)
                            ON CONFLICT (term) DO UPDATE SET definition = coalesce(EXCLUDED.definition, clause.vocabulary.definition)
                            RETURNING id, term, definition, owner""", (term.strip(), definition, owner)).fetchone()


def tag_clause(clause_id: int, term: str, status: str = "proposed", by: str = "claude") -> dict:
    """AI tags with status 'proposed'; a lawyer confirms ('confirmed') or rejects. Unknown terms are not invented:
    add them to the vocabulary first."""
    if status not in ("proposed", "confirmed", "rejected"):
        raise ValueError("status must be proposed, confirmed or rejected")
    with conn() as c:
        t = c.execute("SELECT id FROM clause.vocabulary WHERE term=%s", (term.strip(),)).fetchone()
        if not t:
            raise LookupError(f"term {term!r} is not in the vocabulary (add_term first)")
        k = canonical_for(c, clause_id)
        confirm = status != "proposed"
        c.execute("""INSERT INTO clause.tags (canonical_id, term_id, status, proposed_by, confirmed_by, confirmed_at)
                     VALUES (%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END)
                     ON CONFLICT (canonical_id, term_id) DO UPDATE SET status = EXCLUDED.status,
                       confirmed_by = EXCLUDED.confirmed_by, confirmed_at = EXCLUDED.confirmed_at""",
                  (k, t["id"], status, by, by if confirm else None, confirm))
    return {"canonical_id": str(k), "term": term, "status": status}


def clause_tags(clause_id: int) -> list[dict]:
    with conn() as c:
        k = canonical_for(c, clause_id)
        return c.execute("""SELECT v.term, t.status, t.proposed_by, t.confirmed_by FROM clause.tags t
                            JOIN clause.vocabulary v ON v.id = t.term_id WHERE t.canonical_id=%s ORDER BY v.term""",
                         (k,)).fetchall()


def clauses_with_tag(term: str, status: str = "confirmed", limit: int = 100) -> list[dict]:
    """Current clauses carrying a tag."""
    with conn() as c:
        return c.execute("""SELECT cl.id AS clause_id, cl.path, d.source_id, d.language, d.short_title, t.status
                            FROM clause.tags t JOIN clause.vocabulary v ON v.id = t.term_id
                            JOIN clause.clauses cl ON cl.canonical_id = t.canonical_id
                            JOIN source.documents d ON d.id = cl.doc_id AND d.valid_to IS NULL
                            WHERE v.term=%s AND (%s::text IS NULL OR t.status=%s) ORDER BY d.source_id, cl.ord LIMIT %s""",
                         (term, status, status, limit)).fetchall()


def clause_history(clause_id: int | None = None, canonical_id: str | None = None) -> list[dict]:
    """Every version of one clause (by canonical id): doc rev, path then, text hash, whether it moved."""
    with conn() as c:
        k = canonical_for(c, clause_id, canonical_id)
        return c.execute("""SELECT d.rev, d.id AS doc_id, d.change_kind, d.effective_from, d.observed_from, cl.id AS clause_id,
                                   cl.path, cl.moved_from, cl.content_hash, left(cl.full_text, 400) AS text
                            FROM clause.clauses cl JOIN source.documents d ON d.id = cl.doc_id
                            WHERE cl.canonical_id=%s ORDER BY d.rev DESC""", (k,)).fetchall()
