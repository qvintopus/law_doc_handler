"""MCP front door for Claude Code / Claude agents. Tools return citations (source, path, page)."""
import functools
import json
from typing import Literal

from mcp.server.fastmcp import FastMCP

from . import alerts, graph, links, tools
from .search import Scope

INSTRUCTIONS = """Legal document database (EU and Baltic law, marketplace terms).
Workflow: `search` to find clauses → `get_clauses`/`get_context` for exact text → cite with the returned `citation`.
`weak: true` on a search means nothing closely matched: say the loaded law may not cover it rather than stretching a hit.
Scope narrows any search: include (source_ids, tags, jurisdiction, language), `within` parts of a document
(e.g. {"source_id": "eu-ai-act", "path": "Chapter III"}), `exclude_*` (e.g. exclude_clause_ids = results you already
have, to get more), and `as_of` for the law on a past date. Paths look like 'Art. 5(1)(a)', 'Annex III 1', 'Recital 12'.
Always quote the clause text and its citation; never cite from memory. Every result carries its provenance as
absolute links: online (official page, anchored at the clause when the site allows), pdf_page / file (stored
official PDF page / snapshot or uploaded file) and viewer (the whole document in the
docai reader, scrolled to the clause). Give the user the online link (or the uploaded file) and the viewer link.
`equivalents` on a result is the same rule in the other layer: the national clause transposing an EU provision, or
the EU provision a national clause implements. When answering about an EU directive, also cite the national
equivalent (and the reverse). `get_definition` searches other languages too and lists national law first.
Marketplace terms are crawled with a browser where the site allows it; pages a site blocks (crawl_status: manual,
or blocked) can be loaded with `upload_document` from text the user gives you, or by the user with the
"Send to docai" button in the docai web app.
Drafting: list_templates → get_template (schema, instructions, legal basis) → search for supporting clauses →
render_template with values + cited_clause_ids. Output is always a draft for lawyer review."""

mcp = FastMCP("docai", instructions=INSTRUCTIONS)
# Links in results use the origin the client came in on when MCP is served on the web app (/mcp on :8000). The
# separate :8001 server has no /files or UI, so it turns this off and uses DOCAI_PUBLIC_URL.
LINKS_FROM_REQUEST = True


