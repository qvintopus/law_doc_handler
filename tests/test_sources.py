"""Provenance links, file previews and the reader view. Offline parts always run; DB parts skip without data."""
import pytest
from fastapi.testclient import TestClient

from docai import links



def _ref(url: str) -> str:
    return url.split("/files/", 1)[1]

def test_anchors_eurlex_and_likumilv():
    assert links.anchor("eurlex", "Art. 12(1)(a)") == "art_12"
    assert links.anchor("eurlex", "Art. 6a") == "art_6a"
    assert links.anchor("eurlex", "Recital 3") == "rct_3"
    assert links.anchor("eurlex", "Annex III 1(a)") == "anx_III"
    assert links.anchor("likumilv", "Art. 12(9)") == "p12"
    assert links.anchor("likumilv", "Art. 4¹(2)") == "p4_1"
    assert links.anchor("likumilv", "Transitional 3") == "pn3"
    assert links.anchor("likumilv", "Pt 10.1") == "p10"
    assert links.anchor("webdoc", "§ 4") is None


def test_online_url():
    u = "https://eur-lex.europa.eu/legal-content/EN/TXT/HTML/?uri=CELEX:32024R1689"
    assert links.online("eurlex", u, "Art. 5(1)") == u + "#art_5"
    assert links.online("eurlex", u) == u
    assert links.online("webdoc", "upload://allegro-terms/pl", "§ 1") is None
    assert links.online("webdoc", "https://allegro.pl/regulamin", "§ 1") == "https://allegro.pl/regulamin"


def test_cookie_key_accepted(monkeypatch):
    from docai import config
    from docai.api import app
    monkeypatch.setattr(config.settings(), "api_key", "s3 cret")
    c = TestClient(app)
    assert c.get("/files/snapshots/00/" + "0" * 64 + ".html").status_code == 401
    c.cookies.set("docai_key", "s3%20cret")
    assert c.get("/files/snapshots/00/" + "0" * 64 + ".html").status_code == 404     # past auth, file absent


def _ready() -> bool:
    try:
        from docai.db import conn
        with conn() as c:
            return c.execute("""SELECT count(*) AS n FROM source.documents
                                WHERE source_id='eu-ai-act' AND valid_to IS NULL""").fetchone()["n"] > 0
    except Exception:
        return False


db = pytest.mark.skipif(not _ready(), reason="database with eu-ai-act not available")


def _doc(source_id="eu-ai-act", lang="en"):
    from docai.db import conn
    with conn() as c:
        return c.execute("SELECT * FROM source.documents WHERE source_id=%s AND language=%s AND valid_to IS NULL",
                         (source_id, lang)).fetchone()


@db
def test_doc_source_points_at_eurlex_not_cellar_and_files_exist():
    from docai import files
    from docai.db import conn
    d = _doc()
    with conn() as c:
        s = links.doc_sources(c, [d["id"]])[d["id"]]
    assert s["kind"] == "fetched"
    assert s["online_url"].startswith("https://eur-lex.europa.eu/")
    assert s["file_url"].startswith("http://localhost:8000/files/snapshots/")     # absolute, so AI clients can open it
    assert files.path(_ref(s["file_url"])).is_file()
    if s["pdf_file_url"]:
        assert files.path(_ref(s["pdf_file_url"])).is_file()


@db
def test_anchor_exists_in_stored_snapshot():
    from docai import files
    from docai.db import conn
    d = _doc()
    with conn() as c:
        s = links.doc_sources(c, [d["id"]])[d["id"]]
    html = files.path(_ref(s["file_url"])).read_text("utf-8", errors="replace")
    for path in ("Art. 5(1)", "Recital 3", "Annex III 1"):
        assert f'id="{links.anchor("eurlex", path)}"' in html


@db
def test_search_results_carry_provenance():
    from docai.search import Scope, search
    r = search("prohibited AI practices", Scope(source_ids=["eu-ai-act"]), mode="keyword", limit=3)
    assert r["results"]
    for x in r["results"]:
        assert x["matched_by"] == ["keyword"]
        assert "#art_" in x["source"]["online_url"] or "#rct_" in x["source"]["online_url"] \
            or "#anx_" in x["source"]["online_url"]
        assert x["viewer_url"].endswith(f"#doc/{x['doc_id']}/c/{x['clause_id']}?q=prohibited%20AI%20practices")
        assert x["doc_title"] and x["level"]


@db
def test_reader_view_and_inline_file():
    from docai.api import app
    c = TestClient(app)
    d = _doc()
    v = c.get(f"/documents/{d['id']}/reader").json()
    from docai.db import conn
    with conn() as cx:
        n = cx.execute("SELECT count(*) AS n FROM clause.clauses WHERE doc_id=%s", (d["id"],)).fetchone()["n"]
    assert len(v["clauses"]) == n
    assert {p["language"] for p in v["parallel"]} >= {"lv"}
    assert any(x["anchor"] == "art_5" for x in v["clauses"])
    r = c.get(v["source"]["file_url"])
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("inline")
    assert "sandbox" in r.headers["content-security-policy"]
    art5 = next(x for x in v["clauses"] if x["path"] == "Art. 5")
    lv = next(p["doc_id"] for p in v["parallel"] if p["language"] == "lv")
    assert c.get(f"/documents/{lv}/clause", params={"path": "Art. 5"}).json()["clause_id"] not in (None, art5["id"])
    assert c.get(v["source"]["file_url"], params={"download": 1}).headers["content-disposition"].startswith("attachment")


@db
def test_question_still_finds_results_when_meaning_search_is_down(monkeypatch):
    from docai import embed
    from docai.search import search

    def down(q):
        raise embed.EmbedUnavailable("test: embeddings offline")
    monkeypatch.setattr(embed, "embed_query", down)
    r = search("Can airbags be sold to consumers?", limit=5)
    assert r["mode"] == "keyword" and r["notes"]
    top = r["results"][0]["text"].lower()
    assert "airbag" in top or "spilven" in top                  # English or, via synonyms, Latvian


@db
def test_strictness_loose_finds_partial_strict_needs_all():
    from docai.search import search
    q = "airbags sold to consumers"
    loose = search(q, mode="keyword", limit=20, strictness=0)
    strict = search(q, mode="keyword", limit=20, strictness=1)
    assert loose["count"] > strict["count"]
    assert any(x["source_id"] == "lv-pyrotechnics" for x in loose["results"])   # via 'drošības spilvenu'
    assert loose["synonyms"] and loose["synonyms"][0]["word"] == "airbags"


@db
def test_links_follow_the_request_origin_and_mcp_is_on_the_web_app():
    from docai.api import app
    c = TestClient(app)
    r = c.post("/search", json={"query": "airbag", "limit": 1},
               headers={"Host": "abc.trycloudflare.com", "X-Forwarded-Proto": "https"}).json()["results"][0]
    assert r["viewer_url"].startswith("https://abc.trycloudflare.com/#doc/")
    assert r["source"]["file_url"].startswith("https://abc.trycloudflare.com/files/")
    assert any(getattr(x, "path", None) == "/mcp" for x in app.routes)
