"""Alerts and watch-lists. On every new document version, each changed or removed clause that something depends on
(templates, generated drafts, other clauses via the graph) or that sits on a watch-list becomes an alert with old/new
text, effective date, provenance and the affected items. A lawyer reviews it and adds the impact note."""
import json
import logging
import uuid

from psycopg.types.json import Jsonb

from . import links
from .db import conn

log = logging.getLogger(__name__)

# Reverse traversal: who depends on this clause (templates, drafts, clauses) up to DEPTH hops.
DEPENDENT_TYPES = ("depends_on", "derived_from_template")
# One hop either way: the same rule elsewhere (national transposition / EU source) is affected too.
LINK_TYPES = ("transposes", "implements", "equivalent", "amends", "references")
DEPTH = 3


def affected(c, canonical_id) -> dict:
    """Nodes reached from a clause: dependents (depth 3, incoming depends_on/derived_from_template) and linked clauses
    (one hop, any direction). Rejected edges and closed (valid_to_doc) edges are ignored."""
    seen, frontier, out = {canonical_id}, {canonical_id}, {}
    for _ in range(DEPTH):
        if not frontier:
            break
        nxt = set()
        for r in c.execute("""SELECT from_canonical AS n, type FROM clause.edges WHERE to_canonical = ANY(%s)
                              AND type = ANY(%s) AND status <> 'rejected' AND valid_to_doc IS NULL""",
                           (list(frontier), list(DEPENDENT_TYPES))):
            if r["n"] not in seen:
                seen.add(r["n"])
                nxt.add(r["n"])
                out[r["n"]] = r["type"]
        frontier = nxt
    for r in c.execute("""SELECT CASE WHEN from_canonical = %(k)s THEN to_canonical ELSE from_canonical END AS n, type
                          FROM clause.edges WHERE (from_canonical = %(k)s OR to_canonical = %(k)s)
                          AND type = ANY(%(t)s) AND status <> 'rejected' AND valid_to_doc IS NULL""",
                       {"k": canonical_id, "t": list(LINK_TYPES)}):
        if r["n"] and r["n"] not in seen:
            seen.add(r["n"])
            out[r["n"]] = r["type"]
    templates, generated, clauses = [], [], []
    if out:
        for r in c.execute("""SELECT k.id, k.kind, k.ref, k.source_id,
                                     (SELECT path FROM clause.clauses x WHERE x.canonical_id = k.id
                                      ORDER BY x.id DESC LIMIT 1) AS path
                              FROM clause.canonical k WHERE k.id = ANY(%s)""", (list(out),)):
            if r["kind"] == "template":
                templates.append(r["ref"])
            elif r["kind"] == "generated":
                generated.append(int(r["ref"]))
            else:
                clauses.append({"canonical_id": str(r["id"]), "source_id": r["source_id"], "path": r["path"],
                                "via": out[r["id"]]})
    return {"templates": sorted(set(templates)), "generated": sorted(set(generated)), "clauses": clauses}


def _watching(c, canonical_id, source_id: str) -> list[int]:
    return [r["watchlist_id"] for r in c.execute(
        """SELECT DISTINCT watchlist_id FROM ops.watchlist_items WHERE canonical_id = %s OR source_id = %s""",
        (canonical_id, source_id))]


