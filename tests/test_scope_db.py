"""Scope guarantees against the live database (skipped when Postgres or the AI Act is not loaded).
Keyword mode only, so these run without the embedding service."""
import pytest

from docai.search import Scope, Within, search


def _ready() -> bool:
    try:
        from docai.db import conn
        with conn() as c:
            return c.execute("SELECT count(*) AS n FROM source.documents WHERE source_id='eu-ai-act'").fetchone()["n"] > 0
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="database with eu-ai-act not available")


def test_within_path_only_returns_that_part():
    r = search("high-risk AI system", Scope(within=[Within(source_id="eu-ai-act", path="Chapter III")]),
               mode="keyword", limit=30)
    assert r["count"] > 0
    from docai.tools import get_clauses
    for x in r["results"]:
        c = get_clauses(clause_ids=[x["clause_id"]])[0]
        assert x["source_id"] == "eu-ai-act"
        assert c["path"] == "Chapter III" or "Chapter III" in c["ancestors"]


def test_exclude_clause_ids_never_returned():
    first = search("prohibited AI practices", Scope(source_ids=["eu-ai-act"]), mode="keyword", limit=10)
    seen = [x["clause_id"] for x in first["results"]]
    more = search("prohibited AI practices", Scope(source_ids=["eu-ai-act"], exclude_clause_ids=seen),
                  mode="keyword", limit=10)
    assert not set(seen) & {x["clause_id"] for x in more["results"]}


def test_exclude_paths_and_language():
    r = search("transparency obligations", Scope(source_ids=["eu-ai-act"], exclude_paths=["Recitals"], language=["lv"]),
               mode="keyword", limit=20, collapse_languages=False)
    assert all(not x["path"].startswith("Recital") for x in r["results"])
    assert all(x["language"] == "lv" for x in r["results"])


def test_as_of_before_first_version_returns_nothing():
    r = search("artificial intelligence", Scope(source_ids=["eu-ai-act"], as_of="2020-01-01"), mode="keyword")
    assert r["count"] == 0


def test_exact_clause_lookup():
    from docai.tools import get_clauses
    c = get_clauses(paths=["Art. 5(1)(a)"], source_id="eu-ai-act", language="en")
    assert len(c) == 1 and "subliminal" in c[0]["text"] and c[0]["page_start"]