def _tool(fn):
    """mcp.tool() that also sets the link base from the HTTP request carrying this call."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        b = None
        if LINKS_FROM_REQUEST:
            try:
                req = mcp.get_context().request_context.request
                b = links.base_from_headers({k.lower(): v for k, v in req.headers.items()}, req.url.scheme)
            except Exception:                        # stdio, or no request in context
                b = None
        token = links.request_base.set(b)
        try:
            return fn(*a, **kw)
        finally:
            links.request_base.reset(token)
    return mcp.tool()(wrapper)


def _j(x) -> str:
    return json.dumps(x, default=str, ensure_ascii=False)


@_tool
def search(query: str, scope: Scope | None = None, mode: Literal["hybrid", "semantic", "keyword"] = "hybrid",
           level: Literal["clause", "document"] = "clause", limit: int = 10, collapse_languages: bool = True,
           refine: str | None = None, strictness: float = 0.0, verbose: bool = False) -> str:
    """Hybrid (keyword + meaning) search over clauses. Questions may be in any language (LV/EN/RU...).
    Use mode="keyword" for numbers or rare terms; hybrid (default) for questions.
    Query language (Google-like): free words rank approximately; "exact phrase" must appear; -word / -"phrase"
    must not; source:gdpr or source:"AI Act", lang:lv, in:"Art. 5" / in:"Chapter III", type:article|recital|annex
    (prefix any operator with - to exclude). refine= narrows the same search: all its words must appear.
    Returns clauses with clause_id, path, context headings, text, pages and a ready citation.
    collapse_languages=True returns each clause once even if loaded in several languages;
    set scope.language=['lv'] to get Latvian text.
    strictness (0..1): how many of the free words a word match needs; 0 = any word, rare words weighing most
    (default, best for questions), 1 = every word (precise term lookups).
    Output is compact: document details once under `documents`, each hit with its citation, text, `links`
    (online = official page at the clause, pdf_page, file, viewer = docai reader) and `equivalents` (EU provision ↔
    national clauses transposing it; cite both). verbose=True returns the full REST shape."""
    r = tools.search(query, scope, mode, level, limit, collapse_languages, client="mcp", refine=refine,
                     strictness=strictness)
    return _j(r if verbose else compact_search(r))


def compact_search(r: dict) -> dict:
    """Same content, ~half the tokens: no repeated document titles, no empty fields."""
    docs, hits = {}, []
    for x in r["results"]:
        docs.setdefault(x["doc_id"], {k: v for k, v in {
            "source_id": x["source_id"], "title": x["short_title"] or x["doc_title"], "full_title": x["doc_title"]
            if x["short_title"] and x["doc_title"] != x["short_title"] else None,
            "jurisdiction": x["jurisdiction"], "type": x["doc_type"], "language": x["language"]}.items() if v})
        s = x.get("source") or {}
        hit = {"clause_id": x["clause_id"], "doc_id": x["doc_id"], "citation": x["citation"], "level": x["level"],
               "similarity": x.get("similarity"),
               "context": x["context"], "heading": x["heading"], "text": x["text"], "matched_by": x["matched_by"],
               "links": {k: v for k, v in {"online": s.get("online_url"), "pdf_page": s.get("pdf_page_url"),
                                          "file": None if s.get("online_url") else s.get("file_url"),
                                          "viewer": x["viewer_url"]}.items() if v},
               "equivalents": [{"clause_id": e["clause_id"], "citation": e["citation"], "jurisdiction": e["jurisdiction"],
                                "online": e["online_url"], "viewer": e["viewer_url"]} for e in x.get("equivalents") or []]}
        hits.append({k: v for k, v in hit.items() if v not in (None, [], {})})
    out = {"query": r["query"], "mode": r["mode"], "count": r["count"], "documents": docs, "results": hits}
    if r.get("confidence") is not None:
        out["confidence"] = r["confidence"]          # best meaning similarity; `weak` = probably no real answer
    if r.get("weak"):
        out["weak"] = True
    if r.get("refine"):
        out["refine"] = r["refine"]
    if r.get("synonyms"):
        out["synonyms"] = "; ".join(f"{s['word']} = {', '.join(s['also'][:6])}" for s in r["synonyms"])
    if r.get("notes"):
        out["notes"] = r["notes"]
    return out


@_tool
def list_documents(scope: Scope | None = None) -> str:
    """List loaded documents (current versions unless scope.as_of) with ids, languages, page and clause counts."""
    return _j(tools.list_documents(scope))


@_tool
def get_document(source_id: str | None = None, doc_id: int | None = None, language: str | None = None,
                 part: Literal["meta", "toc", "full"] = "toc", from_path: str | None = None) -> str:
    """One document: 'meta', 'toc' (chapters/articles/annexes with headings and pages) or 'full' text
    (paged: pass the returned next_path as from_path to continue)."""
    return _j(tools.get_document(doc_id, source_id, language, part, from_path))


@_tool
def list_versions(source_id: str | None = None, doc_id: int | None = None, language: str | None = None) -> str:
    """Version history of one document: docai rev (v1, v2..), official version if disclosed, effective and observed
    dates, change_kind (official_amendment | silent_change | reparse | initial), crawled snapshot hash, diff counts."""
    return _j(tools.list_versions(doc_id, source_id, language))


@_tool
def get_pages(source_id: str | None = None, doc_id: int | None = None, language: str | None = None,
              page_from: int = 1, page_to: int | None = None) -> str:
    """Text of official PDF pages (max 21 per call) plus the PDF URL, to show or verify the printed page."""
    return _j(tools.get_pages(doc_id, source_id, language, page_from, page_to))


@_tool
def get_clauses(paths: list[str] | None = None, clause_ids: list[int] | None = None, source_id: str | None = None,
                doc_id: int | None = None, language: str | None = None) -> str:
    """Exact clause text by path within one document (e.g. source_id='eu-ai-act', paths=['Art. 5(1)', 'Art. 50'])
    or by clause_ids from search results. Includes sub-points."""
    return _j(tools.get_clauses(paths, clause_ids, doc_id, source_id, language))


@_tool
def get_context(clause_id: int) -> str:
    """A clause with its citation, chapter/article headings, sibling and child clauses, the definitions of terms it
    uses, the same clause in the act's other languages (`parallel`) and `equivalents`: the EU provision a national
    clause transposes, or the national clauses that transpose an EU provision."""
    return _j(tools.get_context(clause_id))


@_tool
def get_definition(term: str, scope: Scope | None = None) -> str:
    """Find the legal definition of a term (e.g. 'deployer', 'online platform', 'patērētājs') in the loaded laws.
    Synonyms in other languages are searched too ('consumer' also finds the Latvian 'patērētājs'); national law is
    listed before EU acts when the wording matches equally. scope.jurisdiction=['LV'] for one country only."""
    return _j(tools.get_definition(term, scope))


@_tool
def crawl_status(source_id: str | None = None) -> str:
    """Crawl health per source: last run, URLs due, failed/blocked URLs, unreviewed changes."""
    return _j(tools.crawl_status(source_id))


@_tool
def list_changes(review_status: Literal["new", "seen", "accepted", "ignored"] | None = "new",
                 source_id: str | None = None) -> str:
    """Detected document changes (new versions) awaiting review, with counts of added/changed/removed clauses."""
    return _j(tools.list_changes(review_status, source_id))


@_tool
def list_alerts(review_status: Literal["new", "confirmed", "dismissed"] | None = "new", source_id: str | None = None,
                template_id: str | None = None) -> str:
    """Alerts: clauses that changed/were removed and that templates, drafts, other clauses or a watch-list depend on,
    with old/new text, effective date and the affected items. Review with review_alert."""
    return _j(alerts.list_alerts(review_status, source_id, template_id))


@_tool
def review_alert(alert_id: int, status: Literal["new", "confirmed", "dismissed"] = "confirmed",
                 impact_note: str | None = None, reviewer: str = "claude") -> str:
    """Confirm/dismiss an alert and record the impact note."""
    return _j(alerts.review_alert(alert_id, status, impact_note, reviewer))


@_tool
def list_watchlists() -> str:
    """Watch-lists (clauses or whole sources to follow)."""
    return _j(alerts.list_watchlists())


@_tool
def watch(watchlist_id: int, clause_id: int | None = None, source_id: str | None = None, note: str | None = None) -> str:
    """Add a clause (stable across versions) or a whole source to a watch-list."""
    return _j(alerts.add_watch_item(watchlist_id, clause_id, source_id, note))


@_tool
def get_graph(clause_id: int, depth: int = 1, types: list[str] | None = None) -> str:
    """Clause graph around a clause (stable across versions): typed edges (references, transposes, amends, depends_on,
    conflicts_with, equivalent, derived_from_template, ...) with provenance, confidence and status
    (proposed | confirmed). depth 1-3. Use depends_on / derived_from_template to see templates and drafts built on it."""
    return _j(graph.get_graph(clause_id=clause_id, depth=depth, types=types))


@_tool
def list_edges(clause_id: int | None = None, type: str | None = None, status: str | None = None,
               direction: Literal["out", "in", "both"] = "both") -> str:
    """Edges of one clause (or all edges of a type/status, e.g. status='proposed' = awaiting a lawyer)."""
    return _j(graph.list_edges(clause_id=clause_id, type=type, status=status, direction=direction))


@_tool
def propose_edge(from_clause_id: int, to_clause_id: int, type: str, confidence: float | None = None) -> str:
    """Propose a relation between two clauses (e.g. conflicts_with, depends_on). Stored as 'proposed': a lawyer confirms."""
    return _j(graph.add_edge(from_clause_id, to_clause_id, type, "claude", "ai", confidence))


@_tool
def confirm_edge(edge_id: int, status: Literal["confirmed", "rejected"] = "confirmed", reviewer: str = "claude") -> str:
    """Confirm or reject a proposed edge."""
    return _j(graph.review_edge(edge_id, status, reviewer))


@_tool
def get_clause_history(clause_id: int) -> str:
    """All versions of one clause (same canonical id across document versions), with the path it had in each."""
    return _j(graph.clause_history(clause_id=clause_id))


@_tool
def list_vocabulary() -> str:
    """The lawyer-owned tag vocabulary (term, definition, confirmed clause count)."""
    return _j(graph.list_vocabulary())


@_tool
def tag_clause(clause_id: int, term: str, status: Literal["proposed", "confirmed", "rejected"] = "proposed") -> str:
    """Tag a clause with a vocabulary term. AI tags stay 'proposed' until a lawyer confirms."""
    return _j(graph.tag_clause(clause_id, term, status, "claude"))


@_tool
def find_tagged_clauses(term: str, status: str | None = "confirmed") -> str:
    """Current clauses carrying a tag (default: confirmed only)."""
    return _j(graph.clauses_with_tag(term, status))


@_tool
def get_diff(change_id: int) -> str:
    """Old vs new text of each changed, added or removed clause for one detected change."""
    return _j(tools.get_diff(change_id))


@_tool
def mark_change(change_id: int, review_status: Literal["seen", "accepted", "ignored"]) -> str:
    """Record the review outcome of a detected change."""
    return _j(tools.mark_change(change_id, review_status, reviewer="mcp"))


@_tool
def get_references(source_id: str | None = None, clause_id: int | None = None,
                   direction: Literal["out", "in"] = "out") -> str:
    """Links between acts. out: what a source transposes/refers to (e.g. a Latvian law → EU directives, with
    `loaded_as` when that act is in the DB). in: which loaded laws refer to/transpose this source."""
    return _j(tools.get_references(source_id, clause_id, direction))


@_tool
def save_summary(summary: str, source_id: str, path: str = "", language: str | None = None) -> str:
    """Save your short summary of a document (path '') or a part of it (e.g. 'Chapter III'), so later sessions
    can choose documents without reading them. Summarize from get_document text only."""
    return _j(tools.save_summary(summary, source_id=source_id, path=path, language=language, model="mcp-client"))


@_tool
def get_summaries(source_id: str | None = None) -> str:
    """Saved summaries of documents and their parts."""
    return _j(tools.get_summaries(source_id))


@_tool
def save_collection(collection_id: str, name: str, source_ids: list[str], description: str | None = None) -> str:
    """Create or replace a named set of sources (e.g. 'omega-seller-docs'); use it as scope.collection."""
    return _j(tools.save_collection(collection_id, name, source_ids, description))


@_tool
def list_collections() -> str:
    """Named source sets usable as scope.collection."""
    return _j(tools.list_collections())


@_tool
def check_listing(title: str, description: str = "", marketplace: str | None = None) -> str:
    """Check a car-part listing against banned/restricted rules (rules.yaml, multilingual terms) and return matched
    rules with their legal-basis clauses plus related clauses from banned-goods sources. verdict: ban | restrict |
    review | no_rule_matched (not a clearance — read related_clauses)."""
    from . import listing
    return _j(listing.check(title, description, marketplace))


MAX_UPLOAD = 10 * 1024 * 1024


@_tool
def upload_document(source_id: str, content: str, filename: str, original_url: str | None = None,
                    encoding: Literal["text", "base64"] = "text", language: str | None = None) -> str:
    """Load a document for a marketplace/web source whose site blocks automated access (e.g. allegro-regulamin;
    crawl_status shows them as blocked) or a manual source without a url.
    content: the page's HTML or text (encoding="text"), or a PDF as base64 (encoding="base64").
    filename sets the type: .html, .txt/.md or .pdf. original_url: where it was copied from, used for citations.
    Same content again changes nothing; new content becomes a new version and shows up in list_changes."""
    import base64

    from .ingest import load_manifest, takes_uploads, upload_bytes
    entry = next((e for e in load_manifest() if e["id"] == source_id), None)
    if entry is None:
        raise ValueError(f"unknown source id {source_id}")
    if not takes_uploads(entry):
        raise ValueError(f"{source_id} is a law fetched from its official site; uploads are for manual and web "
                         "(marketplace) sources")
    data = base64.b64decode(content) if encoding == "base64" else content.encode("utf-8")
    if len(data) > MAX_UPLOAD:
        raise ValueError(f"too large ({len(data)} bytes, max {MAX_UPLOAD})")
    return _j(upload_bytes(entry, data, filename, language, original_url))


@_tool
def list_intake() -> str:
    """Sources waiting for a manual file (bot-blocked or manual): id, reason, where to open the page, what to do.
    The admin completes them in the docai web app's Intake tab (or you can load text with upload_document)."""
    from . import intake
    return _j(intake.list_tasks())


