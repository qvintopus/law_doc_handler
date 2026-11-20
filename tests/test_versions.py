"""Own versions: rev counter, official vs silent change, effective/observed axes."""
import pytest

from docai.ingest import classify_change


def test_classify_change():
    assert classify_change("A", "B") == "official_amendment"
    assert classify_change(None, "B") == "official_amendment"
    assert classify_change("A", "A") == "silent_change"
    assert classify_change(None, None) == "silent_change"
    assert classify_change("A", None) == "silent_change"


def test_versions_flow():
    from datetime import date, datetime, timedelta, timezone
    from docai import tools
    from docai.db import conn
    from docai.ingest import upload_bytes
    from docai.search import Scope, scope_sql
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM source.documents LIMIT 1")
    except Exception:
        pytest.skip("no database")
    sid = "test-versions"
    entry = {"id": sid, "site": "webdoc", "mode": "manual", "title": "T", "url": "https://example.test/terms",
             "language": "en", "jurisdiction": "platform:test", "doc_type": "terms"}
    with conn() as c:
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))
    from docai import ingest
    orig = ingest.load_manifest
    ingest.load_manifest = lambda *a, **k: {sid: entry}
    try:
        for body in ("<h1>T</h1><p>1. Alpha text one.</p>", "<h1>T</h1><p>1. Alpha text two.</p>"):
            upload_bytes(entry, body.encode(), "t.html", original_url="https://example.test/terms", do_embed=False)
        with conn() as c:
            did = c.execute("SELECT id FROM source.documents WHERE source_id=%s AND valid_to IS NULL", (sid,)).fetchone()["id"]
        v = tools.list_versions(doc_id=did)["versions"]
        assert [x["rev"] for x in v] == [2, 1]
        assert v[0]["change_kind"] == "silent_change" and v[1]["change_kind"] == "initial"
        assert v[0]["current"] and not v[1]["current"] and v[1]["effective_to"] == v[0]["effective_from"]
        assert v[1]["observed_to"] is not None
        w, p = scope_sql(Scope(source_ids=[sid], observed_at=datetime.now(timezone.utc) + timedelta(days=1)))
        with conn() as c:
            assert [r["id"] for r in c.execute(f"SELECT d.id FROM source.documents d WHERE {w}", p)] == [did]
        w, p = scope_sql(Scope(source_ids=[sid], as_of=date.today() - timedelta(days=30)))
        with conn() as c:
            assert [r["rev"] for r in c.execute(f"SELECT d.rev FROM source.documents d WHERE {w}", p)] in ([1], [])
    finally:
        ingest.load_manifest = orig
        with conn() as c:
            c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))
