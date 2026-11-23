"""`docai ingest`: manifest entry → fetch (crawl state) → parse → new version if changed → pages → embed.

Every step is skipped when its input did not change:
  URL not due / 304 / same content hash  → no snapshot, no parse
  same parsed structure hash             → no new document version
  same clause text (by hash)             → embedding copied, not recomputed
"""
import logging
import re
from datetime import date
from pathlib import Path

import yaml
from psycopg.types.json import Jsonb

from . import alerts, embed, files, graph
from .config import settings
from .crawl import discover, state
from .crawl.browser import fetcher_for
from .crawl.fetcher import Fetcher
from .crawl.urls import normalize
from .db import conn
from .model import flatten, structure_hash
from .pages import map_pages, pdf_pages
from .sites import get_reader

log = logging.getLogger(__name__)

DEF_HEADING = re.compile(r"definit|definīc|apibrėž|mõist|определ|termin", re.I)
DEF_TERM = re.compile(r"^\s*[‘'“\"«„]([^’'”\"»“]{1,100})[’'”\"»“]")    # EU: ‘deployer’ means …
DEF_DASH = re.compile(r"^\s*([^—–:;]{2,90}?)\s+[—–]\s")                  # LV: patērētājs — fiziskā persona …


def load_manifest(path: Path | None = None, discovered: bool = True) -> list[dict]:
    """sources.yaml, plus the pages `mode: crawl` sources found (crawl.discovered) unless discovered=False."""
    p = path or settings().manifest
    data = yaml.safe_load(Path(p).read_text()) or {}
    entries = data.get("sources", data) if isinstance(data, dict) else data
    ids = [e["id"] for e in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate source ids in manifest")
    if discovered and any(e.get("mode") in ("crawl", "manual") for e in entries):
        try:
            entries = entries + [k for k in discover.children(entries) if k["id"] not in set(ids)]
        except Exception as e:                  # no database (tests, first run): manifest only
            log.debug("discovered sources not loaded: %s", e)
    return entries


def entry_for_url(url: str, source_id: str | None = None, create: bool = True) -> dict | None:
    """The source a captured page belongs to: by id, by its URL (manifest or discovered), or as a new child of
    the crawl source whose site it is on (only recorded when `create`)."""
    entries = load_manifest()
    if source_id:
        return next((e for e in entries if e["id"] == source_id), None)
    n = normalize(url)
    for e in entries:
        if e.get("url") and normalize(e["url"]) == n:
            return e
    for e in entries:
        if e.get("mode") == "crawl" and discover.covers(e, url):
            if not create:
                return discover.child_entry(e, n, discover.child_id(e["id"], n), None)
            return discover.add_child(e, url)
    return None


def hand_only(entry: dict) -> bool:
    """Only a source with nothing to fetch (mode: manual, no url) waits for files; everything else is fetched
    automatically and falls back to the newest uploaded copy when the site blocks the fetch."""
    return entry.get("mode") == "manual" and not entry.get("url")


def takes_uploads(entry: dict) -> bool:
    """Uploaded/captured files are accepted for manual sources and for web pages (marketplace terms), never for
    laws fetched from their official sites."""
    return entry.get("mode") == "manual" or entry.get("site") == "webdoc"


def _hasher(reader, entry: dict, language: str):
    """Snapshot comparison key for this source/language: the parsed main content (see Reader.content_hash)."""
    return lambda data, ct: reader.content_hash(data, ct, entry, language)


def ingest_entry(entry: dict, force: bool = False, reparse: bool = False, trigger: str = "manual",
                 do_embed: bool = True, fetcher: Fetcher | None = None, rebuild: bool = False) -> dict:
    """rebuild=True re-parses stored snapshots and replaces the current version in place (after a parser
    improvement): no new version, no change record; embeddings are reused by text hash."""
    reader = get_reader(entry["site"])
    state.upsert_source(entry)
    run_id = state.start_run(entry["id"], "forced" if force else trigger)
    stats = _new_stats()
    base = state.schedule_seconds(entry.get("schedule"))
    own_fetcher = fetcher is None
    http = getter = None
    try:
        snaps: dict[str, dict[str, tuple[int | None, bool]]] = {}
        if rebuild:
            snaps = _current_snapshots(entry["id"])    # re-parse exactly what the current version was built from
            if not snaps:
                stats["errors"].append("rebuild: no current version to re-parse")
        elif hand_only(entry):
            snaps = _latest_uploads(entry["id"])       # files come from `docai upload`
            if not snaps:
                stats["errors"].append("manual source: no uploaded file yet (docai upload ID FILE)")
        else:
            http = fetcher or Fetcher()
            getter = fetcher_for(entry, http)
            for t in reader.targets(entry):
                u = state.ensure_url(entry["id"], t.url, t.role, t.language)
                out = state.fetch_url(getter, run_id, u, base, _hasher(reader, entry, t.language), force=force,
                                      respect_robots=entry.get("respect_robots", True),
                                      fetch_as=t.fetch, headers=t.headers, page_hash=reader.clean_hash)
                stats[out.result] = stats.get(out.result, 0) + 1
                if out.result in ("new", "changed"):
                    stats["fetched"] += 1
                if out.result in ("blocked", "failed"):
                    err = state.last_error(u["id"])
                    stats["errors"].append(f"{t.url}: {err or out.result}")
                if out.snapshot_id is None and out.result in ("blocked", "failed"):
                    snaps.update(_latest_uploads(entry["id"]))      # a page sent by hand is still current
                    continue
                snaps.setdefault(t.language, {})[t.role] = (out.snapshot_id, out.changed)
        _process(entry, reader, snaps, stats, reparse or rebuild, do_embed, rebuild)
        if entry.get("mode") == "crawl" and not rebuild:
            _discover(entry, getter, http, snaps, stats, force, reparse, do_embed)
        status = "partial" if stats["errors"] or stats["failed"] or stats["blocked"] else "ok"
        state.finish_run(run_id, stats, status)
    except Exception as e:
        log.exception("ingest %s failed", entry["id"])
        state.finish_run(run_id, stats, "failed", f"{type(e).__name__}: {e}")
        raise
    finally:
        if getter is not None and getter is not http:
            getter.close()
        if own_fetcher and http is not None:
            http.close()
    return {"source": entry["id"], "run": run_id, **stats}


def _discover(entry, getter, http, snaps, stats, force, reparse, do_embed) -> None:
    """Read the start pages' links, store the legal ones as child sources and ingest them (depth 2: also the
    links on those pages)."""
    max_pages, depth = discover.limits(entry)
    own = normalize(entry["url"]) if entry.get("url") else None
    others = {normalize(e["url"]) for e in load_manifest(discovered=False) if e.get("url") and e["id"] != entry["id"]}
    found: dict[str, str] = {}
    complete = True

    def read(page: str) -> bytes | None:
        if own and normalize(page) == own:      # the source's own page was just fetched
            snap = next((r.get("html", (None,))[0] for r in snaps.values()), None)
            return _snapshot_bytes(snap)
        r = getter.get(page, respect_robots=entry.get("respect_robots", True))
        if r.result != "ok":
            stats["errors"].append(f"discovery {page}: {r.error or r.result}")
        return r.data if r.result == "ok" else None

    pages = discover.start_pages(entry)
    for level in range(depth):
        nxt = []
        for page in pages:
            data = read(page)
            if data is None:
                complete = complete and level > 0
                continue
            for url, text in discover.legal_links(data, page, entry):
                if url == own or url in others or url in found or len(found) >= max_pages:
                    continue
                found[url] = text
                nxt.append(url)
        pages = nxt
    children = discover.record(entry, list(found.items()), complete)
    stats["discovered"] = len(children)
    stats["children"] = {}
    for child in children:
        try:
            r = ingest_entry(child, force=force, reparse=reparse, trigger="discovered", do_embed=do_embed,
                             fetcher=http)
            stats["children"][child["id"]] = {k: r[k] for k in ("new", "changed", "unchanged", "blocked", "versions")
                                              if r.get(k)} or {"not_due": True}
        except Exception as e:
            stats["errors"].append(f"{child['id']}: {type(e).__name__}: {e}")


def _new_stats() -> dict:
    return {"fetched": 0, "not_due": 0, "not_modified": 0, "unchanged": 0, "changed": 0, "new": 0, "uploaded": 0,
            "failed": 0, "blocked": 0, "gone": 0, "versions": 0, "embedded": 0, "reused": 0, "errors": [],
            "changes": []}


def _process(entry, reader, snaps, stats, reparse=False, do_embed=True, rebuild=False) -> None:
    """Parse and store every language whose snapshots changed, then embed."""
    for lang, by_role in snaps.items():
        html_snap, html_changed = by_role.get("html", (None, False))
        pdf_snap, pdf_changed = by_role.get("pdf", (None, False))
        if html_snap is None:
            stats["errors"].append(f"{lang}: no snapshot available")
            continue
        if pdf_snap is None and _snapshot_is_pdf(html_snap):
            pdf_snap = html_snap                       # an uploaded PDF is both the text and the pages
        current = _current_doc(entry["id"], lang)
        if not (reparse or current is None or html_changed or pdf_changed
                or current["html_snapshot_id"] != html_snap or current["pdf_snapshot_id"] != pdf_snap):
            continue
        doc_id = _parse_and_store(entry, reader, lang, html_snap, pdf_snap, current, stats, rebuild)
        if doc_id and not rebuild:
            stats["versions"] += 1
        elif doc_id:
            stats["rebuilt"] = stats.get("rebuilt", 0) + 1
    if do_embed:
        for lang in snaps:
            cur = _current_doc(entry["id"], lang)
            if cur:
                try:
                    r = embed.embed_document(cur["id"])
                    stats["embedded"] += r["embedded"]
                    stats["reused"] += r["reused"]
                except embed.EmbedUnavailable as e:
                    stats["errors"].append(f"embedding skipped: {e} (run `docai embed` later)")
                    break
    if rebuild and do_embed and not any(e.startswith("embedding skipped") for e in stats["errors"]):
        _drop_rebuilt(entry["id"])      # otherwise kept hidden so `docai embed` can still reuse their vectors


def _drop_rebuilt(source_id: str | None = None) -> None:
    """Delete versions replaced by a rebuild (after their embeddings could be reused)."""
    with conn() as c:
        c.execute("""DELETE FROM source.documents WHERE meta ? 'replaced_by_rebuild'
                     AND (%s::text IS NULL OR source_id=%s)""", (source_id, source_id))


def _current_snapshots(source_id: str) -> dict:
    """{lang: {html: (snap, False), pdf: …}} of the current documents: a rebuild never fetches, so a failed lookup
    (e.g. of the latest consolidated text) cannot swap in another text."""
    with conn() as c:
        rows = c.execute("""SELECT language, html_snapshot_id, pdf_snapshot_id FROM source.documents
                            WHERE source_id=%s AND valid_to IS NULL""", (source_id,)).fetchall()
    return {r["language"]: {k: (v, False) for k, v in (("html", r["html_snapshot_id"]), ("pdf", r["pdf_snapshot_id"]))
                            if v} for r in rows if r["html_snapshot_id"]}


def _latest_uploads(source_id: str) -> dict:
    with conn() as c:
        rows = c.execute("""SELECT language, role, last_snapshot_id FROM crawl.urls
                            WHERE source_id=%s AND last_snapshot_id IS NOT NULL""", (source_id,)).fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(r["language"], {})[r["role"]] = (r["last_snapshot_id"], False)
    return out


def _snapshot_is_pdf(snap_id: int) -> bool:
    with conn() as c:
        r = c.execute("SELECT content_type, file_ref FROM crawl.snapshots WHERE id=%s", (snap_id,)).fetchone()
    return bool(r) and ("pdf" in (r["content_type"] or "") or r["file_ref"].endswith(".pdf"))


CONTENT_TYPES = {".pdf": "application/pdf", ".html": "text/html", ".htm": "text/html", ".txt": "text/plain",
                 ".md": "text/plain", ".xml": "application/xml"}


def upload(entry: dict, path: Path, language: str | None = None, original_url: str | None = None,
           do_embed: bool = True) -> dict:
    """Store a file for a (manual) source as a snapshot and ingest it. Same content → nothing new."""
    return upload_bytes(entry, Path(path).read_bytes(), Path(path).name, language, original_url, do_embed)


def upload_bytes(entry: dict, data: bytes, filename: str, language: str | None = None,
                 original_url: str | None = None, do_embed: bool = True, reprocess: bool = False) -> dict:
    """upload() for content already in memory (MCP / REST); the file name's extension sets the type."""
    reader = get_reader(entry["site"])
    lang = language or entry.get("language") or (entry.get("languages") or ["en"])[0]
    state.upsert_source(entry)
    run_id = state.start_run(entry["id"], "manual")
    stats = _new_stats()
    from .intake import from_mhtml, is_mhtml
    if Path(filename).suffix.lower() in (".mhtml", ".mht") or is_mhtml(data):
        data, saved_from = from_mhtml(data)
        filename, original_url = Path(filename).stem + ".html", original_url or saved_from
    try:
        ct = CONTENT_TYPES.get(Path(filename).suffix.lower(), "application/octet-stream")
        url = original_url or entry.get("url") or f"upload://{entry['id']}/{lang}"
        u = state.ensure_url(entry["id"], url, "html", lang)
        out = state.record_upload(run_id, u, data, ct, _hasher(reader, entry, lang), Path(filename).name,
                                 page_hash=reader.clean_hash)
        stats[out.result] = stats.get(out.result, 0) + 1
        redo = reprocess and not out.changed        # same content re-parsed in place (e.g. after a parser fix)
        _process(entry, reader, {lang: {"html": (out.snapshot_id, out.changed)}}, stats, reparse=redo,
                 do_embed=do_embed, rebuild=redo)
        state.finish_run(run_id, stats, "partial" if stats["errors"] else "ok")
    except Exception as e:
        state.finish_run(run_id, stats, "failed", f"{type(e).__name__}: {e}")
        raise
    return {"source": entry["id"], "run": run_id, **stats}


def classify_change(old_official: str | None, new_official: str | None) -> str:
    """New text for a known document: official_amendment when the publisher's version marker moved,
    else silent_change (text changed with no disclosed new version, or the source has no marker)."""
    if new_official and new_official != old_official:
        return "official_amendment"
    return "silent_change"


def _official(entry: dict, meta: dict) -> str | None:
    v = meta.get("official_version") or entry.get("version")
    return str(v) if v else None


def _as_date(v) -> date | None:
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _current_doc(source_id: str, lang: str) -> dict | None:
    with conn() as c:
        return c.execute("""SELECT * FROM source.documents WHERE source_id=%s AND language=%s AND valid_to IS NULL""",
                         (source_id, lang)).fetchone()


def _snapshot_bytes(snap_id: int | None) -> bytes | None:
    if snap_id is None:
        return None
    with conn() as c:
        ref = c.execute("SELECT file_ref FROM crawl.snapshots WHERE id=%s", (snap_id,)).fetchone()["file_ref"]
    return files.get(ref)


def _parse_and_store(entry, reader, lang, html_snap, pdf_snap, current, stats, rebuild=False) -> int | None:
    parsed = reader.parse(_snapshot_bytes(html_snap), entry, lang)
    rows = flatten(parsed.nodes)
    if not rows:
        stats["errors"].append(f"{lang}: parser produced no clauses")
        return None
    shash = structure_hash(rows)
    pages: list[str] = []
    if pdf_snap:
        try:
            pages = pdf_pages(_snapshot_bytes(pdf_snap))
            map_pages(rows, pages)
        except Exception as e:
            stats["errors"].append(f"{lang}: PDF pages failed: {e}")

    with conn() as c:
        if current and current["content_hash"] == shash:
            # Same text, new snapshot bytes (or pages now available): refresh pointers, no new version.
            c.execute("UPDATE source.documents SET html_snapshot_id=%s, pdf_snapshot_id=%s WHERE id=%s",
                      (html_snap, pdf_snap, current["id"]))
            if pages and current["page_count"] == 0:
                ids = {r["path"]: r["id"] for r in c.execute(
                    "SELECT id, path FROM clause.clauses WHERE doc_id=%s", (current["id"],))}
                for r in rows:
                    r["id"] = ids.get(r["path"])
                _store_pages(c, current["id"], pages, [r for r in rows if r["id"]], update_clauses=True)
            return None

        today = date.today()
        official = _official(entry, parsed.meta)
        eff_from = _as_date(parsed.meta.get("effective_from"))
        if current and rebuild:
            # same version, better parse: hide the old row now, delete it after embeddings were reused
            # rev moves aside (-rev) so the new row can take it (documents_rev_uq) until _drop_rebuilt
            c.execute("""UPDATE source.documents SET valid_to=COALESCE(valid_from, DATE '1900-01-01'), rev=-rev,
                         meta = meta || '{"replaced_by_rebuild": true}' WHERE id=%s""", (current["id"],))
            rev, kind = current["rev"], "reparse"
            official, eff_from = current["official_version"], current["effective_from"]
            observed_from = current["observed_from"]
        elif current:
            rev, kind = current["rev"] + 1, classify_change(current["official_version"], official)
            eff_from = eff_from or today
            old_eff_from = current["effective_from"] or current["valid_from"]
            eff_to = eff_from if (old_eff_from is None or eff_from > old_eff_from) else today
            c.execute("""UPDATE source.documents SET valid_to=%s, effective_to=%s, observed_to=now() WHERE id=%s""",
                      (today, eff_to, current["id"]))
            observed_from = None
        else:
            rev, kind, observed_from = 1, "initial", None
            eff_from = eff_from or _as_date(entry.get("valid_from")) or _as_date(parsed.meta.get("valid_from"))

        doc_id = c.execute(
            """INSERT INTO source.documents (source_id, external_id, eli, title, short_title, jurisdiction, doc_type,
                   language, version_label, valid_from, content_hash, html_snapshot_id, pdf_snapshot_id, tags, meta,
                   rev, official_version, effective_from, observed_from, change_kind)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s, now()),%s) RETURNING id""",
            (entry["id"], entry.get("celex") or entry.get("external_id"), parsed.eli, parsed.title, parsed.short_title,
             entry.get("jurisdiction", reader.jurisdiction), parsed.doc_type or entry.get("doc_type", "act"), lang,
             entry.get("version"),
             (current["valid_from"] if rebuild else today) if current
             else (entry.get("valid_from") or parsed.meta.get("valid_from")),
             shash, html_snap, pdf_snap,
             entry.get("tags", []), Jsonb(parsed.meta),
             rev, official, eff_from, observed_from, kind),
        ).fetchone()["id"]

        ids = [r["id"] for r in c.execute("SELECT nextval('clause.clauses_id_seq') AS id FROM generate_series(1, %s)",
                                          (len(rows),))]
        for r, i in zip(rows, ids):
            r["id"] = i
        # stable identity: match against the version being replaced (moved / edited clauses keep their canonical id)
        gdiff = graph.assign_canonical(c, entry["id"], lang, rows, current["id"] if current else None)
        with c.cursor() as cur:
            with cur.copy("""COPY clause.clauses (id, doc_id, parent_id, ord, path, ancestors, level, label, heading,
                                text, full_text, is_unit, page_start, page_end, content_hash, canonical_id, moved_from)
                             FROM STDIN""") as cp:
                for r in rows:
                    cp.write_row((r["id"], doc_id, ids[r["parent_idx"]] if r["parent_idx"] is not None else None,
                                  r["ord"], r["path"], r["ancestors"], r["level"], r["label"], r["heading"], r["text"],
                                  r["full_text"], r["is_unit"], r.get("page_start"), r.get("page_end"),
                                  r["content_hash"], r["canonical_id"], r["moved_from"]))
        if pages:
            _store_pages(c, doc_id, pages, rows, update_clauses=False)   # pages already in the COPY
        _store_definitions(c, doc_id, rows)
        _store_references(c, doc_id, rows, parsed.meta.get("references", []))
        graph.sync_parser_edges(c, doc_id, rows, parsed.meta.get("references", []))
        try:
            with c.transaction():
                graph.resolve_edges(c, doc_id)
        except Exception as e:                      # never fail ingest over edge resolution
            log.warning("edge resolution skipped for doc %s: %s", doc_id, e)

        if current and not rebuild:
            diff = gdiff
            ch = c.execute("""INSERT INTO crawl.changes (source_id, language, old_document_id, new_document_id, diff,
                                                         change_kind, old_official, new_official)
                              VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                           (entry["id"], lang, current["id"], doc_id, Jsonb(diff), kind,
                            current["official_version"], official)).fetchone()["id"]
            try:
                with c.transaction():
                    n_alerts = alerts.generate(c, ch)
            except Exception as e:                  # never fail ingest over alerts
                n_alerts = 0
                log.warning("alerts not generated for change %s: %s", ch, e)
            stats["changes"].append({"id": ch, "alerts": n_alerts, "language": lang, "kind": kind, "rev": rev,
                                     "added": len(diff["added"]), "moved": len(diff["moved"]),
                                     "changed": len(diff["changed"]), "removed": len(diff["removed"])})
            # Drafts citing a changed or removed clause need a human look.
            moved_to = {m["to"]: m["from"] for m in diff["moved"]}
            touched = [moved_to.get(p, p) for p in diff["changed"]] + diff["removed"]
            if touched:
                c.execute("""UPDATE templates.generated_documents g SET status='needs_review'
                             WHERE status <> 'needs_review' AND EXISTS (
                               SELECT 1 FROM clause.clauses x WHERE x.id = ANY(g.cited_clause_ids)
                                 AND x.doc_id=%s AND x.path = ANY(%s))""", (current["id"], touched))
        log.info("stored %s [%s] as document %s: %d clauses, %d pages", entry["id"], lang, doc_id, len(rows), len(pages))
        return doc_id


def _store_pages(c, doc_id: int, pages: list[str], rows: list[dict], update_clauses: bool) -> None:
    c.execute("DELETE FROM source.pages WHERE doc_id=%s", (doc_id,))
    with c.cursor() as cur:
        with cur.copy("COPY source.pages (doc_id, page_no, text) FROM STDIN") as cp:
            for i, t in enumerate(pages, 1):
                cp.write_row((doc_id, i, t))
        cur.execute("UPDATE source.documents SET page_count=%s WHERE id=%s", (len(pages), doc_id))
        if update_clauses:
            cur.executemany("UPDATE clause.clauses SET page_start=%s, page_end=%s WHERE id=%s",
                            [(r.get("page_start"), r.get("page_end"), r["id"]) for r in rows])


def _store_definitions(c, doc_id: int, rows: list[dict]) -> None:
    by_idx = {r["ord"]: r for r in rows}
    defs = []
    for r in rows:
        if r["level"] != "point" or r["parent_idx"] is None:
            continue
        parent = by_idx[r["parent_idx"]]
        art = parent if parent["level"] == "article" else by_idx.get(parent["parent_idx"]) if parent["parent_idx"] is not None else None
        if not art or not DEF_HEADING.search(art.get("heading") or ""):
            continue
        m = DEF_TERM.match(r["text"]) or DEF_DASH.match(r["text"])
        if m:
            term = m[1].strip()
            defs.append((doc_id, r["id"], term, term.lower()))
    if defs:
        with c.cursor() as cur:
            cur.executemany("INSERT INTO clause.definitions (doc_id, clause_id, term, term_norm) VALUES (%s,%s,%s,%s)", defs)


def _store_references(c, doc_id: int, rows: list[dict], refs: list[dict]) -> None:
    """Links to other acts (e.g. 'transposes' Directive 2019/771). Resolved to the act's loaded document if any."""
    by_path = {r["path"]: r["id"] for r in rows}
    vals = [(by_path[r["from_path"]], r["celex"], r.get("to_path"), r.get("kind", "refers_to"))
            for r in refs if r.get("from_path") in by_path]
    if not vals:
        return
    with c.cursor() as cur:
        cur.executemany("""INSERT INTO clause.references (from_clause_id, to_external_id, to_path, kind)
                           VALUES (%s,%s,%s,%s)""", vals)


def embed_pending() -> dict:
    with conn() as c:
        docs = [r["id"] for r in c.execute("SELECT id FROM source.documents WHERE valid_to IS NULL ORDER BY id")]
    total = {"embedded": 0, "reused": 0}
    for d in docs:
        r = embed.embed_document(d)
        total["embedded"] += r["embedded"]
        total["reused"] += r["reused"]
    _drop_rebuilt()
    embed._link_equivalents(None)
    embed.refresh_centroids()
    return total
