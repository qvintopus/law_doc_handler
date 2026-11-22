"""REST front door (same functions as the MCP tools)."""
import re
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import alerts, embed, files, graph, intake, links, mcp_server, templates, tools
from .auth import ApiKeyMiddleware, BodyLimitMiddleware, RateLimitMiddleware, VersionPrefixMiddleware
from .config import settings
from .search import Scope

# MCP is also served here at /mcp, so one port (and one tunnel) carries the UI, REST and MCP.
_mcp_app = mcp_server.http_app()


@asynccontextmanager
async def lifespan(_app):
    async with mcp_server.mcp.session_manager.run():
        yield


app = FastAPI(title="docai", version="0.1.0", lifespan=lifespan,
              description="AI-oriented legal document database. Every route is also served under /v1 (use that "
                          "from other systems). Auth: `Authorization: Bearer <key>` or `X-API-Key`.")
app.router.routes.extend(_mcp_app.routes)
# Middleware, innermost first. The UI page itself loads (its API calls need the key); /capture only holds a page
# until it is confirmed in the UI.
_OPEN = {"/health", "/", "/capture"}
app.add_middleware(RateLimitMiddleware, open_paths=_OPEN)              # per key, so inside auth
app.add_middleware(ApiKeyMiddleware, open_paths=_OPEN)
app.add_middleware(links.RequestBaseMiddleware)                      # links in responses use the request's origin
app.add_middleware(BodyLimitMiddleware)
if settings().cors_origins:                                          # outside auth: preflights carry no key
    from fastapi.middleware.cors import CORSMiddleware
    _origins = [o.strip() for o in settings().cors_origins.split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_credentials="*" not in _origins,
                       allow_methods=["*"], allow_headers=["Authorization", "X-API-Key", "Content-Type",
                                                           "Mcp-Session-Id", "Mcp-Protocol-Version"],
                       expose_headers=["Mcp-Session-Id", "Retry-After"])
app.add_middleware(VersionPrefixMiddleware)                          # outermost: /v1/x → /x


class SearchRequest(BaseModel):
    query: str
    scope: Scope = Scope()
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    level: Literal["clause", "document"] = "clause"
    limit: int = 10
    collapse_languages: bool = True
    refine: str | None = None
    strictness: float = Field(0.0, ge=0, le=1)   # word matching: 0 = any word (default), 1 = all words
    # tuning overrides for `docai eval --set` (leave unset)
    center: float | None = Field(None, ge=0, le=2)
    rare_df: int | None = Field(None, ge=0)
    full_match: float | None = Field(None, ge=0, le=1)
    keyword_weight: float | None = Field(None, ge=0, le=5)


class ClausesRequest(BaseModel):
    paths: list[str] | None = None
    clause_ids: list[int] | None = None
    doc_id: int | None = None
    source_id: str | None = None
    language: str | None = None


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


STATIC = __import__("pathlib").Path(__file__).parent / "static"


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def ui():
    """Small web UI over this API: search, documents, crawl status, change review, drafting."""
    return (STATIC / "index.html").read_text(encoding="utf-8")


@app.get("/health")
def health():
    from .db import conn
    with conn() as c:
        c.execute("SELECT 1")
    return {"db": "ok", "embeddings": "ok" if embed.available() else "unavailable"}


@app.post("/search")
def search(req: SearchRequest):
    return tools.search(req.query, req.scope, req.mode, req.level, req.limit, req.collapse_languages, client="rest",
                        refine=req.refine, strictness=req.strictness, center=req.center, rare_df=req.rare_df,
                        keyword_weight=req.keyword_weight, full_match=req.full_match)


@app.post("/search/compact")
def search_compact(req: SearchRequest):
    """Same as /search in about half the size (the MCP `search` format): documents listed once, empty fields dropped."""
    return mcp_server.compact_search(search(req))


@app.post("/documents")
def list_documents(scope: Scope = Scope()):
    return tools.list_documents(scope)


@app.get("/documents/{doc_id}")
def get_document(doc_id: int, part: Literal["meta", "toc", "full"] = "toc", from_path: str | None = None):
    return _guard(tools.get_document, doc_id=doc_id, part=part, from_path=from_path)


