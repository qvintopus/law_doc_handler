"""The functions behind both front doors (MCP for Claude, REST for web apps)."""
import re
from datetime import datetime, timezone
from typing import Literal

from . import links
from .crawl import state
from .db import conn
from .search import Scope, citation, log_query, scope_sql, search  # noqa: F401  (re-export)

MAX_CHARS = 60_000


def _resolve_doc(c, doc_id: int | None, source_id: str | None, language: str | None) -> dict:
    if doc_id:
        d = c.execute("SELECT * FROM source.documents WHERE id=%s", (doc_id,)).fetchone()
    else:
        d = c.execute("""SELECT * FROM source.documents WHERE source_id=%s AND valid_to IS NULL
                         ORDER BY (language = %s) DESC, language LIMIT 1""", (source_id, language or "en")).fetchone()
    if not d:
        raise LookupError(f"document not found (doc_id={doc_id}, source_id={source_id}, language={language})")
    return d


def _doc_meta(d: dict) -> dict:
    return {k: d[k] for k in ("id", "source_id", "external_id", "eli", "title", "short_title", "jurisdiction",
                              "doc_type", "language", "valid_from", "valid_to", "page_count", "tags",
                              "rev", "official_version", "effective_from", "effective_to",
                              "observed_from", "observed_to", "change_kind")} | {"version": f"v{d['rev']}"}


def list_documents(scope: Scope | None = None) -> list[dict]:
    scope = scope or Scope()
    where, params = scope_sql(scope.model_copy(update={"within": [], "exclude_clause_ids": [], "exclude_paths": []}),
                              c="d", d="d")
    with conn() as c:
        rows = c.execute(
            f"""SELECT d.*, (SELECT summary FROM source.summaries s WHERE s.doc_id=d.id AND s.path='') AS summary,
                       (SELECT count(*) FROM clause.clauses x WHERE x.doc_id=d.id) AS clauses,
                       (SELECT count(*) FROM clause.clauses x JOIN vector.embeddings e ON e.clause_id=x.id
                         WHERE x.doc_id=d.id) AS embedded
                FROM source.documents d WHERE {where} ORDER BY d.source_id, d.language""", params).fetchall()
        sources = links.doc_sources(c, [r["id"] for r in rows])
    return [{**_doc_meta(r), "clauses": r["clauses"], "embedded": r["embedded"], "summary": r["summary"],
             "source": links.public(sources.get(r["id"], {})), "viewer_url": links.viewer(r["id"])}
            for r in rows]


def list_versions(doc_id: int | None = None, source_id: str | None = None, language: str | None = None) -> dict:
    """Every stored version of one document (same source + language), newest first. rev = docai's own counter;
    official_version = the publisher's marker when it discloses one; change_kind says how it arose
    (official_amendment | silent_change = text moved without a new official version | reparse | initial).
    in_force = effective dates cover today. Snapshot hash/ref/fetched_at identify the crawled bytes."""
    with conn() as c:
        d = _resolve_doc(c, doc_id, source_id, language)
        rows = c.execute(
            """SELECT d.id AS doc_id, d.rev, d.official_version, d.change_kind, d.effective_from, d.effective_to,
                      d.observed_from, d.observed_to, d.valid_to IS NULL AS current, d.content_hash AS structure_hash,
                      d.page_count, s.id AS snapshot_id, s.fetched_at, s.content_hash AS snapshot_hash, s.file_ref,
                      (SELECT diff FROM crawl.changes ch WHERE ch.new_document_id = d.id ORDER BY ch.id DESC LIMIT 1) AS diff,
                      (SELECT count(*) FROM clause.clauses x WHERE x.doc_id = d.id) AS clauses
               FROM source.documents d LEFT JOIN crawl.snapshots s ON s.id = d.html_snapshot_id
               WHERE d.source_id=%s AND d.language=%s ORDER BY d.rev DESC""", (d["source_id"], d["language"])).fetchall()
    today = datetime.now(timezone.utc).date()
    out = []
    for r in rows:
        diff = r.pop("diff") or {}
        r["version"] = f"v{r['rev']}"
        r["in_force"] = (r["effective_from"] is None or r["effective_from"] <= today) and \
                        (r["effective_to"] is None or r["effective_to"] > today)
        r["changes"] = {k: len(diff.get(k, [])) for k in ("added", "removed", "changed")} if diff else None
        out.append(r)
    return {"source_id": d["source_id"], "language": d["language"], "versions": out}


