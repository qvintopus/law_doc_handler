"""Guided intake against the live DB (skipped without it): task → drop file → prefilled URL → complete → version."""
import pytest

from docai import intake
from docai.db import conn

SRC = "zz-test-intake"
ENTRY = {"id": SRC, "site": "webdoc", "mode": "fetch", "title": "Intake test", "language": "en",
         "jurisdiction": "test", "doc_type": "terms", "url": "https://example.test/terms"}
HTML = b"<html><body><main><h1>T</h1><h2>\xc2\xa7 1 Fees</h2><p>1. The fee is 5%.</p></main></body></html>"


def _db() -> bool:
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM crawl.intake_tasks LIMIT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db(), reason="database not available")


@pytest.fixture
def src(monkeypatch):
    monkeypatch.setattr(intake, "load_manifest", lambda *a, **k: [ENTRY])
    monkeypatch.setattr("docai.ingest.load_manifest", lambda *a, **k: [ENTRY])
    from docai.crawl import state
    state.upsert_source(ENTRY)
    u = state.ensure_url(SRC, ENTRY["url"], "html", "en")       # the automatic fetch was blocked → fallback task
    with conn() as c:
        c.execute("UPDATE crawl.urls SET status='blocked', last_error='DataDome captcha' WHERE id=%s", (u["id"],))
    yield
    with conn() as c:
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (SRC,))


def test_intake_flow(src):
    assert intake.sync() >= 1
    task = next(t for t in intake.list_tasks() if t["source_id"] == SRC)
    f = intake.add_file(task["id"], "terms.html", HTML)
    assert f["reference_url"] == ENTRY["url"] and f["url_origin"] == "source"
    with pytest.raises(ValueError):
        intake.complete(task["id"])                       # not accepted yet
    assert intake.accept_prefilled(task["id"]) == 1
    r = intake.complete(task["id"], do_embed=False)
    assert r["status"] == "done" and r["failed"] == 0
    # next session: URL comes from the earlier accepted file
    assert intake.sync() == 0                             # page supplied: URL no longer blocked


def test_mhtml_main_page_and_address():
    mh = (b"From: <Saved by Blink>\r\nSnapshot-Content-Location: https://x.test/terms\r\nMIME-Version: 1.0\r\n"
          b"Content-Type: multipart/related; type=\"text/html\"; boundary=\"B\"\r\n\r\n--B\r\n"
          b"Content-Type: text/html\r\nContent-Transfer-Encoding: quoted-printable\r\n"
          b"Content-Location: https://x.test/terms\r\n\r\n<html><head><meta charset=3D\"utf-8\"></head>"
          b"<body><h1>T=C4=81</h1></body></html>\r\n--B\r\nContent-Type: text/css\r\n"
          b"Content-Location: https://x.test/a.css\r\n\r\nbody{}\r\n--B--\r\n")
    html, url = intake.from_mhtml(mh)
    assert url == "https://x.test/terms" and "Tā".encode() in html and b"charset=\"utf-8\"" in html


def test_reopen_duplicate_reprocess_and_dismiss_keeps_history(src):
    intake.sync()
    tid = next(t for t in intake.list_tasks() if t["source_id"] == SRC)["id"]
    intake.add_file(tid, "terms.html", HTML)
    intake.accept_prefilled(tid)
    assert intake.complete(tid, do_embed=False)["status"] == "done"
    f = intake.get_task(tid)["files"][0]
    intake.reopen_file(f["id"])
    dup = intake.add_file(tid, "terms.html", HTML)
    assert dup["duplicate"]["id"] == f["id"] and dup["same_content"]       # not added twice
    assert len(intake.get_task(tid)["files"]) == 1
    intake.add_file(tid, "terms.html", HTML, replace=True)                 # replace → reprocess
    intake.accept_prefilled(tid)
    r = intake.complete(tid, do_embed=False)
    assert r["failed"] == 0 and r["results"][0]["outcome"] == "reprocessed in place"
    intake.reopen(tid)
    assert intake.dismiss(tid) == "done"                                    # history is never hidden
    assert any(t["id"] == tid for t in intake.list_tasks("done"))


def test_block_reason():
    from docai.intake import block_reason
    assert block_reason("script shell: page text is rendered by JavaScript") == "script_shell"
    assert block_reason("bot challenge page: site blocks automated browsers") == "challenge"
    assert block_reason("bot challenge (AWS WAF): use manual upload") == "challenge"
    assert block_reason("HTTP 403 (try headless browser or manual upload)") == "blocked"
    assert block_reason(None) == "blocked"


def test_stale_task():
    from docai import ingest, intake
    from docai.db import conn
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM crawl.intake_tasks LIMIT 1")
    except Exception:
        pytest.skip("no database")
    sid = "test-stale"
    e = {"id": sid, "site": "webdoc", "mode": "manual", "title": "T", "language": "en",     # no url: hand-only
         "jurisdiction": "platform:test", "doc_type": "terms", "manual": {"refresh_days": 30}}
    orig_i, orig_m = intake.load_manifest, ingest.load_manifest
    intake.load_manifest = ingest.load_manifest = lambda *a, **k: [e] if False else {sid: e}
    intake._entries = lambda: {sid: e}
    try:
        with conn() as c:
            c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))
        ingest.upload_bytes(e, b"<h1>T</h1><p>1. Some terms text that is long enough to parse.</p>", "t.html",
                            original_url="https://example.test/s", do_embed=False)
        with conn() as c:
            c.execute("UPDATE source.documents SET observed_from = now() - interval '60 days' WHERE source_id=%s", (sid,))
        intake.sync()
        with conn() as c:
            t = c.execute("SELECT reason FROM crawl.intake_tasks WHERE source_id=%s AND status='pending'", (sid,)).fetchone()
        assert t and t["reason"] == "stale"
    finally:
        intake.load_manifest, ingest.load_manifest = orig_i, orig_m
        import importlib
        importlib.reload(intake)
        with conn() as c:
            c.execute("DELETE FROM crawl.sources WHERE id=%s", (sid,))


def test_url_sources_are_automatic(monkeypatch):
    """A manual source with a url is fetched; it gets no 'manual_source' task (only a blocked fetch opens one)."""
    from docai.ingest import hand_only
    from docai.crawl import discover
    assert hand_only({"mode": "manual"}) and not hand_only({"mode": "manual", "url": "https://x.test/t"})
    assert discover.child_entry({"id": "p", "site": "webdoc", "mode": "manual"}, "https://x.test/a", "p--a", None)["mode"] == "fetch"
    e = {"id": "zz-test-auto", "site": "webdoc", "mode": "manual", "title": "T", "url": "https://x.test/t", "language": "en"}
    monkeypatch.setattr(intake, "_entries", lambda: {e["id"]: e})
    intake.sync()
    with conn() as c:
        assert not c.execute("SELECT 1 FROM crawl.intake_tasks WHERE source_id=%s AND status='pending'", (e["id"],)).fetchone()
