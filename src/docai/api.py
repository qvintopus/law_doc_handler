"""REST front door (same functions as the MCP tools)."""
import re
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from . import embed, files, templates, tools
from .auth import ApiKeyMiddleware
from .search import Scope

app = FastAPI(title="docai", version="0.1.0", description="AI-oriented legal document database")
app.add_middleware(ApiKeyMiddleware, open_paths={"/health", "/"})   # the UI page itself loads; its API calls need the key


class SearchRequest(BaseModel):
    query: str
    scope: Scope = Scope()
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    level: Literal["clause", "document"] = "clause"
    limit: int = 10
    collapse_languages: bool = True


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
    return tools.search(req.query, req.scope, req.mode, req.level, req.limit, req.collapse_languages, client="rest")


@app.post("/documents")
def list_documents(scope: Scope = Scope()):
    return tools.list_documents(scope)


@app.get("/documents/{doc_id}")
def get_document(doc_id: int, part: Literal["meta", "toc", "full"] = "toc", from_path: str | None = None):
    return _guard(tools.get_document, doc_id=doc_id, part=part, from_path=from_path)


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


@app.get("/crawl/status")
def crawl_status(source_id: str | None = None):
    return tools.crawl_status(source_id)


@app.get("/changes")
def list_changes(review_status: str | None = "new", source_id: str | None = None):
    return tools.list_changes(review_status or None, source_id)


@app.get("/changes/{change_id}")
def get_diff(change_id: int):
    return _guard(tools.get_diff, change_id)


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


FILE_REF = re.compile(r"^(generated|snapshots|templates)/[0-9a-f]{2}/[0-9a-f]{64}\.[a-z]{2,5}$")


@app.get("/files/{ref:path}")
def get_file(ref: str):
    """Download a stored file (snapshots, templates, generated drafts) by its content-addressed reference."""
    if not FILE_REF.match(ref) or not files.path(ref).is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(files.path(ref), filename=ref.rsplit("/", 1)[-1])


class ListingRequest(BaseModel):
    title: str
    description: str = ""
    marketplace: str | None = None


@app.post("/listings/check")
def check_listing(req: ListingRequest):
    from . import listing
    return listing.check(req.title, req.description, req.marketplace)