def get_document(doc_id: int | None = None, source_id: str | None = None, language: str | None = None,
                 part: Literal["meta", "toc", "full"] = "toc", from_path: str | None = None,
                 max_chars: int = MAX_CHARS) -> dict:
    """meta = metadata; toc = chapters/sections/articles/annexes with headings and pages;
    full = article-level text, paged by max_chars (continue with `next_path`)."""
    with conn() as c:
        d = _resolve_doc(c, doc_id, source_id, language)
        out = {"document": _doc_meta(d), "source": _source(c, d["id"]), "viewer_url": links.viewer(d["id"])}
        if part == "meta":
            return out
        if part == "toc":
            out["toc"] = c.execute(
                """SELECT path, level, label, heading, page_start FROM clause.clauses
                   WHERE doc_id=%s AND level IN ('title','part','chapter','section','article','annex','recitals')
                   ORDER BY ord""", (d["id"],)).fetchall()
            return out
        start_ord = 0
        if from_path:
            r = c.execute("SELECT ord FROM clause.clauses WHERE doc_id=%s AND path=%s", (d["id"], from_path)).fetchone()
            start_ord = r["ord"] if r else 0
        rows = c.execute(
            """SELECT path, label, heading, full_text, page_start FROM clause.clauses
               WHERE doc_id=%s AND ord >= %s AND (level IN ('article','annex','recital')) ORDER BY ord""",
            (d["id"], start_ord)).fetchall()
        parts, total, next_path = [], 0, None
        for r in rows:
            block = f"## {r['label'] or r['path']}{' — ' + r['heading'] if r['heading'] else ''}\n{r['full_text']}"
            if total + len(block) > max_chars and parts:
                next_path = r["path"]
                break
            parts.append(block)
            total += len(block)
        out["text"] = "\n\n".join(parts)
        out["next_path"] = next_path
        return out


def _source(c, doc_id: int) -> dict:
    return links.public(links.doc_sources(c, [doc_id]).get(doc_id, {}))


ANCHOR_LEVELS = {"article", "recital", "annex"}


def get_reader_view(doc_id: int) -> dict:
    """Everything the web reader needs to show one whole document: metadata, provenance, the other language
    versions, and every clause in document order (own text only; nesting from depth)."""
    with conn() as c:
        d = _resolve_doc(c, doc_id, None, None)
        par = c.execute("""SELECT id AS doc_id, language FROM source.documents
                           WHERE source_id=%s AND id<>%s AND (valid_to IS NULL OR valid_to = %s)
                           ORDER BY (valid_to IS NULL) DESC, language""",
                        (d["source_id"], d["id"], d["valid_to"])).fetchall()
        rows = c.execute("""SELECT id, parent_id, path, level, label, heading, text, cardinality(ancestors) AS depth,
                                  page_start, page_end, is_unit FROM clause.clauses WHERE doc_id=%s ORDER BY ord""",
                         (d["id"],)).fetchall()
        src = _source(c, d["id"])
        from . import equivalents
        try:
            eq = equivalents.of(c, [r["id"] for r in rows if r["is_unit"]])
        except Exception:
            eq = {}
    from .search import citation
    for r in rows:   # EU provision ↔ national clause, one per source, preferring this document's language
        per: dict[str, dict] = {}
        for e in eq.get(r["id"], []):
            if e["source_id"] not in per or (e["language"] == d["language"] and per[e["source_id"]]["language"] != d["language"]):
                per[e["source_id"]] = e
        r["equivalents"] = [{"clause_id": e["clause_id"], "doc_id": e["doc_id"], "citation": citation(e),
                             "jurisdiction": e["jurisdiction"]} for e in per.values()]
    seen, parallel = set(), []
    for p in par:
        if p["language"] not in seen and p["language"] != d["language"]:
            seen.add(p["language"])
            parallel.append(p)
    for r in rows:   # anchor on the official page (EUR-Lex art_5, likumi.lv p5) for "open online" at this clause
        r["anchor"] = links.anchor(src.get("site") or "", r["path"]) if r["level"] in ANCHOR_LEVELS else None
    return {"document": {**_doc_meta(d), "version_label": d["version_label"]}, "source": src,
            "parallel": parallel, "clauses": rows}


