"""Search on a tiny seeded source (runs on an empty database, e.g. CI): word matching, scope, MHTML saved as .html,
rebuild in place after a parser change, and the weak-result flag."""
import pytest

from docai.db import conn

SID = "test-seeded-search"
URL = "https://example.test/seeded"
ENTRY = {"id": SID, "site": "webdoc", "mode": "manual", "title": "Seeded terms", "url": URL,
         "language": "en", "jurisdiction": "platform:test", "doc_type": "terms"}
BODY = """<h1>Seeded terms</h1>
<h2>1. Returns</h2><p>1.1. Buyers may return a zyxwquartz gadget within 14 days of delivery.</p>
<h2>2. Fees</h2><p>2.1. Sellers pay a flimbertonic commission on every completed sale.</p>"""
MHTML = ("From: <Saved by Blink>\r\nSnapshot-Content-Location: " + URL + "\r\nSubject: T\r\nMIME-Version: 1.0\r\n"
         "Content-Type: multipart/related;\r\n\ttype=\"text/html\";\r\n\tboundary=\"BB\"\r\n\r\n--BB\r\n"
         "Content-Type: text/html\r\nContent-Transfer-Encoding: quoted-printable\r\nContent-Location: " + URL +
         "\r\n\r\n" + BODY.replace("=", "=3D").replace("\n", "=\r\n") + "\r\n--BB--\r\n")


def _db():
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM source.documents LIMIT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db(), reason="no database")


@pytest.fixture
def seeded(monkeypatch):
    from docai import ingest
    with conn() as c:
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (SID,))
    monkeypatch.setattr(ingest, "load_manifest", lambda *a, **k: [ENTRY])
    yield ingest
    with conn() as c:
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (SID,))


def _current(c):
    return c.execute("SELECT * FROM source.documents WHERE source_id=%s AND valid_to IS NULL", (SID,)).fetchone()


def test_mhtml_named_html_is_unpacked_and_searchable(seeded):
    from docai.search import Scope, search
    seeded.upload_bytes(ENTRY, MHTML.encode(), "Terms _ Site.html", do_embed=False)
    with conn() as c:
        texts = [r["text"] for r in c.execute("SELECT text FROM clause.clauses WHERE doc_id=%s", (_current(c)["id"],))]
    blob = " ".join(texts)
    assert "zyxwquartz" in blob and "=3D" not in blob and "<p" not in blob and "Saved by Blink" not in blob
    r = search("zyxwquartz", Scope(source_ids=[SID]), mode="keyword", client="test")
    assert r["results"] and r["results"][0]["path"].startswith("1.1")
    assert r["confidence"] is None and r["weak"] is False        # word hits only: no similarity, never "weak"
    assert not search("flimbertonic", Scope(source_ids=["eu-ai-act"]), mode="keyword", client="test")["results"]


def test_rebuild_replaces_version_in_place(seeded, monkeypatch):
    from docai.sites import get_reader
    seeded.upload_bytes(ENTRY, BODY.encode(), "t.html", do_embed=False)
    with conn() as c:
        before = _current(c)
    reader = get_reader("webdoc")
    orig = reader.parse

    def better(data, entry, lang):          # a "parser fix": same snapshot, more text
        doc = orig(data, entry, lang)
        doc.nodes[-1].text = (doc.nodes[-1].text or "") + " Reparsed."
        return doc
    monkeypatch.setattr(type(reader), "parse", lambda self, *a: better(*a))
    seeded.upload_bytes(ENTRY, BODY.encode(), "t.html", do_embed=False, reprocess=True)
    with conn() as c:
        after = _current(c)
        revs = sorted(r["rev"] for r in c.execute("SELECT rev FROM source.documents WHERE source_id=%s", (SID,)))
    assert after["id"] != before["id"] and after["rev"] == before["rev"] == 1
    # no new rev; the old row waits at -rev (hidden) until `docai embed` has reused its vectors and drops it
    assert after["change_kind"] == "reparse" and revs == [-1, 1]
    seeded._drop_rebuilt(SID)
    with conn() as c:
        assert [r["rev"] for r in c.execute("SELECT rev FROM source.documents WHERE source_id=%s", (SID,))] == [1]


def test_weak_flag_from_similarity(monkeypatch):
    from docai import search as s
    monkeypatch.setattr(s, "WEAK_SIMILARITY", 2.0)                  # any meaning hit is below this
    r = s.search("how to train a puppy", s.Scope(), mode="hybrid", limit=3, client="test")
    if r["confidence"] is None:
        pytest.skip("no embeddings / embedding service")
    assert r["weak"] and any("Nothing closely matches" in n for n in r["notes"])
    monkeypatch.setattr(s, "WEAK_SIMILARITY", -1.0)
    assert not s.search("how to train a puppy", s.Scope(), mode="hybrid", limit=3, client="test")["weak"]


def test_ingest_rebuild_reparses_stored_snapshot_without_fetching(seeded, monkeypatch):
    from docai.sites import get_reader
    seeded.upload_bytes(ENTRY, BODY.encode(), "t.html", do_embed=False)
    with conn() as c:
        before = _current(c)
    reader = get_reader("webdoc")
    orig = reader.parse

    def better(data, entry, lang):
        doc = orig(data, entry, lang)
        doc.nodes[-1].text = (doc.nodes[-1].text or "") + " Again."
        return doc
    monkeypatch.setattr(type(reader), "parse", lambda self, *a: better(*a))

    class NoNet:
        def __getattr__(self, name):
            raise AssertionError("a rebuild must not fetch")
    crawl_entry = {**ENTRY, "mode": "crawl"}          # not hand-only: would normally fetch its targets
    r = seeded.ingest_entry(crawl_entry, rebuild=True, do_embed=False, fetcher=NoNet())
    with conn() as c:
        after = _current(c)
    assert r["rebuilt"] == 1 and after["html_snapshot_id"] == before["html_snapshot_id"] and after["id"] != before["id"]
