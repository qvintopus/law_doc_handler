"""Stable clause ids and the clause graph."""
import hashlib

import pytest

from docai.graph import match_clauses


def row(path, text):
    return {"path": path, "full_text": text, "content_hash": hashlib.sha256(text.encode()).hexdigest()}


LONG = "The seller shall deliver the goods without undue delay and no later than thirty days after the order. "


def test_match_same_changed_moved_added_deleted():
    old = [row("Art. 1", LONG + "A"), row("Art. 2", "Unique second article about warranty periods and remedies."),
           row("Art. 3", "Third article is going to be removed entirely from the new version."),
           row("Art. 4", "Fourth article keeps its place but will be edited in the next version.")]
    new = [row("Art. 1", LONG + "A"),                                         # same
           row("Art. 2", "Fourth article keeps its place but will be edited in the next version, now longer."),   # edited (fuzzy from Art. 4)
           row("Art. 5", "Unique second article about warranty periods and remedies."),          # moved 2 → 5
           row("Art. 6", "A brand new article about withdrawal rights that did not exist before at all.")]
    m = match_clauses(old, new)
    assert m["pairs"][0] == 0                       # same path+text
    assert m["pairs"][2] == 1                       # moved by identical text
    assert m["pairs"][1] == 3                       # moved + edited, similar text
    assert m["added"] == [3] and m["deleted"] == [2]


def test_same_path_edit_beats_fuzzy():
    old = [row("Art. 1", "Short text one.")]
    new = [row("Art. 1", "Completely different words here.")]
    assert match_clauses(old, new)["pairs"] == {0: 0}


def test_duplicate_text_not_matched_by_hash():
    old = [row("A", "(a) see above"), row("B", "(a) see above")]
    new = [row("C", "(a) see above"), row("D", "(a) see above")]
    m = match_clauses(old, new)
    assert m["pairs"] == {} and m["added"] == [0, 1] and m["deleted"] == [0, 1]


def test_graph_flow():
    from docai import graph, ingest, tools
    from docai.db import conn
    from docai.ingest import upload_bytes
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM clause.edges LIMIT 1")
    except Exception:
        pytest.skip("no database or migration 010 missing")
    sid = "test-graph"
    entry = {"id": sid, "site": "webdoc", "mode": "manual", "title": "T", "url": "https://example.test/g",
             "language": "en", "jurisdiction": "platform:test", "doc_type": "terms"}
    with conn() as c:
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))
    orig = ingest.load_manifest
    ingest.load_manifest = lambda *a, **k: {sid: entry}
    p1 = "<h1>T</h1><p>1. Alpha clause is quite long and says something specific about delivery times.</p><p>2. Beta clause covers payment terms for all customers in detail.</p>"
    p2 = "<h1>T</h1><p>1. Beta clause covers payment terms for all customers in detail.</p><p>2. Alpha clause is quite long and says something specific about delivery times, edited.</p>"
    try:
        for body in (p1, p2):
            upload_bytes(entry, body.encode(), "t.html", original_url="https://example.test/g", do_embed=False)
        with conn() as c:
            did = c.execute("SELECT id FROM source.documents WHERE source_id=%s AND valid_to IS NULL", (sid,)).fetchone()["id"]
            ch = c.execute("SELECT id, diff FROM crawl.changes WHERE source_id=%s", (sid,)).fetchone()
            ids = {r["path"]: r["id"] for r in c.execute("SELECT id, path FROM clause.clauses WHERE doc_id=%s", (did,))}
        assert {m["to"] for m in ch["diff"]["moved"]} >= {"1", "2"} or ch["diff"]["moved"], ch["diff"]
        some = next(iter(ids.values()))
        hist = graph.clause_history(clause_id=some)
        assert len(hist) == 2                       # same canonical id in both versions
        assert tools.get_diff(ch["id"])["items"]
        # edges + tags
        a, b = list(ids.values())[:2]
        graph.add_edge(a, b, "depends_on", "t", "human")
        e = graph.list_edges(clause_id=a, type="depends_on")
        assert e and e[0]["status"] == "confirmed"
        graph.add_edge(a, b, "conflicts_with", "t", "ai")
        pr = graph.list_edges(clause_id=a, type="conflicts_with")[0]
        assert pr["status"] == "proposed"
        assert graph.review_edge(pr["id"], "rejected")["status"] == "rejected"
        assert graph.get_graph(clause_id=a, depth=2)["nodes"]
        graph.add_term("test-term-g", "d")
        graph.tag_clause(a, "test-term-g")
        assert graph.clause_tags(a)[0]["status"] == "proposed"
    finally:
        ingest.load_manifest = orig
        with conn() as c:
            c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))
            c.execute("DELETE FROM clause.vocabulary WHERE term='test-term-g'")
