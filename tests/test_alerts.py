"""Alerts from graph dependencies and watch-lists."""
import pytest


def test_alert_flow():
    from docai import alerts, graph, ingest
    from docai.db import conn
    from docai.ingest import upload_bytes
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM ops.alerts LIMIT 1")
    except Exception:
        pytest.skip("no database or migration 011 missing")
    sid = "test-alerts"
    entry = {"id": sid, "site": "webdoc", "mode": "manual", "title": "T", "url": "https://example.test/a",
             "language": "en", "jurisdiction": "platform:test", "doc_type": "terms"}
    with conn() as c:
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))
    orig = ingest.load_manifest
    ingest.load_manifest = lambda *a, **k: {sid: entry}
    base = "<h1>T</h1><p>1. Alpha clause is quite long and says something specific about delivery times.</p><p>2. Beta clause covers payment terms for all customers in detail.</p>"
    edited = base.replace("delivery times.", "delivery times within ten days.")
    wl = None
    try:
        upload_bytes(entry, base.encode(), "t.html", original_url="https://example.test/a", do_embed=False)
        with conn() as c:
            did = c.execute("SELECT id FROM source.documents WHERE source_id=%s AND valid_to IS NULL", (sid,)).fetchone()["id"]
            ids = {r["path"]: r["id"] for r in c.execute("SELECT id, path FROM clause.clauses WHERE doc_id=%s", (did,))}
            alpha, beta = ids["1"], ids["2"]
            graph.link_template(c, "test-alert-template", "en", [alpha])       # template depends on clause 1
        wl = alerts.create_watchlist("t")["id"]
        alerts.add_watch_item(wl, clause_id=beta)                               # clause 2 is watched
        upload_bytes(entry, edited.encode(), "t.html", original_url="https://example.test/a", do_embed=False)
        al = alerts.list_alerts("new", source_id=sid)
        assert [a["path"] for a in al] == ["1"]                                 # beta unchanged → no alert
        assert al[0]["affected_templates"] == ["test-alert-template"] and "ten days" in al[0]["new_text"]
        assert alerts.review_alert(al[0]["id"], "confirmed", "check template")["review_status"] == "confirmed"
        # watched clause changing alerts too
        upload_bytes(entry, edited.replace("all customers", "most customers").encode(), "t.html",
                     original_url="https://example.test/a", do_embed=False)
        assert [a["path"] for a in alerts.list_alerts("new", source_id=sid)] == ["2"]
    finally:
        ingest.load_manifest = orig
        with conn() as c:
            c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))
            c.execute("DELETE FROM clause.canonical WHERE source_id='template:test-alert-template'")
            if wl:
                c.execute("DELETE FROM ops.watchlists WHERE id=%s", (wl,))