@_tool
def list_templates() -> str:
    """Document templates available for drafting (latest versions)."""
    from . import templates
    return _j(templates.list_templates())


@_tool
def get_template(template_id: str) -> str:
    """A template's variables (JSON schema), drafting instructions and the current text of its legal basis.
    Read this before render_template."""
    from . import templates
    return _j(templates.get_template(template_id))


@_tool
def render_template(template_id: str, values: dict, cited_clause_ids: list[int] | None = None) -> str:
    """Render a DRAFT document (DOCX + PDF) from a template. `values` must match the variables schema;
    cited_clause_ids (from search results) are quoted in the draft and tracked: if those clauses change later,
    the draft is marked needs_review. Returns download links for the DOCX and PDF."""
    from . import templates
    return _j(templates.render(template_id, values, cited_clause_ids or [], created_by="mcp"))


def security_settings():
    """The SDK's DNS-rebinding guard (Host header check) is set up for 127.0.0.1 when FastMCP() is built, so a tunnel
    or LAN name gets 421. With an API key the key is the guard (a rebinding page can't know it), so any host is
    fine; without one, only localhost and DOCAI_MCP_ALLOWED_HOSTS (e.g. "my-tunnel.example.com,192.168.1.5:8001")."""
    from mcp.server.transport_security import TransportSecuritySettings

    from .config import settings
    extra = [h.strip() for h in (settings().mcp_allowed_hosts or "").split(",") if h.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=not settings().api_key,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost", *extra])


def http_app():
    """The streamable-HTTP app (route /mcp). Its lifespan runs the session manager; when mounting the routes into
    another app, run `mcp.session_manager.run()` in that app's lifespan instead."""
    mcp.settings.transport_security = security_settings()
    return mcp.streamable_http_app()


def run(host: str = "127.0.0.1", port: int = 8001, transport: str = "streamable-http") -> None:
    global LINKS_FROM_REQUEST
    if transport == "stdio":
        mcp.run("stdio")
        return
    import uvicorn

    from .auth import ApiKeyMiddleware
    LINKS_FROM_REQUEST = False
    mcp.settings.host = host
    mcp.settings.port = port
    uvicorn.run(ApiKeyMiddleware(http_app(), open_paths=set()), host=host, port=port)