@app.get("/documents/{doc_id}/versions")
def document_versions(doc_id: int):
    """All stored versions of this document: own rev, official version, effective/observed dates, change kind."""
    return _guard(tools.list_versions, doc_id=doc_id)


@app.get("/documents/{doc_id}/reader")
def get_reader_view(doc_id: int):
    """Whole document for the web reader: metadata, provenance links, other languages, all clauses in order."""
    return _guard(tools.get_reader_view, doc_id)


@app.get("/documents/{doc_id}/clause")
def clause_in_doc(doc_id: int, path: str):
    return tools.clause_in_doc(doc_id, path)


@app.get("/documents/{doc_id}/pages")
def get_pages(doc_id: int, page_from: int = 1, page_to: int | None = None):
    return _guard(tools.get_pages, doc_id=doc_id, page_from=page_from, page_to=page_to)


@app.post("/clauses")
def get_clauses(req: ClausesRequest):
    return _guard(tools.get_clauses, **req.model_dump())


@app.get("/clauses/{clause_id}/context")
def get_context(clause_id: int):
    return _guard(tools.get_context, clause_id)


@app.get("/definitions")
def get_definition(term: str, source_id: str | None = None):
    return tools.get_definition(term, Scope(source_ids=[source_id] if source_id else []))


# ── Send to docai: a bookmarklet posts the page open in the user's browser (for sites that block crawlers) ──
# The bookmarklet carries no key: POST /capture only parks the page (in memory, 15 minutes) and opens the web app at
# #capture/<token>, where the signed-in user picks the source and saves it (GET/POST /api/capture/<token>).
CAPTURE_MAX = 12 * 1024 * 1024
CAPTURE_TTL = 15 * 60


@app.post("/capture", include_in_schema=False)
async def capture(request: Request):
    import secrets
    from urllib.parse import parse_qs

    from .db import conn
    if int(request.headers.get("content-length") or 0) > CAPTURE_MAX:
        raise HTTPException(413, "page too large")
    body = await request.body()
    if len(body) > CAPTURE_MAX:
        raise HTTPException(413, "page too large")
    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).items()}
    url, html = form.get("url", ""), form.get("html", "")
    if not re.match(r"https?://", url) or not html.strip():
        raise HTTPException(400, "expected url and html (use the Send to docai bookmarklet)")
    token = secrets.token_urlsafe(16)
    ref, _ = files.put(html.encode(), "text/html")
    with conn() as c:
        c.execute("DELETE FROM crawl.captures WHERE created_at < now() - interval '1 day'")
        c.execute("INSERT INTO crawl.captures (token, url, title, file_ref, bytes) VALUES (%s,%s,%s,%s,%s)",
                  (token, url, form.get("title", "")[:300], ref, len(html.encode())))
    return RedirectResponse(f"/#capture/{token}", status_code=303)


def _capture(token: str) -> dict:
    from .db import conn
    with conn() as c:
        item = c.execute("SELECT * FROM crawl.captures WHERE token=%s AND created_at > now() - make_interval(secs => %s)",
                         (token, CAPTURE_TTL)).fetchone()
    if not item:
        raise HTTPException(404, "this capture expired (15 minutes) or was already saved: send the page again")
    return {**item, "html": files.get(item["file_ref"])}


@app.get("/api/capture/{token}")
def capture_info(token: str):
    from .ingest import entry_for_url, load_manifest, takes_uploads
    item = _capture(token)
    match = entry_for_url(item["url"], create=False)
    options = [{"id": e["id"], "title": e.get("title"), "mode": e.get("mode", "fetch")}
               for e in load_manifest() if takes_uploads(e)]
    return {"url": item["url"], "title": item["title"], "bytes": item["bytes"],
            "source": match and {"id": match["id"], "title": match.get("title"),
                                 "ok": takes_uploads(match)}, "sources": options}


class CaptureSave(BaseModel):
    source_id: str | None = None
    language: str | None = None


@app.post("/api/capture/{token}")
def capture_save(token: str, req: CaptureSave):
    from .db import conn
    from .ingest import entry_for_url, takes_uploads, upload_bytes
    item = _capture(token)
    entry = entry_for_url(item["url"], req.source_id)
    if entry is None:
        raise HTTPException(404, "no source for this page: pick one, or add it to sources.yaml")
    if not takes_uploads(entry):
        raise HTTPException(400, f"{entry['id']} is a law fetched from its official site; captures are for web "
                                 "and manual sources")
    out = upload_bytes(entry, item["html"], "capture.html", req.language, item["url"])
    with conn() as c:
        c.execute("DELETE FROM crawl.captures WHERE token=%s", (token,))
    return out


