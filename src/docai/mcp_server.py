"""MCP front door for Claude Code / Claude agents. Tools return citations (source, path, page)."""
import json
from typing import Literal

from mcp.server.fastmcp import FastMCP

from . import tools
from .search import Scope

INSTRUCTIONS = """Legal document database (EU and Baltic law, marketplace terms).
Workflow: `search` to find clauses → `get_clauses`/`get_context` for exact text → cite with the returned `citation`.
Scope narrows any search: include (source_ids, tags, jurisdiction, language), `within` parts of a document
(e.g. {"source_id": "eu-ai-act", "path": "Chapter III"}), `exclude_*` (e.g. exclude_clause_ids = results you already
have, to get more), and `as_of` for the law on a past date. Paths look like 'Art. 5(1)(a)', 'Annex III 1', 'Recital 12'.
Always quote the clause text and its citation; never cite from memory. Every result carries its provenance:
`source.online_url` (official page, anchored at the clause when the site allows), `source.pdf_page_url` /
`source.file_url` (stored official PDF page / snapshot or uploaded file) and `viewer_url` (the whole document in the
docai reader, scrolled to the clause). Give the user `source.online_url` (or the uploaded file) and `viewer_url`.
Drafting: list_templates → get_template (schema, instructions, legal basis) → search for supporting clauses →
render_template with values + cited_clause_ids. Output is always a draft for lawyer review."""

mcp = FastMCP("docai", instructions=INSTRUCTIONS)


def _j(x) -> str:
    return json.dumps(x, default=str, ensure_ascii=False)


@mcp.tool()
def search(query: str, scope: Scope | None = None, mode: Literal["hybrid", "semantic", "keyword"] = "hybrid",
           level: Literal["clause", "document"] = "clause", limit: int = 10, collapse_languages: bool = True,
           refine: str | None = None, strictness: float = 0.0) -> str:
    """Hybrid (keyword + meaning) search over clauses. Questions may be in any language (LV/EN/RU...).
    Use mode="keyword" for numbers or rare terms; hybrid (default) for questions.
    Query language (Google-like): free words rank approximately; "exact phrase" must appear; -word / -"phrase"
    must not; source:gdpr or source:"AI Act", lang:lv, in:"Art. 5" / in:"Chapter III", type:article|recital|annex
    (prefix any operator with - to exclude). refine= narrows the same search: all its words must appear.
    Returns clauses with clause_id, path, context headings, text, pages and a ready citation.
    collapse_languages=True returns each clause once even if loaded in several languages;
    set scope.language=['lv'] to get Latvian text.
    strictness (0..1): how many of the free words a word match needs; 0 = any word, rare words weighing most
    (default, best for questions), 1 = every word (precise term lookups)."""
    return _j(tools.search(query, scope, mode, level, limit, collapse_languages, client="mcp", refine=refine,
                           strictness=strictness))


@mcp.tool()
def list_documents(scope: Scope | None = None) -> str:
    """List loaded documents (current versions unless scope.as_of) with ids, languages, page and clause counts."""
    return _j(tools.list_documents(scope))


@mcp.tool()
def get_document(source_id: str | None = None, doc_id: int | None = None, language: str | None = None,
                 part: Literal["meta", "toc", "full"] = "toc", from_path: str | None = None) -> str:
    """One document: 'meta', 'toc' (chapters/articles/annexes with headings and pages) or 'full' text
    (paged: pass the returned next_path as from_path to continue)."""
    return _j(tools.get_document(doc_id, source_id, language, part, from_path))


@mcp.tool()
def get_pages(source_id: str | None = None, doc_id: int | None = None, language: str | None = None,
              page_from: int = 1, page_to: int | None = None) -> str:
    """Text of official PDF pages (max 21 per call) plus the PDF URL, to show or verify the printed page."""
    return _j(tools.get_pages(doc_id, source_id, language, page_from, page_to))


@mcp.tool()
def get_clauses(paths: list[str] | None = None, clause_ids: list[int] | None = None, source_id: str | None = None,
                doc_id: int | None = None, language: str | None = None) -> str:
    """Exact clause text by path within one document (e.g. source_id='eu-ai-act', paths=['Art. 5(1)', 'Art. 50'])
    or by clause_ids from search results. Includes sub-points."""
    return _j(tools.get_clauses(paths, clause_ids, doc_id, source_id, language))


@mcp.tool()
def get_context(clause_id: int) -> str:
    """A clause with its chapter/article headings, sibling and child clauses, and the definitions of terms it uses."""
    return _j(tools.get_context(clause_id))


@mcp.tool()
def get_definition(term: str, scope: Scope | None = None) -> str:
    """Find the legal definition of a term (e.g. 'deployer', 'online platform') in the loaded laws."""
    return _j(tools.get_definition(term, scope))


