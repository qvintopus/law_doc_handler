"""Embeddings via Text Embeddings Inference (bge-m3). Reuses vectors by text hash across versions."""
import hashlib
import logging

import httpx
import numpy as np

from .config import settings
from .db import conn

log = logging.getLogger(__name__)
MAX_CHARS = 6000


class EmbedUnavailable(RuntimeError):
    pass


def embed_texts(texts: list[str]) -> list[np.ndarray]:
    s = settings()
    out: list[np.ndarray] = []
    with httpx.Client(timeout=600) as client:
        for i in range(0, len(texts), s.embed_batch):
            batch = texts[i:i + s.embed_batch]
            try:
                r = client.post(f"{s.embed_url}/embed", json={"inputs": batch, "normalize": True, "truncate": True})
            except httpx.HTTPError as e:
                raise EmbedUnavailable(f"embedding service at {s.embed_url} unreachable: {e}") from e
            if r.status_code != 200:
                raise EmbedUnavailable(f"embedding service error {r.status_code}: {r.text[:200]}")
            out.extend(np.asarray(v, dtype=np.float32) for v in r.json())
    return out


def embed_query(q: str) -> np.ndarray:
    return embed_texts([q])[0]


def available() -> bool:
    try:
        return httpx.get(f"{settings().embed_url}/health", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


def unit_text(c: dict, header: str) -> str:
    return f"{header}\n{c['full_text']}"[:MAX_CHARS]


def text_hash(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


def _header(doc: dict, c: dict, by_path: dict[str, dict]) -> str:
    """Contextual header: 'AI Act › Chapter II Prohibited AI practices › Article 5 Prohibited AI practices › Art. 5(1)(a)'
    plus the parent's lead-in text ('The following AI practices shall be prohibited:') for points."""
    parts = [doc["short_title"] or doc["title"][:120]]
    for a in c["ancestors"]:
        p = by_path.get(a)
        if p and p["level"] != "recitals":
            parts.append(" ".join(x for x in [p["label"], p["heading"]] if x))
    parts.append(c["path"])
    header = " › ".join(parts)
    parent = by_path.get(c["ancestors"][-1]) if c["ancestors"] else None
    if parent and parent["text"] and len(parent["text"]) < 500 and c["level"] == "point":
        header += f"\n{parent['text']}"
    return header


def embed_document(doc_id: int) -> dict:
    """Embed every retrieval unit of a document that has no vector yet. Identical text → copied vector."""
    model = settings().embed_model
    with conn() as c:
        doc = c.execute("SELECT id, title, short_title FROM source.documents WHERE id=%s", (doc_id,)).fetchone()
        rows = c.execute("""SELECT c.id, c.path, c.level, c.label, c.heading, c.text, c.full_text, c.ancestors, c.is_unit,
                                   e.clause_id IS NOT NULL AS has_vec
                            FROM clause.clauses c LEFT JOIN vector.embeddings e ON e.clause_id=c.id
                            WHERE c.doc_id=%s ORDER BY c.ord""", (doc_id,)).fetchall()
    by_path = {r["path"]: r for r in rows}
    todo = [(r, unit_text(r, _header(doc, r, by_path))) for r in rows if r["is_unit"] and not r["has_vec"]]
    if not todo:
        return {"embedded": 0, "reused": 0}
    hashes = [text_hash(t) for _, t in todo]
    with conn() as c:
        reused = c.execute(
            """INSERT INTO vector.embeddings (clause_id, model, content_hash, embedding)
               SELECT x.clause_id, e.model, e.content_hash, e.embedding
               FROM unnest(%s::bigint[], %s::text[]) AS x(clause_id, h)
               JOIN LATERAL (SELECT * FROM vector.embeddings e WHERE e.content_hash=x.h AND e.model=%s LIMIT 1) e ON true
               ON CONFLICT (clause_id) DO NOTHING RETURNING clause_id""",
            ([r["id"] for r, _ in todo], hashes, model)).fetchall()
    done = {r["clause_id"] for r in reused}
    rest = [(r, t, h) for (r, t), h in zip(todo, hashes) if r["id"] not in done]
    n = 0
    for i in range(0, len(rest), 64):
        chunk = rest[i:i + 64]
        vecs = embed_texts([t for _, t, _ in chunk])
        with conn() as c:
            with c.cursor() as cur:
                cur.executemany(
                    "INSERT INTO vector.embeddings (clause_id, model, content_hash, embedding) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (clause_id) DO NOTHING",
                    [(r["id"], model, h, v) for (r, _, h), v in zip(chunk, vecs)])
        n += len(chunk)
        log.info("embedded %d/%d clauses of doc %s", n, len(rest), doc_id)
    _link_equivalents(doc_id)
    refresh_centroids()
    return {"embedded": n, "reused": len(done)}


def refresh_centroids() -> dict:
    """Mean vector of current retrieval units per language and overall ('') for search.CENTER. Never fails."""
    try:
        with conn() as c:
            if not c.execute("SELECT to_regclass('vector.centroids') IS NOT NULL AS ok").fetchone()["ok"]:
                return {}
            rows = c.execute(
                """SELECT coalesce(d.language, '') AS language, avg(e.embedding) AS embedding, count(*) AS n
                   FROM vector.embeddings e JOIN clause.clauses c ON c.id = e.clause_id
                   JOIN source.documents d ON d.id = c.doc_id
                   WHERE c.is_unit AND d.valid_to IS NULL GROUP BY ROLLUP (d.language)""").fetchall()
            c.execute("DELETE FROM vector.centroids")
            for r in rows:
                c.execute("INSERT INTO vector.centroids (language, embedding, n) VALUES (%s, %s, %s)",
                          (r["language"], r["embedding"], r["n"]))
            return {r["language"] or "all": r["n"] for r in rows}
    except Exception as e:
        log.warning("centroids not refreshed: %s", e)
        return {}


def _link_equivalents(doc_id: int | None) -> None:
    """New vectors → refresh EU ↔ national clause equivalents touching this doc. Never fails the embedding."""
    try:
        from . import equivalents
        equivalents.build(doc_id)
    except Exception as e:                       # e.g. migration 004 not applied yet
        log.warning("equivalents not rebuilt for doc %s: %s", doc_id, e)
