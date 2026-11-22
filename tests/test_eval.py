"""Eval maths (rank, nDCG, threshold, gate) and golden-set hygiene; one live run when the database has data."""
from pathlib import Path

import pytest
import yaml

from docai import evaluate as ev

GOLDEN = Path(__file__).parent / "golden.yaml"
SOURCES = {e["id"] for e in (yaml.safe_load((Path(__file__).parents[1] / "sources.yaml").read_text())["sources"])}


def _r(src, path):
    return {"source_id": src, "path": path}


def test_hit_accepts_sub_and_parent_clauses():
    assert ev._hit(_r("x", "Art. 5(1)(a)"), "x:Art. 5(1)")
    assert ev._hit(_r("x", "Art. 5"), "x:Art. 5(1)")
    assert ev._hit(_r("x", "Annex I 23b"), "x:Annex I 23b")
    assert not ev._hit(_r("x", "Art. 50(1)"), "x:Art. 5")
    assert not ev._hit(_r("y", "Art. 5(1)"), "x:Art. 5(1)")
    assert not ev._hit(_r("x", "9.19"), "x:9.1")


def test_score_rank_and_ndcg():
    res = [_r("x", "Art. 1"), _r("x", "Art. 2"), _r("x", "Art. 3")]
    assert ev.score(res, ["x:Art. 2"]) == {"rank": 2, "ndcg": round(1 / __import__("math").log2(3), 4)}
    assert ev.score(res, ["x:Art. 1", "x:Art. 3"])["ndcg"] < 1
    assert ev.score(res, ["x:Art. 1", "x:Art. 2"])["ndcg"] == 1.0
    assert ev.score(res, ["x:Art. 9"]) == {"rank": None, "ndcg": 0.0}


def test_summarize_and_gate():
    rows = [{"rank": 1, "ndcg": 1.0}, {"rank": 4, "ndcg": 0.4}, {"rank": None, "ndcg": 0.0}]
    s = ev.summarize(rows)
    assert (s["recall@1"], s["recall@5"], s["mrr"]) == (0.333, 0.667, round((1 + 0.25) / 3, 3))
    prev = {"id": 7, "recall_5": 0.9, "recall_10": 0.9, "mrr": 0.5, "ndcg_10": None}
    fails = ev.gate({**s, "recall@10": s["recall@10"]}, {"mrr": 0.6}, 0.05, prev)
    assert any(f.startswith("mrr") and "< 0.6" in f for f in fails)
    assert any("recall@5" in f and "#7" in f for f in fails)
    assert ev.gate({"recall@5": 0.9, "recall@10": 0.9, "mrr": 0.5}, {}, 0.05, prev) == []


def test_suggest_threshold_separates():
    t = ev.suggest_threshold([0.7, 0.65, 0.6], [0.3, 0.35, 0.62])
    assert 0.35 < t["threshold"] <= 0.6 and t["answerable_kept"] == 1.0
    assert ev.suggest_threshold([0.7], []) is None


def test_golden_set_is_well_formed():
    qs = ev.load(GOLDEN)
    assert len(qs) >= 150
    assert len({q["q"] for q in qs}) == len(qs), "duplicate questions"
    for q in qs:
        for e in q["expect"]:
            src, _, path = e.partition(":")
            # discovered child pages are named <parent>--<page>
            assert (src in SOURCES or src.split("--")[0] in SOURCES) and path, e
    covered = {e.split(":")[0] for q in qs for e in q["expect"]}
    assert covered >= SOURCES & covered and len(covered) >= 35
    assert sum(q["none"] for q in qs) >= 10
    assert {q["class"] for q in qs} == set(ev.CLASSES)
    assert {"en", "lv", "ru"} <= {q["lang"] for q in qs}


def test_load_rejects_bad_items(tmp_path):
    f = tmp_path / "g.yaml"
    f.write_text("questions:\n  - {q: x, expect: [a:b], none: true}\n")
    with pytest.raises(ValueError):
        ev.load(f)
    f.write_text("questions:\n  - {q: x, expect: [a:b], class: nope}\n")
    with pytest.raises(ValueError):
        ev.load(f)


def _has_corpus():
    try:
        from docai.db import conn
        with conn() as c:
            return c.execute("SELECT count(*) AS n FROM vector.embeddings").fetchone()["n"] > 1000
    except Exception:
        return False


@pytest.mark.skipif(not _has_corpus(), reason="needs the loaded, embedded corpus")
def test_golden_expectations_exist_in_corpus():
    from docai.db import conn
    missing = []
    with conn() as c:
        for q in ev.load(GOLDEN):
            for e in q["expect"]:
                src, _, path = e.partition(":")
                if not c.execute("""SELECT 1 FROM clause.clauses cl JOIN source.documents d ON d.id=cl.doc_id
                                    WHERE d.valid_to IS NULL AND d.source_id=%s
                                      AND (cl.path=%s OR cl.path LIKE %s OR cl.path LIKE %s) LIMIT 1""",
                                 (src, path, path + "(%", path + " %")).fetchone():
                    missing.append(e)
    assert not missing, missing