def clause_in_doc(doc_id: int, path: str) -> dict:
    """Same path in another document (language switch keeps the reading position)."""
    with conn() as c:
        r = c.execute("SELECT id FROM clause.clauses WHERE doc_id=%s AND path=%s", (doc_id, path)).fetchone()
    return {"clause_id": r["id"] if r else None}


def get_pages(doc_id: int | None = None, source_id: str | None = None, language: str | None = None,
              page_from: int = 1, page_to: int | None = None) -> dict:
    page_to = page_to or page_from
    if page_to - page_from > 20:
        page_to = page_from + 20
    with conn() as c:
        d = _resolve_doc(c, doc_id, source_id, language)
        pages = c.execute("SELECT page_no, text FROM source.pages WHERE doc_id=%s AND page_no BETWEEN %s AND %s ORDER BY page_no",
                          (d["id"], page_from, page_to)).fetchall()
        pdf = c.execute("SELECT u.url FROM crawl.snapshots s JOIN crawl.urls u ON u.id=s.url_id WHERE s.id=%s",
                        (d["pdf_snapshot_id"],)).fetchone() if d["pdf_snapshot_id"] else None
        src = _source(c, d["id"])
    return {"document": _doc_meta(d), "pdf_url": pdf["url"] if pdf else None, "source": src,
            "pages": [{**p, "pdf_page_url": f"{src['pdf_file_url']}#page={p['page_no']}" if src.get("pdf_file_url")
                       else None} for p in pages]}


SUP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


def path_variants(path: str) -> list[str]:
    """'Art. 4.1' → also 'Art. 4¹' (Latvian inserted article); 'Art. 5 (1)(a)' → 'Art. 5(1)(a)'."""
    p = re.sub(r"\s+\(", "(", path.strip())
    out = [p]
    sup = re.sub(r"(?<=\d)\.(\d+)(?=$|[()\s])", lambda m: m[1].translate(SUP), p)
    if sup != p:
        out.append(sup)
    return out


def get_clauses(paths: list[str] | None = None, clause_ids: list[int] | None = None, doc_id: int | None = None,
                source_id: str | None = None, language: str | None = None, include_children: bool = True) -> list[dict]:
    """Exact lookup by path ('Art. 5(1)(a)') within one document, or by clause ids from search results."""
    with conn() as c:
        if clause_ids:
            rows = c.execute(
                """SELECT c.*, d.source_id, d.external_id, d.title, d.short_title, d.language FROM clause.clauses c
                   JOIN source.documents d ON d.id=c.doc_id WHERE c.id = ANY(%s) ORDER BY c.doc_id, c.ord""",
                (clause_ids,)).fetchall()
        else:
            d = _resolve_doc(c, doc_id, source_id, language)
            q = """SELECT c.*, d.source_id, d.external_id, d.title, d.short_title, d.language FROM clause.clauses c
                   JOIN source.documents d ON d.id=c.doc_id WHERE c.doc_id=%s AND c.path = ANY(%s) ORDER BY c.ord"""
            rows = c.execute(q, (d["id"], paths or [])).fetchall()
            found = {r["path"] for r in rows}
            alt = [v for p in (paths or []) if p not in found for v in path_variants(p)[1:]]
            if alt:   # only when the exact path is missing: 'Art. 4.1' → 'Art. 4¹'
                rows += c.execute(q, (d["id"], alt)).fetchall()
        sources = links.doc_sources(c, {r["doc_id"] for r in rows})
    log_query("tool", "get_clauses", {"paths": paths, "clause_ids": clause_ids, "source_id": source_id},
              [r["id"] for r in rows])
    return [{"clause_id": r["id"], "doc_id": r["doc_id"], "source_id": r["source_id"], "language": r["language"],
             "path": r["path"], "level": r["level"], "label": r["label"], "heading": r["heading"],
             "text": r["full_text"] if include_children else r["text"], "ancestors": r["ancestors"],
             "page_start": r["page_start"], "page_end": r["page_end"], "citation": citation(r),
             **dict(zip(("source", "viewer_url"), links.clause_links(sources.get(r["doc_id"]), r["doc_id"], r["id"],
                                                                    r["path"], r["page_start"])))}
            for r in rows]