# ── guided manual intake: pending sources → guide → drop files → confirm reference URLs → save ──
@app.get("/intake")
def intake_list(status: Literal["open", "done", "dismissed", "all"] = "open"):
    return intake.list_tasks(status)


@app.get("/intake/{task_id}")
def intake_get(task_id: int):
    return _guard(intake.get_task, task_id)


@app.post("/intake/{task_id}/files")
async def intake_add_files(task_id: int, request: Request):
    """multipart/form-data: one or more `files` parts (optional `reference_url` field applies to all)."""
    form = await request.form()
    ref = form.get("reference_url") or None
    replace = form.get("replace") in ("1", "true")
    parts = [v for v in form.getlist("files") if hasattr(v, "read")]
    if not parts:
        raise HTTPException(400, "send files as multipart form field 'files'")
    out = []
    for p in parts:
        out.append(_guard(intake.add_file, task_id, p.filename or "file", await p.read(), ref, replace))
    return out


class IntakeFilePatch(BaseModel):
    reference_url: str | None = None
    accepted: bool | None = None


@app.patch("/intake/files/{file_id}")
def intake_patch_file(file_id: int, req: IntakeFilePatch):
    return _guard(intake.set_file, file_id, req.reference_url, req.accepted)


@app.post("/intake/files/{file_id}/reopen")
def intake_reopen_file(file_id: int):
    return _guard(intake.reopen_file, file_id)


@app.post("/intake/{task_id}/reopen")
def intake_reopen(task_id: int):
    return _guard(intake.reopen, task_id)


@app.delete("/intake/files/{file_id}")
def intake_delete_file(file_id: int):
    intake.remove_file(file_id)
    return {"ok": True}


@app.post("/intake/{task_id}/accept-prefilled")
def intake_accept_prefilled(task_id: int):
    return {"accepted": intake.accept_prefilled(task_id)}


@app.post("/intake/{task_id}/complete")
def intake_complete(task_id: int, reprocess: bool = False):
    return _guard(intake.complete, task_id, True, reprocess)


@app.post("/intake/{task_id}/dismiss")
def intake_dismiss(task_id: int):
    return {"status": intake.dismiss(task_id)}


@app.get("/crawl/status")
def crawl_status(source_id: str | None = None):
    return tools.crawl_status(source_id)


@app.get("/changes")
def list_changes(review_status: str | None = "new", source_id: str | None = None):
    return tools.list_changes(review_status or None, source_id)


@app.get("/changes/{change_id}")
def get_diff(change_id: int):
    return _guard(tools.get_diff, change_id)


# ── alerts + watch-lists ──
@app.get("/alerts")
def list_alerts(review_status: Literal["new", "confirmed", "dismissed", "all"] | None = "new", source_id: str | None = None,
                template_id: str | None = None, limit: int = 50):
    """Changed/removed clauses that templates, drafts, other clauses or a watch-list depend on (review_status=all: any)."""
    return alerts.list_alerts(None if review_status == "all" else review_status, source_id, template_id, limit)


@app.get("/alerts/{alert_id}")
def get_alert(alert_id: int):
    return _guard(alerts.get_alert, alert_id)


class AlertReview(BaseModel):
    status: Literal["new", "confirmed", "dismissed"] = "confirmed"
    impact_note: str | None = None
    reviewer: str = "web"


@app.post("/alerts/{alert_id}/review")
def review_alert(alert_id: int, body: AlertReview):
    """Lawyer confirms or dismisses an alert and writes the impact note."""
    return _guard(alerts.review_alert, alert_id, body.status, body.impact_note, body.reviewer)


class WatchlistBody(BaseModel):
    name: str
    owner: str | None = None


class WatchItemBody(BaseModel):
    clause_id: int | None = None
    source_id: str | None = None
    note: str | None = None


@app.get("/watchlists")
def list_watchlists():
    return alerts.list_watchlists()


