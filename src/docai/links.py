"""Where a piece of data came from: online URL (with an anchor at the clause when the site has one), the stored
snapshot / uploaded file, the official PDF page, and the link into our own reader."""
import re
from contextvars import ContextVar
from urllib.parse import quote

from .config import settings

SUP_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
_ART = re.compile(r"^Art\. (\d+)([a-z]*)([⁰¹²³⁴⁵⁶⁷⁸⁹]*)")
_PT = re.compile(r"^Pt (\d+)")
_TRANS = re.compile(r"^Transitional (\d+)")
_RCT = re.compile(r"^Recital (\d+)")
_ANX = re.compile(r"^Annex ([IVXLC]+|\d+)")


def anchor(site: str, path: str) -> str | None:
    """Anchor ids verified against stored snapshots: EUR-Lex art_12 / art_6a / rct_3 / anx_III;
    likumi.lv p12 / p4_1 (Art. 4¹) / pn3 (transitional) / p10 (MK rules Pt 10)."""
    if site == "eurlex":
        if m := _ART.match(path):
            return f"art_{m[1]}{m[2]}"
        if m := _RCT.match(path):
            return f"rct_{m[1]}"
        if m := _ANX.match(path):
            return f"anx_{m[1]}"
    elif site == "likumilv":
        if m := _ART.match(path):
            return f"p{m[1]}" + (f"_{m[3].translate(SUP_DIGITS)}" if m[3] else "")
        if m := _PT.match(path):
            return f"p{m[1]}"
        if m := _TRANS.match(path):
            return f"pn{m[1]}"
    return None


def online(site: str | None, url: str | None, path: str | None = None) -> str | None:
    """The page on the official site, at the clause when possible. None for uploads without an original URL."""
    if not url or url.startswith("upload://"):
        return None
    a = anchor(site or "", path or "") if path else None
    return f"{url.split('#')[0]}#{a}" if a else url


# Origin the current request came in on (set per request by RequestBaseMiddleware / the MCP tool wrapper), so links
# handed out follow whatever host or tunnel the client used.
request_base: ContextVar[str | None] = ContextVar("request_base", default=None)


def base_from_headers(headers: dict, scheme: str = "http") -> str | None:
    """'https://x.trycloudflare.com' from Host + X-Forwarded-Proto (lowercase header names)."""
    host = headers.get("x-forwarded-host") or headers.get("host")
    if not host:
        return None
    proto = (headers.get("x-forwarded-proto") or scheme).split(",")[0].strip()
    return f"{proto}://{host.split(',')[0].strip()}"


def base() -> str:
    """Absolute base for links: the request's own origin (web app, or MCP served on it at /mcp); without a request
    (CLI, worker, the separate :8001 MCP server) DOCAI_PUBLIC_URL; else localhost."""
    return (request_base.get() or settings().public_url or "http://localhost:8000").rstrip("/")


class RequestBaseMiddleware:
    """Pure ASGI: remember the request origin for link building."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        token = request_base.set(base_from_headers(headers, scope.get("scheme", "http")))
        try:
            await self.app(scope, receive, send)
        finally:
            request_base.reset(token)


def file_url(ref: str | None) -> str | None:
    return f"{base()}/files/{ref}" if ref else None


def viewer(doc_id: int, clause_id: int | None = None, query: str | None = None, absolute: bool = True) -> str:
    base_ = base() if absolute else ""
    u = f"{base_}/#doc/{doc_id}" + (f"/c/{clause_id}" if clause_id else "")
    return u + (f"?q={quote(query)}" if query else "")


# One query for any number of documents: html/pdf snapshot files, their URLs, upload names.
SOURCES_SQL = """
SELECT d.id AS doc_id, src.site, d.meta,
       hu.url AS html_url, hs.file_ref AS html_ref, hs.content_type AS html_type, hs.fetched_at,
       hs.headers->>'uploaded_file' AS uploaded_file,
       pu.url AS pdf_url, ps.file_ref AS pdf_ref
FROM source.documents d
JOIN crawl.sources src ON src.id = d.source_id
LEFT JOIN crawl.snapshots hs ON hs.id = d.html_snapshot_id LEFT JOIN crawl.urls hu ON hu.id = hs.url_id
LEFT JOIN crawl.snapshots ps ON ps.id = d.pdf_snapshot_id LEFT JOIN crawl.urls pu ON pu.id = ps.url_id
WHERE d.id = ANY(%s)"""


def doc_sources(c, doc_ids) -> dict[int, dict]:
    ids = sorted({int(i) for i in doc_ids if i is not None})
    if not ids:
        return {}
    out = {}
    for r in c.execute(SOURCES_SQL, (ids,)):
        meta = r["meta"] or {}
        uploaded = r["uploaded_file"] is not None or (r["html_url"] or "").startswith("upload://")
        html_is_pdf = (r["html_ref"] or "").endswith(".pdf")
        out[r["doc_id"]] = {
            "kind": "uploaded" if uploaded else "fetched",
            "site": r["site"],
            "online_url": online(r["site"], r["html_url"]),
            "pdf_online_url": online(r["site"], r["pdf_url"]),
            "file_url": file_url(r["html_ref"]),
            "file_type": "pdf" if html_is_pdf else (r["html_ref"] or "").rsplit(".", 1)[-1] or None,
            "pdf_file_url": file_url(r["pdf_ref"] or (r["html_ref"] if html_is_pdf else None)),
            "uploaded_file": r["uploaded_file"],
            "fetched_at": r["fetched_at"],
            "consolidated_celex": meta.get("consolidated_celex"),
            "consolidated_date": meta.get("consolidated_date"),
            "_html_url": r["html_url"],
        }
    return out


def clause_links(src: dict | None, doc_id: int, clause_id: int, path: str, page_start: int | None,
                 query: str | None = None) -> tuple[dict, str]:
    """(source links for one clause, viewer URL)."""
    src = src or {}
    pdf = src.get("pdf_file_url")
    return ({"online_url": online(src.get("site"), src.get("_html_url"), path),
             "pdf_page_url": f"{pdf}#page={page_start}" if pdf and page_start else pdf,
             "file_url": src.get("file_url"),
             "kind": src.get("kind"), "uploaded_file": src.get("uploaded_file")},
            viewer(doc_id, clause_id, query))


def public(src: dict) -> dict:
    return {k: v for k, v in src.items() if not k.startswith("_")}
