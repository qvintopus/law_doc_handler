"""Golden-set retrieval evaluation (tests/golden.yaml), results kept in ops.eval_runs.

Per question: rank of the first expected clause, nDCG@10 over all expected clauses, latency, best meaning similarity.
Totals: recall@1/@5/@10, MRR, nDCG@10, p50/p95 ms, broken down by class, language and source.
Negative questions (`none: true`, nothing in the corpus answers them) are scored apart: they pass when search flags
the results weak (best similarity under search.WEAK_SIMILARITY); the run suggests the threshold that best separates
them from the answerable ones.
"""
import math
import statistics
import time
from pathlib import Path

import yaml
from psycopg.types.json import Jsonb

from .db import conn
from .search import WEAK_SIMILARITY, Scope, query_language, search

CLASSES = ("concept", "definition", "citation", "exact", "cross", "negative")
METRICS = ("recall@1", "recall@5", "recall@10", "mrr", "ndcg@10")


def golden_path() -> Path:
    for p in [Path(__file__).resolve().parents[2] / "tests" / "golden.yaml", Path("/app/tests/golden.yaml"),
              Path("tests/golden.yaml")]:
        if p.is_file():
            return p
    raise FileNotFoundError("tests/golden.yaml not found")


def load(file: Path | None = None) -> list[dict]:
    """Questions with defaults filled: class (concept, or negative for `none`), lang (detected), scope."""
    out = []
    for item in yaml.safe_load((file or golden_path()).read_text())["questions"]:
        x = dict(item)
        x["none"] = bool(x.get("none"))
        x.setdefault("expect", [])
        x.setdefault("class", "negative" if x["none"] else "concept")
        x.setdefault("lang", query_language(x["q"]) or "en")
        if x["class"] not in CLASSES:
            raise ValueError(f"{x['q']!r}: class must be one of {', '.join(CLASSES)}")
        if x["none"] == bool(x["expect"]):
            raise ValueError(f"{x['q']!r}: give `expect` or `none: true`, not both or neither")
        out.append(x)
    return out


def _hit(result: dict, expect: str) -> bool:
    src, _, path = expect.partition(":")
    if result["source_id"] != src:
        return False
    p = result["path"].split("#")[0]
    return p == path or p.startswith(path + "(") or p.startswith(path + " ") or path.startswith(p + "(") \
        or path.startswith(p + " ")


def score(results: list[dict], expect: list[str], k: int = 10) -> dict:
    """rank of the first hit; nDCG@k with each expected clause counted once (at its best rank)."""
    first, dcg, found = None, 0.0, set()
    for i, r in enumerate(results[:k]):
        new = [e for e in expect if e not in found and _hit(r, e)]
        if new:
            first = first or i + 1
            found.update(new)
            dcg += 1 / math.log2(i + 2)        # one gain per result, however many expects it covers
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(expect), k)))
    return {"rank": first, "ndcg": round(dcg / ideal, 4) if ideal else 0.0}


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"questions": 0}
    ranks = [r["rank"] for r in rows]
    out = {"questions": n,
           "recall@1": sum(bool(x and x <= 1) for x in ranks) / n,
           "recall@5": sum(bool(x and x <= 5) for x in ranks) / n,
           "recall@10": sum(bool(x and x <= 10) for x in ranks) / n,
           "mrr": sum(1 / x for x in ranks if x) / n,
           "ndcg@10": sum(r["ndcg"] for r in rows) / n}
    return {k: round(v, 3) if isinstance(v, float) else v for k, v in out.items()}


def suggest_threshold(pos: list[float], neg: list[float]) -> dict | None:
    """The similarity cut that best separates answerable (top similarity high) from negative questions
    (balanced accuracy); None without both kinds."""
    if not pos or not neg:
        return None
    vals = sorted(set(pos + neg))
    best = None
    for t in [(a + b) / 2 for a, b in zip(vals, vals[1:])] or vals:      # cut between neighbouring values
        tpr = sum(x >= t for x in pos) / len(pos)        # answerable, not flagged
        tnr = sum(x < t for x in neg) / len(neg)         # negative, flagged
        key = (round((tpr + tnr) / 2, 6), tpr)           # ties: keep more answerable questions unflagged
        if best is None or key > best[0]:
            best = (key, {"threshold": round(t, 3), "balanced_accuracy": round((tpr + tnr) / 2, 3),
                          "answerable_kept": round(tpr, 3), "negatives_flagged": round(tnr, 3)})
    best = best and best[1]
    return best