@app.post("/watchlists")
def create_watchlist(body: WatchlistBody):
    return alerts.create_watchlist(body.name, body.owner)


@app.get("/watchlists/{wid}")
def get_watchlist(wid: int):
    return _guard(alerts.get_watchlist, wid)


@app.delete("/watchlists/{wid}")
def delete_watchlist(wid: int):
    return _guard(alerts.delete_watchlist, wid)


@app.post("/watchlists/{wid}/items")
def add_watch_item(wid: int, body: WatchItemBody):
    return _guard(alerts.add_watch_item, wid, body.clause_id, body.source_id, body.note)


@app.delete("/watchlist-items/{item_id}")
def remove_watch_item(item_id: int):
    return _guard(alerts.remove_watch_item, item_id)


# ── clause graph ──
@app.get("/clauses/{clause_id}/graph")
def clause_graph(clause_id: int, depth: int = 1, types: str | None = None, include_rejected: bool = False):
    """Neighbourhood of a clause by canonical id: typed edges with provenance, confidence and review status."""
    return _guard(graph.get_graph, clause_id=clause_id, depth=depth,
                  types=types.split(",") if types else None, include_rejected=include_rejected)


@app.get("/clauses/{clause_id}/history")
def clause_history(clause_id: int):
    """Every stored version of this clause (same canonical id), with the path it had then."""
    return _guard(graph.clause_history, clause_id=clause_id)


@app.get("/clauses/{clause_id}/tags")
def clause_tags(clause_id: int):
    return _guard(graph.clause_tags, clause_id)


class TagBody(BaseModel):
    term: str
    status: Literal["proposed", "confirmed", "rejected"] = "proposed"
    by: str = "web"


@app.post("/clauses/{clause_id}/tags")
def tag_clause(clause_id: int, body: TagBody):
    """AI proposes (status proposed); a lawyer confirms or rejects with the same call."""
    return _guard(graph.tag_clause, clause_id, body.term, body.status, body.by)


@app.get("/vocabulary")
def vocabulary():
    return graph.list_vocabulary()


class TermBody(BaseModel):
    term: str
    definition: str | None = None
    owner: str | None = None


@app.post("/vocabulary")
def add_term(body: TermBody):
    return _guard(graph.add_term, body.term, body.definition, body.owner)


@app.get("/tags/{term}/clauses")
def tagged_clauses(term: str, status: str | None = "confirmed"):
    return graph.clauses_with_tag(term, status)


@app.get("/edges")
def list_edges(clause_id: int | None = None, type: str | None = None, status: str | None = None,
               direction: Literal["out", "in", "both"] = "both", limit: int = 200):
    return _guard(graph.list_edges, clause_id=clause_id, type=type, status=status, direction=direction, limit=limit)


class EdgeBody(BaseModel):
    from_clause_id: int
    to_clause_id: int
    type: str
    provenance: Literal["ai", "human"] = "human"
    created_by: str = "web"
    confidence: float | None = None


@app.post("/edges")
def add_edge(body: EdgeBody):
    return _guard(graph.add_edge, body.from_clause_id, body.to_clause_id, body.type, body.created_by,
                  body.provenance, body.confidence)


class EdgeReview(BaseModel):
    status: Literal["confirmed", "rejected", "proposed"]
    reviewer: str = "web"


@app.post("/edges/{edge_id}/review")
def review_edge(edge_id: int, body: EdgeReview):
    return _guard(graph.review_edge, edge_id, body.status, body.reviewer)


@app.post("/changes/{change_id}/{review_status}")
def mark_change(change_id: int, review_status: Literal["seen", "accepted", "ignored"]):
    return _guard(tools.mark_change, change_id, review_status, reviewer="rest")


class RenderRequest(BaseModel):
    values: dict
    cited_clause_ids: list[int] = []
    pdf: bool = True


@app.get("/templates")
def list_templates():
    return templates.list_templates()


@app.get("/templates/{template_id}")
def get_template(template_id: str):
    return _guard(templates.get_template, template_id)


@app.post("/templates/{template_id}/render")
def render_template(template_id: str, req: RenderRequest):
    try:
        return templates.render(template_id, req.values, req.cited_clause_ids, created_by="rest", pdf=req.pdf)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@app.get("/generated")
def list_generated(status: str | None = None):
    return templates.list_generated(status)