def generate(c, change_id: int) -> int:
    """Create alerts for one crawl.changes row (inside the ingest transaction). Returns how many."""
    ch = c.execute("SELECT * FROM crawl.changes WHERE id=%s", (change_id,)).fetchone()
    if not ch:
        return 0
    diff = ch["diff"]
    new_doc = c.execute("SELECT effective_from, change_kind FROM source.documents WHERE id=%s",
                        (ch["new_document_id"],)).fetchone()
    src = json.loads(json.dumps(links.public(links.doc_sources(c, [ch["new_document_id"]]).get(ch["new_document_id"], {})),
                                default=str))
    moved = {m["to"]: m["from"] for m in diff.get("moved", [])}
    items = [("changed", p, moved.get(p, p)) for p in diff.get("changed", [])]
    items += [("removed", p, p) for p in diff.get("removed", [])]
    n = 0
    for kind, path, old_path in items:
        doc = ch["old_document_id"] if kind == "removed" else ch["new_document_id"]
        cl = c.execute("SELECT canonical_id, full_text FROM clause.clauses WHERE doc_id=%s AND path=%s",
                       (doc, path)).fetchone()
        if not cl or not cl["canonical_id"]:
            continue
        aff = affected(c, cl["canonical_id"])
        watch = _watching(c, cl["canonical_id"], ch["source_id"])
        if not (aff["templates"] or aff["generated"] or aff["clauses"] or watch):
            continue
        old = c.execute("SELECT full_text FROM clause.clauses WHERE doc_id=%s AND path=%s",
                        (ch["old_document_id"], old_path)).fetchone()
        c.execute("""INSERT INTO ops.alerts (change_id, canonical_id, kind, source_id, language, path, old_text, new_text,
                         effective_from, change_kind, source, affected_templates, affected_generated, affected_clauses,
                         watchlists)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                  (change_id, cl["canonical_id"], kind, ch["source_id"], ch["language"], path, old and old["full_text"],
                   None if kind == "removed" else cl["full_text"], new_doc["effective_from"], ch["change_kind"],
                   Jsonb(src), aff["templates"], aff["generated"], Jsonb(aff["clauses"]), watch))
        n += 1
    return n


def list_alerts(review_status: str | None = "new", source_id: str | None = None, template_id: str | None = None,
                limit: int = 50) -> list[dict]:
    with conn() as c:
        return c.execute(
            """SELECT * FROM ops.alerts WHERE (%(s)s::text IS NULL OR review_status=%(s)s)
                 AND (%(src)s::text IS NULL OR source_id=%(src)s) AND (%(t)s::text IS NULL OR %(t)s = ANY(affected_templates))
               ORDER BY created_at DESC, id LIMIT %(n)s""",
            {"s": review_status, "src": source_id, "t": template_id, "n": limit}).fetchall()


def get_alert(alert_id: int) -> dict:
    with conn() as c:
        a = c.execute("SELECT * FROM ops.alerts WHERE id=%s", (alert_id,)).fetchone()
    if not a:
        raise LookupError(f"alert {alert_id} not found")
    return a


def review_alert(alert_id: int, status: str, impact_note: str | None = None, reviewer: str = "claude") -> dict:
    if status not in ("new", "confirmed", "dismissed"):
        raise ValueError("status must be new, confirmed or dismissed")
    with conn() as c:
        r = c.execute("""UPDATE ops.alerts SET review_status=%s, impact_note=coalesce(%s, impact_note), reviewed_by=%s,
                         reviewed_at=now() WHERE id=%s RETURNING id, review_status, impact_note, reviewed_by""",
                      (status, impact_note, reviewer, alert_id)).fetchone()
    if not r:
        raise LookupError(f"alert {alert_id} not found")
    return r


# ── watch-lists ──
def create_watchlist(name: str, owner: str | None = None) -> dict:
    with conn() as c:
        return c.execute("INSERT INTO ops.watchlists (name, owner) VALUES (%s,%s) RETURNING id, name, owner",
                         (name, owner)).fetchone()


def list_watchlists() -> list[dict]:
    with conn() as c:
        return c.execute("""SELECT w.*, (SELECT count(*) FROM ops.watchlist_items i WHERE i.watchlist_id = w.id) AS items
                            FROM ops.watchlists w ORDER BY w.id""").fetchall()


def get_watchlist(watchlist_id: int) -> dict:
    with conn() as c:
        w = c.execute("SELECT * FROM ops.watchlists WHERE id=%s", (watchlist_id,)).fetchone()
        if not w:
            raise LookupError(f"watchlist {watchlist_id} not found")
        w["items"] = c.execute(
            """SELECT i.id, i.source_id, i.canonical_id, i.note,
                      (SELECT path FROM clause.clauses x WHERE x.canonical_id = i.canonical_id ORDER BY x.id DESC LIMIT 1) AS path
               FROM ops.watchlist_items i WHERE i.watchlist_id=%s ORDER BY i.id""", (watchlist_id,)).fetchall()
    return w


def add_watch_item(watchlist_id: int, clause_id: int | None = None, source_id: str | None = None,
                   note: str | None = None) -> dict:
    """Watch one clause (by its stable id) or every clause of a source."""
    if not (clause_id or source_id):
        raise ValueError("give clause_id or source_id")
    with conn() as c:
        k = None
        if clause_id:
            r = c.execute("SELECT canonical_id FROM clause.clauses WHERE id=%s", (clause_id,)).fetchone()
            if not r or not r["canonical_id"]:
                raise LookupError(f"clause {clause_id} has no canonical id")
            k = r["canonical_id"]
        if not c.execute("SELECT 1 FROM ops.watchlists WHERE id=%s", (watchlist_id,)).fetchone():
            raise LookupError(f"watchlist {watchlist_id} not found")
        r = c.execute("""INSERT INTO ops.watchlist_items (watchlist_id, canonical_id, source_id, note) VALUES (%s,%s,%s,%s)
                         ON CONFLICT DO NOTHING RETURNING id""", (watchlist_id, k, source_id, note)).fetchone()
    return {"watchlist_id": watchlist_id, "item_id": r and r["id"], "canonical_id": str(k) if k else None,
            "source_id": source_id}


def remove_watch_item(item_id: int) -> dict:
    with conn() as c:
        r = c.execute("DELETE FROM ops.watchlist_items WHERE id=%s RETURNING id", (item_id,)).fetchone()
    if not r:
        raise LookupError(f"item {item_id} not found")
    return {"removed": item_id}


def delete_watchlist(watchlist_id: int) -> dict:
    with conn() as c:
        if not c.execute("DELETE FROM ops.watchlists WHERE id=%s RETURNING id", (watchlist_id,)).fetchone():
            raise LookupError(f"watchlist {watchlist_id} not found")
    return {"deleted": watchlist_id}