def get_context(clause_id: int) -> dict:
    """A clause with its containers (headings), siblings, children and the defined terms it uses."""
    with conn() as c:
        x = c.execute("SELECT * FROM clause.clauses WHERE id=%s", (clause_id,)).fetchone()
        if not x:
            raise LookupError(f"clause {clause_id} not found")
        anc = c.execute("""SELECT id, path, level, label, heading, text FROM clause.clauses
                           WHERE doc_id=%s AND path = ANY(%s) ORDER BY ord""", (x["doc_id"], x["ancestors"])).fetchall()
        sib = c.execute("""SELECT id, path, label, left(full_text, 160) AS preview FROM clause.clauses
                           WHERE parent_id IS NOT DISTINCT FROM %s AND doc_id=%s ORDER BY ord""",
                        (x["parent_id"], x["doc_id"])).fetchall()
        kids = c.execute("""SELECT id, path, label, left(full_text, 160) AS preview FROM clause.clauses
                            WHERE parent_id=%s ORDER BY ord""", (clause_id,)).fetchall()
        defs = c.execute(
            """SELECT df.term, cl.path, cl.text FROM clause.definitions df JOIN clause.clauses cl ON cl.id=df.clause_id
               WHERE df.doc_id=%s AND df.clause_id <> %s AND position(lower(df.term) in lower(%s)) > 0
               ORDER BY length(df.term) DESC LIMIT 15""", (x["doc_id"], clause_id, x["full_text"])).fetchall()
        d = c.execute("SELECT * FROM source.documents WHERE id=%s", (x["doc_id"],)).fetchone()
        parallel = c.execute(
            """SELECT cl.id AS clause_id, cl.doc_id, d.language FROM clause.clauses cl JOIN source.documents d ON d.id=cl.doc_id
               WHERE d.source_id=%s AND d.valid_to IS NULL AND cl.path=%s AND cl.id<>%s ORDER BY d.language""",
            (d["source_id"], x["path"], clause_id)).fetchall()
        srcs = links.doc_sources(c, [x["doc_id"], *[p["doc_id"] for p in parallel]])
        src, view = links.clause_links(srcs.get(x["doc_id"]), x["doc_id"], x["id"], x["path"], x["page_start"])
        for p in parallel:
            p["viewer_url"] = links.viewer(p["doc_id"], p["clause_id"])
    info = {"clause_id": x["id"], "language": d["language"]}
    from .search import attach_equivalents
    attach_equivalents([info], None)
    return {"clause": {k: x[k] for k in ("id", "doc_id", "path", "level", "label", "heading", "full_text",
                                          "page_start", "page_end")},
            "citation": citation({**x, "short_title": d["short_title"], "title": d["title"],
                                  "external_id": d["external_id"]}),
            "jurisdiction": d["jurisdiction"], "language": d["language"],
            "source": src, "viewer_url": view,
            "equivalents": info.get("equivalents", []), "parallel": parallel,
            "ancestors": anc, "siblings": sib, "children": kids, "definitions_used": defs}


def get_definition(term: str, scope: Scope | None = None, limit: int = 8) -> list[dict]:
    """Definitions of `term` and of its synonyms in other languages ('consumer' also finds 'patērētājs').
    Order: closest wording, then national law before EU acts, then the term's own language; each EU definition
    once (in the term's language when loaded in it)."""
    from . import synonyms
    scope = scope or Scope()
    where, params = scope_sql(scope, c="cl", d="d")
    terms = [t.lower() for t in synonyms.expand(term)][:20]
    with conn() as c:
        rows = c.execute(
            f"""SELECT df.term, (SELECT max(similarity(df.term_norm, t)) FROM unnest(%s::text[]) t) AS sim,
                       similarity(df.term_norm, %s) AS own,
                       cl.id AS clause_id, cl.doc_id, cl.path, cl.text, cl.page_start, cl.page_end,
                       d.source_id, d.short_title, d.title, d.external_id, d.language, d.jurisdiction
                FROM clause.definitions df JOIN clause.clauses cl ON cl.id=df.clause_id
                JOIN source.documents d ON d.id=df.doc_id
                WHERE EXISTS (SELECT 1 FROM unnest(%s::text[]) t
                              WHERE df.term_norm %% t OR df.term_norm LIKE '%%' || t || '%%') AND {where}
                ORDER BY sim DESC LIMIT 200""", [terms, terms[0], terms, *params]).fetchall()
        # closest wording, national before EU, then the wording as typed (so its language) first
        rows.sort(key=lambda r: (-round(r["sim"], 2), r["jurisdiction"] == "EU", -round(r["own"], 2)))
        out, seen = [], set()
        for r in rows:
            key = (r["source_id"], r["path"])
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
            if len(out) >= limit:
                break
        sources = links.doc_sources(c, {r["doc_id"] for r in out})
    res = []
    for r in out:
        src, view = links.clause_links(sources.get(r["doc_id"]), r["doc_id"], r["clause_id"], r["path"], r["page_start"])
        res.append({"term": r["term"], "similarity": round(r["sim"], 2), "clause_id": r["clause_id"],
                    "citation": citation(r), "text": r["text"], "source_id": r["source_id"],
                    "jurisdiction": r["jurisdiction"], "language": r["language"], "path": r["path"],
                    "page_start": r["page_start"], "source": src, "viewer_url": view})
    return res


