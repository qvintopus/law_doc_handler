"""Golden-set retrieval evaluation: recall@5, recall@10, MRR per mode; results kept in ops.eval_runs."""
from pathlib import Path

import yaml
from psycopg.types.json import Jsonb

from .db import conn
from .search import Scope, search


def golden_path() -> Path:
    for p in [Path(__file__).resolve().parents[2] / "tests" / "golden.yaml", Path("/app/tests/golden.yaml"),
              Path("tests/golden.yaml")]:
        if p.is_file():
            return p
    raise FileNotFoundError("tests/golden.yaml not found")


def _hit(result: dict, expect: str) -> bool:
    src, _, path = expect.partition(":")
    if result["source_id"] != src:
        return False
    p = result["path"].split("#")[0]
    return p == path or p.startswith(path + "(") or p.startswith(path + " ") or path.startswith(p + "(") \
        or path.startswith(p + " ")


def run(mode: str = "hybrid", k: int = 10, file: Path | None = None, save: bool = True,
        url: str | None = None, api_key: str | None = None, strictness: float = 0.0,
        tune: dict | None = None) -> dict:
    """With `url`, asks a running server (e.g. the GPU machine through a tunnel) instead of the local database.
    `tune` overrides search constants (center, rare_df, keyword_weight); runs with it are not saved."""
    tune = tune or {}
    save = save and not tune
    qs = yaml.safe_load((file or golden_path()).read_text())["questions"]
    if url:
        import httpx
        http = httpx.Client(base_url=url.rstrip("/"), timeout=120,
                            headers={"X-API-Key": api_key} if api_key else {})
        docs = http.post("/documents", json={}).raise_for_status().json()
        loaded = {d["source_id"] for d in (docs if isinstance(docs, list) else docs["documents"])}

        def ask(q):
            return http.post("/search", json={"query": q, "mode": mode, "limit": k, "strictness": strictness, **tune}
                             ).raise_for_status().json()["results"]
        save = False
    else:
        with conn() as c:
            loaded = {r["source_id"] for r in c.execute("SELECT DISTINCT source_id FROM source.documents WHERE valid_to IS NULL")}

        def ask(q):
            return search(q, Scope(), mode=mode, limit=k, client="eval", strictness=strictness,
                          **tune)["results"]
    rows, r5, r10, mrr, n = [], 0, 0, 0.0, 0
    for item in qs:
        if not any(e.split(":")[0] in loaded for e in item["expect"]):
            continue
        n += 1
        res = ask(item["q"])
        rank = next((i + 1 for i, r in enumerate(res) if any(_hit(r, e) for e in item["expect"])), None)
        r5 += bool(rank and rank <= 5)
        r10 += bool(rank and rank <= 10)
        mrr += 1 / rank if rank else 0
        rows.append({"q": item["q"], "expect": item["expect"], "rank": rank,
                     "top": [f"{r['source_id']}:{r['path']}" for r in res[:3]]})
    out = {"mode": mode, "questions": n, "recall@5": round(r5 / n, 3) if n else None,
           "recall@10": round(r10 / n, 3) if n else None, "mrr": round(mrr / n, 3) if n else None,
           "misses": [r for r in rows if not r["rank"]], "rows": rows}
    if save:
        with conn() as c:
            c.execute("INSERT INTO ops.eval_runs (mode, questions, recall_5, recall_10, mrr, details) VALUES (%s,%s,%s,%s,%s,%s)",
                      (mode, n, out["recall@5"], out["recall@10"], out["mrr"], Jsonb(rows)))
    return out


def previous(mode: str) -> dict | None:
    with conn() as c:
        return c.execute("SELECT * FROM ops.eval_runs WHERE mode=%s ORDER BY at DESC OFFSET 1 LIMIT 1", (mode,)).fetchone()
