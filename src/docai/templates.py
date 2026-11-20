"""Templates: DOCX with docxtpl (Jinja) placeholders + template.yaml (variables schema, legal basis, AI instructions).

templates/<id>/template.yaml + template.docx  →  `docai templates sync`  →  templates.templates (new version when
the DOCX or YAML changes). The AI fills `values` and picks clause ids; `render` validates values, adds the cited
clauses (text + citation) and the template's legal basis to the context, renders DOCX (+PDF via Gotenberg), and
stores a draft in templates.generated_documents. Drafts citing a clause that later changes → needs_review.
"""
import hashlib
import io
import json
import logging
from datetime import date
from pathlib import Path

import httpx
import jsonschema
import yaml
from docxtpl import DocxTemplate
from psycopg.types.json import Jsonb

from . import files, graph, links
from .config import settings
from .db import conn
from .tools import get_clauses

log = logging.getLogger(__name__)


def templates_dir() -> Path:
    for p in [Path(__file__).resolve().parents[2] / "templates", Path("/app/templates"), Path("templates")]:
        if p.is_dir():
            return p
    return Path("templates")


def sync(directory: Path | None = None) -> list[dict]:
    """Load templates/<id>/ into the DB; bump version when content changed."""
    out = []
    for meta_path in sorted((directory or templates_dir()).glob("*/template.yaml")):
        meta = yaml.safe_load(meta_path.read_text())
        docx = meta_path.parent / meta.get("file", "template.docx")
        data = docx.read_bytes()
        digest = hashlib.sha256(data + meta_path.read_bytes()).hexdigest()
        ref, _ = files.put(data, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "templates")
        with conn() as c:
            cur = c.execute("SELECT version, variables->>'_digest' AS digest FROM templates.templates WHERE id=%s "
                            "ORDER BY version DESC LIMIT 1", (meta["id"],)).fetchone()
            if cur and cur["digest"] == digest:
                out.append({"id": meta["id"], "version": cur["version"], "status": "unchanged"})
                continue
            version = (cur["version"] + 1) if cur else 1
            variables = {**meta.get("variables", {}), "_digest": digest}
            c.execute("""INSERT INTO templates.templates (id, version, name, language, file_ref, variables, legal_basis,
                             instructions) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                      (meta["id"], version, meta["name"], meta.get("language", "en"), ref, Jsonb(variables),
                       Jsonb(meta.get("legal_basis", [])), meta.get("instructions")))
        _link_basis(meta["id"], meta.get("language", "en"), _resolve_basis(meta.get("legal_basis", [])))
        missing = [lb for lb in meta.get("legal_basis", []) if not _resolve_basis([lb])]
        out.append({"id": meta["id"], "version": version, "status": "new" if version == 1 else "updated",
                    "missing_legal_basis": missing})
    return out


def _link_basis(template_id: str, language: str, basis: list[dict]) -> None:
    """Graph: template depends_on its legal-basis clauses. Never fails the sync."""
    try:
        with conn() as c:
            graph.link_template(c, template_id, language, [x["clause_id"] for x in basis])
    except Exception as e:
        log.warning("template graph links skipped for %s: %s", template_id, e)


def _latest(c, template_id: str, version: int | None = None) -> dict:
    t = c.execute("""SELECT * FROM templates.templates WHERE id=%s AND (%s::int IS NULL OR version=%s)
                     ORDER BY version DESC LIMIT 1""", (template_id, version, version)).fetchone()
    if not t:
        raise LookupError(f"template {template_id} not found")
    return t


def _schema(t: dict) -> dict:
    return {k: v for k, v in t["variables"].items() if k != "_digest"}


def _resolve_basis(basis: list[dict]) -> list[dict]:
    out = []
    for lb in basis:
        try:
            out += get_clauses(paths=[lb["path"]], source_id=lb["source_id"], language=lb.get("language"))
        except LookupError:
            continue
    return out


def list_templates() -> list[dict]:
    with conn() as c:
        rows = c.execute("""SELECT DISTINCT ON (id) id, version, name, language, instructions, created_at
                            FROM templates.templates ORDER BY id, version DESC""").fetchall()
    return rows


def get_template(template_id: str) -> dict:
    """Everything an AI needs to fill a template: variables schema, instructions and the current legal-basis text."""
    with conn() as c:
        t = _latest(c, template_id)
    return {"id": t["id"], "version": t["version"], "name": t["name"], "language": t["language"],
            "instructions": t["instructions"], "variables_schema": _schema(t),
            "legal_basis": [{"clause_id": x["clause_id"], "citation": x["citation"], "text": x["text"]}
                            for x in _resolve_basis(t["legal_basis"])]}


def _to_pdf(docx: bytes) -> bytes | None:
    try:
        r = httpx.post(f"{settings().gotenberg_url}/forms/libreoffice/convert",
                       files={"files": ("document.docx", docx)}, timeout=120)
        r.raise_for_status()
        return r.content
    except httpx.HTTPError as e:
        log.warning("PDF conversion unavailable: %s", e)
        return None


def render(template_id: str, values: dict, cited_clause_ids: list[int] | None = None,
           created_by: str = "ai", version: int | None = None, pdf: bool = True) -> dict:
    with conn() as c:
        t = _latest(c, template_id, version)
    schema = _schema(t)
    if schema:
        try:
            jsonschema.validate(values, schema)
        except jsonschema.ValidationError as e:
            raise ValueError(f"values do not match the template's variables: {e.message} at {list(e.path)}") from e
    basis = _resolve_basis(t["legal_basis"])
    cited = get_clauses(clause_ids=cited_clause_ids) if cited_clause_ids else []
    all_ids = list(dict.fromkeys([x["clause_id"] for x in basis] + [x["clause_id"] for x in cited]))
    ctx = {**values,
           "legal_basis": [{"citation": x["citation"], "text": x["text"], "heading": x["heading"]} for x in basis],
           "clauses": [{"citation": x["citation"], "text": x["text"], "heading": x["heading"]} for x in cited],
           "generated_on": date.today().isoformat(), "template_version": t["version"]}
    doc = DocxTemplate(io.BytesIO(files.get(t["file_ref"])))
    doc.render(ctx, autoescape=True)
    buf = io.BytesIO()
    doc.save(buf)
    docx_ref, _ = files.put(buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            "generated")
    pdf_ref = None
    if pdf and (pdf_bytes := _to_pdf(buf.getvalue())):
        pdf_ref, _ = files.put(pdf_bytes, "application/pdf", "generated")
    with conn() as c:
        gid = c.execute("""INSERT INTO templates.generated_documents (template_id, template_version, values,
                              cited_clause_ids, docx_ref, pdf_ref, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (t["id"], t["version"], Jsonb(json.loads(json.dumps(values, default=str))), all_ids,
                         docx_ref, pdf_ref, created_by)).fetchone()["id"]
        try:
            with c.transaction():
                graph.link_generated(c, gid, t["id"], all_ids)
        except Exception as e:
            log.warning("graph links skipped for generated document %s: %s", gid, e)
    return {"id": gid, "template": t["id"], "version": t["version"], "status": "draft",
            "docx": links.file_url(docx_ref), "pdf": links.file_url(pdf_ref),
            "cited": [x["citation"] for x in basis + cited]}


def list_generated(status: str | None = None, limit: int = 50) -> list[dict]:
    with conn() as c:
        return c.execute("""SELECT id, template_id, template_version, status, created_by, created_at, docx_ref, pdf_ref
                            FROM templates.generated_documents WHERE (%s::text IS NULL OR status=%s)
                            ORDER BY created_at DESC LIMIT %s""", (status, status, limit)).fetchall()