# ── crawl state & change review ──
def crawl_status(source_id: str | None = None) -> dict:
    rows = state.status_by_source()
    if source_id:
        rows = [r for r in rows if r["source"] == source_id]
    return {"now": datetime.now(timezone.utc), "sources": rows, "problems": state.problem_urls(source_id)}


def list_changes(review_status: str | None = "new", source_id: str | None = None, limit: int = 50) -> list[dict]:
    with conn() as c:
        return c.execute(
            """SELECT id, source_id, language, detected_at, review_status, old_document_id, new_document_id,
                      change_kind, old_official, new_official, jsonb_array_length(diff->'added') AS added, jsonb_array_length(diff->'changed') AS changed,
                      jsonb_array_length(diff->'removed') AS removed,
                      jsonb_array_length(coalesce(diff->'moved', '[]'::jsonb)) AS moved
               FROM crawl.changes WHERE (%s::text IS NULL OR review_status=%s) AND (%s::text IS NULL OR source_id=%s)
               ORDER BY detected_at DESC LIMIT %s""",
            (review_status, review_status, source_id, source_id, limit)).fetchall()


def get_diff(change_id: int, max_items: int = 30) -> dict:
    with conn() as c:
        ch = c.execute("SELECT * FROM crawl.changes WHERE id=%s", (change_id,)).fetchone()
        if not ch:
            raise LookupError(f"change {change_id} not found")
        items = []
        moved = {m["to"]: m for m in ch["diff"].get("moved", [])}      # new path → {from, edited}
        for kind in ("changed", "added", "removed", "moved"):
            for entry in ch["diff"].get(kind, [])[:max_items]:
                path = entry["to"] if kind == "moved" else entry
                old_path = entry["from"] if kind == "moved" else moved.get(path, {}).get("from", path)
                if kind == "moved" and entry["edited"]:
                    continue                                             # shown as changed, with moved_from
                old = c.execute("SELECT full_text FROM clause.clauses WHERE doc_id=%s AND path=%s",
                                (ch["old_document_id"], old_path)).fetchone() if kind != "added" else None
                new = c.execute("SELECT full_text FROM clause.clauses WHERE doc_id=%s AND path=%s",
                                (ch["new_document_id"], path)).fetchone() if kind != "removed" else None
                items.append({"kind": kind, "path": path, "old": old and old["full_text"], "new": new and new["full_text"],
                              **({"moved_from": old_path} if old_path != path else {})})
    return {"change": {k: ch[k] for k in ("id", "source_id", "language", "detected_at", "review_status")}, "items": items}


def mark_change(change_id: int, review_status: Literal["seen", "accepted", "ignored"], reviewer: str = "claude") -> dict:
    with conn() as c:
        r = c.execute("""UPDATE crawl.changes SET review_status=%s, reviewed_by=%s, reviewed_at=now()
                         WHERE id=%s RETURNING id, review_status""", (review_status, reviewer, change_id)).fetchone()
    if not r:
        raise LookupError(f"change {change_id} not found")
    return r