@mcp.tool()
def crawl_status(source_id: str | None = None) -> str:
    """Crawl health per source: last run, URLs due, failed/blocked URLs, unreviewed changes."""
    return _j(tools.crawl_status(source_id))


@mcp.tool()
def list_changes(review_status: Literal["new", "seen", "accepted", "ignored"] | None = "new",
                 source_id: str | None = None) -> str:
    """Detected document changes (new versions) awaiting review, with counts of added/changed/removed clauses."""
    return _j(tools.list_changes(review_status, source_id))


@mcp.tool()
def get_diff(change_id: int) -> str:
    """Old vs new text of each changed, added or removed clause for one detected change."""
    return _j(tools.get_diff(change_id))


@mcp.tool()
def mark_change(change_id: int, review_status: Literal["seen", "accepted", "ignored"]) -> str:
    """Record the review outcome of a detected change."""
    return _j(tools.mark_change(change_id, review_status, reviewer="mcp"))


@mcp.tool()
def get_references(source_id: str | None = None, clause_id: int | None = None,
                   direction: Literal["out", "in"] = "out") -> str:
    """Links between acts. out: what a source transposes/refers to (e.g. a Latvian law → EU directives, with
    `loaded_as` when that act is in the DB). in: which loaded laws refer to/transpose this source."""
    return _j(tools.get_references(source_id, clause_id, direction))


@mcp.tool()
def save_summary(summary: str, source_id: str, path: str = "", language: str | None = None) -> str:
    """Save your short summary of a document (path '') or a part of it (e.g. 'Chapter III'), so later sessions
    can choose documents without reading them. Summarize from get_document text only."""
    return _j(tools.save_summary(summary, source_id=source_id, path=path, language=language, model="mcp-client"))


@mcp.tool()
def get_summaries(source_id: str | None = None) -> str:
    """Saved summaries of documents and their parts."""
    return _j(tools.get_summaries(source_id))


@mcp.tool()
def save_collection(collection_id: str, name: str, source_ids: list[str], description: str | None = None) -> str:
    """Create or replace a named set of sources (e.g. 'omega-seller-docs'); use it as scope.collection."""
    return _j(tools.save_collection(collection_id, name, source_ids, description))


@mcp.tool()
def list_collections() -> str:
    """Named source sets usable as scope.collection."""
    return _j(tools.list_collections())


@mcp.tool()
def check_listing(title: str, description: str = "", marketplace: str | None = None) -> str:
    """Check a car-part listing against banned/restricted rules (rules.yaml, multilingual terms) and return matched
    rules with their legal-basis clauses plus related clauses from banned-goods sources. verdict: ban | restrict |
    review | no_rule_matched (not a clearance — read related_clauses)."""
    from . import listing
    return _j(listing.check(title, description, marketplace))


@mcp.tool()
def list_templates() -> str:
    """Document templates available for drafting (latest versions)."""
    from . import templates
    return _j(templates.list_templates())


@mcp.tool()
def get_template(template_id: str) -> str:
    """A template's variables (JSON schema), drafting instructions and the current text of its legal basis.
    Read this before render_template."""
    from . import templates
    return _j(templates.get_template(template_id))


@mcp.tool()
def render_template(template_id: str, values: dict, cited_clause_ids: list[int] | None = None) -> str:
    """Render a DRAFT document (DOCX + PDF) from a template. `values` must match the variables schema;
    cited_clause_ids (from search results) are quoted in the draft and tracked: if those clauses change later,
    the draft is marked needs_review. Returns download paths (REST /files/...)."""
    from . import templates
    return _j(templates.render(template_id, values, cited_clause_ids or [], created_by="mcp"))


def run(host: str = "127.0.0.1", port: int = 8001, transport: str = "streamable-http") -> None:
    if transport == "stdio":
        mcp.run("stdio")
        return
    import uvicorn

    from mcp.server.transport_security import TransportSecuritySettings

    from .auth import ApiKeyMiddleware
    from .config import settings
    mcp.settings.host = host
    mcp.settings.port = port
    # The SDK's DNS-rebinding guard (Host header check) is set up for 127.0.0.1 when FastMCP() is built, so a tunnel
    # or LAN name gets 421. With an API key the key is the guard (a rebinding page can't know it), so any host is
    # fine; without one, only localhost and DOCAI_MCP_ALLOWED_HOSTS (e.g. "my-tunnel.example.com,192.168.1.5:8001").
    extra = [h.strip() for h in (settings().mcp_allowed_hosts or "").split(",") if h.strip()]
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=not settings().api_key,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost", *extra])
    uvicorn.run(ApiKeyMiddleware(mcp.streamable_http_app(), open_paths=set()), host=host, port=port)