def run(mode: str = "hybrid", k: int = 10, file: Path | None = None, save: bool = True,
        url: str | None = None, api_key: str | None = None, strictness: float = 0.0,
        tune: dict | None = None, only: dict | None = None) -> dict:
    """With `url`, asks a running server (e.g. the GPU machine through a tunnel) instead of the local database.
    `tune` overrides search constants (center, rare_df, keyword_weight, full_match); runs with it are not saved.
    `only` filters questions, e.g. {"class": "definition"} or {"source": "eu-gdpr"} (filtered runs are not saved)."""
    tune = tune or {}
    only = only or {}
    save = save and not tune and not only
    qs = load(file)
    if url:
        import httpx
        http = httpx.Client(base_url=url.rstrip("/"), timeout=120,
                            headers={"X-API-Key": api_key} if api_key else {})
        docs = http.post("/documents", json={}).raise_for_status().json()
        loaded = {d["source_id"] for d in (docs if isinstance(docs, list) else docs["documents"])}

        def ask(q, scope):
            return http.post("/search", json={"query": q, "mode": mode, "limit": k, "strictness": strictness,
                                              "scope": scope, **tune}).raise_for_status().json()
        save = False
    else:
        with conn() as c:
            loaded = {r["source_id"] for r in c.execute("SELECT DISTINCT source_id FROM source.documents WHERE valid_to IS NULL")}

        def ask(q, scope):
            return search(q, Scope(**scope), mode=mode, limit=k, client="eval", strictness=strictness, **tune)

    rows, skipped = [], 0
    for item in qs:
        src = item["expect"][0].split(":")[0] if item["expect"] else None
        if only.get("class") and item["class"] != only["class"] or only.get("lang") and item["lang"] != only["lang"] \
                or only.get("source") and src != only["source"]:
            continue
        if item["expect"] and not any(e.split(":")[0] in loaded for e in item["expect"]):
            skipped += 1
            continue
        t0 = time.monotonic()
        out = ask(item["q"], item.get("scope") or {})
        ms = int((time.monotonic() - t0) * 1000)
        res = out["results"]
        sc = score(res, item["expect"], k) if item["expect"] else {"rank": None, "ndcg": 0.0}
        rows.append({"q": item["q"], "expect": item["expect"], "class": item["class"], "lang": item["lang"],
                     "source": src, "none": item["none"], **sc, "ms": ms,
                     "confidence": out.get("confidence"), "weak": out.get("weak"),
                     "top": [f"{r['source_id']}:{r['path']}" for r in res[:5]]})
    pos = [r for r in rows if not r["none"]]
    neg = [r for r in rows if r["none"]]
    by = {f: {key: summarize([r for r in pos if r[f] == key]) for key in sorted({r[f] for r in pos})}
          for f in ("class", "lang", "source")}
    ms = sorted(r["ms"] for r in rows) or [0]
    conf = lambda xs: [r["confidence"] for r in xs if r["confidence"] is not None]   # noqa: E731
    out = {"mode": mode, **summarize(pos), "skipped": skipped,
           "p50_ms": int(statistics.median(ms)), "p95_ms": ms[min(len(ms) - 1, int(len(ms) * 0.95))],
           "negatives": {"questions": len(neg), "flagged": sum(bool(r["weak"]) for r in neg),
                         "threshold": WEAK_SIMILARITY,
                         "answerable_flagged": sum(bool(r["weak"]) for r in pos),
                         "suggested": suggest_threshold(conf(pos), conf(neg))},
           "by": by, "tune": tune,
           "misses": [r for r in pos if not r["rank"]], "rows": rows}
    if save:
        summary = {k_: out[k_] for k_ in ("recall@1", "ndcg@10", "p50_ms", "p95_ms", "skipped", "negatives", "by")}
        with conn() as c:
            row = c.execute("""INSERT INTO ops.eval_runs (mode, questions, recall_5, recall_10, mrr, ndcg_10, p95_ms,
                                                          summary, details)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                            (mode, out["questions"], out.get("recall@5"), out.get("recall@10"), out.get("mrr"),
                             out.get("ndcg@10"), out["p95_ms"], Jsonb(summary), Jsonb(rows))).fetchone()
        out["run_id"] = row["id"]
    return out


def previous(mode: str, before: int | None = None) -> dict | None:
    """The last saved run of `mode` before run `before` (default: the one before the latest)."""
    with conn() as c:
        if before:
            return c.execute("SELECT * FROM ops.eval_runs WHERE mode=%s AND id < %s ORDER BY id DESC LIMIT 1",
                             (mode, before)).fetchone()
        return c.execute("SELECT * FROM ops.eval_runs WHERE mode=%s ORDER BY at DESC OFFSET 1 LIMIT 1", (mode,)).fetchone()


def gate(out: dict, floors: dict[str, float], max_drop: float | None, prev: dict | None) -> list[str]:
    """Failures for a regression gate: a metric under its floor, or more than `max_drop` below the previous run."""
    fails = [f"{m} {out.get(m)} < {v}" for m, v in floors.items() if (out.get(m) or 0) < v]
    if max_drop is not None and prev:
        for m, col in (("recall@5", "recall_5"), ("recall@10", "recall_10"), ("mrr", "mrr"), ("ndcg@10", "ndcg_10")):
            if prev.get(col) is not None and out.get(m) is not None and out[m] < prev[col] - max_drop:
                fails.append(f"{m} {out[m]} dropped more than {max_drop} from run #{prev['id']} ({prev[col]:.3f})")
    return fails