MEDIA = {"html": "text/html; charset=utf-8", "pdf": "application/pdf", "xml": "text/plain; charset=utf-8",
         "txt": "text/plain; charset=utf-8", "bin": "application/octet-stream",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
FILE_REF = re.compile(r"^(generated|snapshots|templates)/[0-9a-f]{2}/[0-9a-f]{64}\.[a-z]{2,5}$")


@app.get("/files/{ref:path}")
def get_file(ref: str, download: bool = False):
    """A stored file (snapshot as fetched, uploaded file, template, generated draft) by its content-addressed
    reference. Shown in the browser by default; ?download=1 saves it. Saved web pages are served sandboxed:
    their scripts never run and they cannot reach this origin."""
    if not FILE_REF.match(ref) or not files.path(ref).is_file():
        raise HTTPException(404, "file not found")
    ext = ref.rsplit(".", 1)[-1]
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"}
    if ext in ("html", "xml", "txt"):
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src * data:; style-src * 'unsafe-inline'"
    media = MEDIA.get(ext)
    if ext == "html":   # charset from the bytes: some saved pages declare none or an odd label
        try:
            files.path(ref).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            media = "text/html"
    return FileResponse(files.path(ref), media_type=media, headers=headers,
                        filename=ref.rsplit("/", 1)[-1], content_disposition_type="attachment" if download else "inline")


class ListingRequest(BaseModel):
    title: str
    description: str = ""
    marketplace: str | None = None


@app.post("/listings/check")
def check_listing(req: ListingRequest):
    from . import listing
    return listing.check(req.title, req.description, req.marketplace)


# ── parity with the MCP tools ──
@app.get("/references")
def get_references(source_id: str | None = None, clause_id: int | None = None,
                   direction: Literal["out", "in"] = "out"):
    """Links between acts: out = what a source transposes/refers to; in = loaded laws that refer to it."""
    return tools.get_references(source_id, clause_id, direction)


class SummaryRequest(BaseModel):
    summary: str
    source_id: str
    path: str = ""
    language: str | None = None
    model: str | None = None


@app.get("/summaries")
def get_summaries(source_id: str | None = None):
    return tools.get_summaries(source_id)


@app.post("/summaries")
def save_summary(req: SummaryRequest):
    return _guard(tools.save_summary, req.summary, source_id=req.source_id, path=req.path, language=req.language,
                  model=req.model or "rest-client")


class CollectionRequest(BaseModel):
    name: str
    source_ids: list[str]
    description: str | None = None


@app.get("/collections")
def list_collections():
    return tools.list_collections()


@app.put("/collections/{collection_id}")
def save_collection(collection_id: str, req: CollectionRequest):
    return _guard(tools.save_collection, collection_id, req.name, req.source_ids, req.description)


@app.get("/sources")
def list_sources():
    """Configured sources (sources.yaml) and whether they take uploads (POST /sources/{id}/upload)."""
    from .ingest import load_manifest, takes_uploads
    return [{"id": e["id"], "title": e.get("title"), "site": e.get("site"), "url": e.get("url"),
             "jurisdiction": e.get("jurisdiction"), "enabled": e.get("enabled", True), "uploads": takes_uploads(e)}
            for e in load_manifest()]


@app.post("/sources/{source_id}/upload")
async def upload_source(source_id: str, request: Request):
    """multipart/form-data: `file` (HTML, PDF, TXT/MD), optional `language`, `original_url`. For manual and web
    (marketplace) sources only; same content again changes nothing, new content becomes a new version."""
    from .ingest import load_manifest, takes_uploads, upload_bytes
    entry = next((e for e in load_manifest() if e["id"] == source_id), None)
    if entry is None:
        raise HTTPException(404, f"unknown source id {source_id}")
    if not takes_uploads(entry):
        raise HTTPException(400, f"{source_id} is fetched from its official site; uploads are for manual/web sources")
    form = await request.form()
    f = form.get("file")
    if not hasattr(f, "read"):
        raise HTTPException(400, "send the document as multipart form field 'file'")
    return _guard(upload_bytes, entry, await f.read(), f.filename or "upload.html", form.get("language") or None,
                  form.get("original_url") or None)


@app.get("/eval/runs")
def eval_runs(limit: int = 30):
    """Golden-set retrieval quality history (`docai eval`)."""
    from .db import conn
    with conn() as c:
        return c.execute("""SELECT id, at, mode, questions, recall_5, recall_10, mrr, ndcg_10, p95_ms,
                                   summary->'negatives' AS negatives,
                                   jsonb_array_length(details) AS rows FROM ops.eval_runs ORDER BY at DESC LIMIT %s""",
                         (limit,)).fetchall()


@app.get("/eval/runs/{run_id}")
def eval_run(run_id: int):
    from .db import conn
    with conn() as c:
        row = c.execute("SELECT * FROM ops.eval_runs WHERE id=%s", (run_id,)).fetchone()
    if not row:
        raise HTTPException(404, "no such eval run")
    return row


@app.get("/system")
def system():
    """Operational overview: corpus counts, worker jobs, non-secret settings."""
    from .db import conn
    st = settings()
    with conn() as c:
        corpus = c.execute("""SELECT (SELECT count(*) FROM source.documents WHERE valid_to IS NULL) AS documents,
                                     (SELECT count(DISTINCT source_id) FROM source.documents WHERE valid_to IS NULL) AS sources,
                                     (SELECT count(*) FROM clause.clauses cl JOIN source.documents d ON d.id=cl.doc_id
                                       WHERE d.valid_to IS NULL) AS clauses,
                                     (SELECT count(*) FROM clause.clauses cl JOIN source.documents d ON d.id=cl.doc_id
                                       WHERE d.valid_to IS NULL AND cl.is_unit) AS units,
                                     (SELECT count(*) FROM vector.embeddings e JOIN clause.clauses cl ON cl.id=e.clause_id
                                       JOIN source.documents d ON d.id=cl.doc_id WHERE d.valid_to IS NULL) AS embedded,
                                     (SELECT count(*) FROM clause.edges WHERE valid_to_doc IS NULL AND status='proposed') AS proposed_edges,
                                     (SELECT count(*) FROM ops.alerts WHERE review_status='new') AS new_alerts,
                                     (SELECT count(*) FROM crawl.changes WHERE review_status='new') AS new_changes""").fetchone()
        jobs, recent = [], []
        if c.execute("SELECT to_regclass('public.procrastinate_jobs') IS NOT NULL AS e").fetchone()["e"]:
            jobs = c.execute("""SELECT task_name, status::text, count(*) AS n FROM procrastinate_jobs
                                GROUP BY 1, 2 ORDER BY 1, 2""").fetchall()
            recent = c.execute("""SELECT j.id, j.task_name, j.status::text, j.args, j.attempts,
                                         (SELECT max(at) FROM procrastinate_events e WHERE e.job_id=j.id) AS at
                                  FROM procrastinate_jobs j WHERE j.task_name <> 'tick'
                                  ORDER BY j.id DESC LIMIT 20""").fetchall()
    return {"embeddings": "ok" if embed.available() else "unavailable", "corpus": corpus, "jobs": jobs,
            "recent_jobs": recent,
            "settings": {"auth": bool(st.api_key), "public_url": st.public_url, "cors_origins": st.cors_origins,
                         "max_body_mb": st.max_body_mb, "rate_limit_per_minute": st.rate_limit_per_minute,
                         "event_webhook": bool(st.event_webhook_url), "embed_url": st.embed_url}}


# ── API keys (admin scope) ──
class KeyRequest(BaseModel):
    name: str
    scope: Literal["read", "write", "admin"] = "read"


@app.get("/keys")
def keys_list():
    from . import auth
    return auth.list_keys()


@app.post("/keys")
def keys_create(req: KeyRequest):
    from . import auth
    return _guard(auth.create_key, req.name, req.scope)


@app.delete("/keys/{key_id}")
def keys_revoke(key_id: int):
    from . import auth
    return _guard(auth.revoke_key, key_id=key_id)


@app.get("/whoami")
def whoami(request: Request):
    """The key this request used and its scope (handy to test an integration's credentials)."""
    from . import auth
    name = (request.scope.get("state") or {}).get("docai_key", "open")
    return {"key": name, "scope": (auth.identify({k.lower(): v for k, v in request.headers.items()}, "GET") or {}).get("scope"),
            "auth_enabled": bool(settings().api_key)}