# ── references, summaries, collections ──
def get_references(source_id: str | None = None, clause_id: int | None = None,
                   direction: Literal["out", "in"] = "out") -> list[dict]:
    """out: acts this source/clause refers to or transposes (resolved to loaded sources when present).
    in: loaded documents that refer to / transpose the given source (e.g. which LV laws implement an EU act)."""
    with conn() as c:
        if direction == "out":
            return c.execute(
                """SELECT r.kind, fc.path AS from_path, fd.source_id AS from_source, r.to_external_id, r.to_path,
                          (SELECT string_agg(DISTINCT td.source_id, ',') FROM source.documents td
                            WHERE td.external_id = r.to_external_id AND td.valid_to IS NULL) AS loaded_as
                   FROM clause.references r JOIN clause.clauses fc ON fc.id=r.from_clause_id
                   JOIN source.documents fd ON fd.id=fc.doc_id
                   WHERE fd.valid_to IS NULL AND (%s::text IS NULL OR fd.source_id=%s) AND (%s::bigint IS NULL OR fc.id=%s)
                   ORDER BY fd.source_id, r.to_external_id""", (source_id, source_id, clause_id, clause_id)).fetchall()
        ext = c.execute("SELECT DISTINCT external_id FROM source.documents WHERE source_id=%s", (source_id,)).fetchall()
        return c.execute(
            """SELECT r.kind, fd.source_id AS from_source, fd.title, fc.path AS from_path, r.to_external_id
               FROM clause.references r JOIN clause.clauses fc ON fc.id=r.from_clause_id
               JOIN source.documents fd ON fd.id=fc.doc_id
               WHERE fd.valid_to IS NULL AND r.to_external_id = ANY(%s) ORDER BY fd.source_id""",
            ([e["external_id"] for e in ext],)).fetchall()


def save_summary(summary: str, source_id: str | None = None, doc_id: int | None = None, path: str = "",
                 language: str | None = None, model: str | None = None) -> dict:
    """Store a short summary of a document ('' path) or one of its parts (e.g. 'Chapter III')."""
    with conn() as c:
        d = _resolve_doc(c, doc_id, source_id, language)
        c.execute("""INSERT INTO source.summaries (doc_id, path, summary, model) VALUES (%s,%s,%s,%s)
                     ON CONFLICT (doc_id, path) DO UPDATE SET summary=EXCLUDED.summary, model=EXCLUDED.model,
                     created_at=now()""", (d["id"], path, summary, model))
    return {"doc_id": d["id"], "path": path, "saved": True}


def get_summaries(source_id: str | None = None, doc_id: int | None = None) -> list[dict]:
    with conn() as c:
        return c.execute(
            """SELECT d.source_id, d.language, s.path, s.summary, s.model, s.created_at FROM source.summaries s
               JOIN source.documents d ON d.id=s.doc_id
               WHERE d.valid_to IS NULL AND (%s::text IS NULL OR d.source_id=%s) AND (%s::bigint IS NULL OR d.id=%s)
               ORDER BY d.source_id, s.path""", (source_id, source_id, doc_id, doc_id)).fetchall()


def save_collection(collection_id: str, name: str, source_ids: list[str], description: str | None = None) -> dict:
    """Create/replace a named set of sources, usable as scope.collection in any search."""
    with conn() as c:
        c.execute("""INSERT INTO source.collections (id, name, description) VALUES (%s,%s,%s)
                     ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, description=EXCLUDED.description""",
                  (collection_id, name, description))
        c.execute("DELETE FROM source.collection_documents WHERE collection_id=%s", (collection_id,))
        known = {r["id"] for r in c.execute("SELECT id FROM crawl.sources WHERE id = ANY(%s)", (source_ids,))}
        for s in source_ids:
            if s in known:
                c.execute("INSERT INTO source.collection_documents VALUES (%s,%s)", (collection_id, s))
    return {"id": collection_id, "sources": sorted(known), "unknown": sorted(set(source_ids) - known)}


def list_collections() -> list[dict]:
    with conn() as c:
        return c.execute("""SELECT c.id, c.name, c.description, array_agg(cd.source_id ORDER BY cd.source_id)
                              FILTER (WHERE cd.source_id IS NOT NULL) AS sources
                            FROM source.collections c LEFT JOIN source.collection_documents cd ON cd.collection_id=c.id
                            GROUP BY c.id ORDER BY c.id""").fetchall()
