"""Browser crawling: bot-wall detection, legal-link discovery, Send to docai captures. No network or DB needed."""
import pytest
from fastapi.testclient import TestClient

from docai.crawl import discover
from docai.crawl.browser import AutoFetcher, challenge, script_shell
from docai.crawl.fetcher import Response

PAGE = b"""<html><body><nav><a href="/en/parts-list/air-conditioning--ynci">Air conditioning</a>
<a href="/en/cart/">Cart</a><a href="https://other.example/terms">Other site terms</a></nav>
<main><h1>Terms of Use</h1><p>long text</p></main>
<footer><a href="/en/privacy-policy">Privacy policy</a> <a href="/en/chat-terms-of-use#top">Chat terms of use</a>
<a href="/en/regulamin/zalacznik-nr-1-towary-zabronione">Za\xc5\x82\xc4\x85cznik 1</a>
<a href="/en/help">Taisykl\xc4\x97s</a><a href="/logo.png">terms</a><a href="mailto:x@y.z">Terms</a></footer></body></html>"""


def test_challenge_pages_are_recognised():
    cf = b"<html><head><title>Just a moment...</title></head><body><script src='/cdn-cgi/challenge-platform/h/b/cf-chl-x'></script></body></html>"
    dd = b"<html><body><script>var dd={'rt':'c','host':'geo.captcha-delivery.com'}</script></body></html>"
    assert challenge(200, cf) and challenge(403, dd)
    assert challenge(200, b"", "Blocked by anti-bot protection: DataDome captcha")
    assert challenge(200, b"<html><body>" + b"Regulamin " * 800 + b"</body></html>") is None
    # a real page that merely mentions recaptcha in a script is not a wall
    assert challenge(200, b"<html><script>g-recaptcha</script><body>" + b"Terms text " * 600 + b"</body></html>") is None


def test_script_shell():
    assert script_shell(b"<html><body><div id=app></div><script>" + b"x" * 5000 + b"</script></body></html>")
    assert not script_shell(b"<html><body>" + b"Paragraph of terms. " * 50 + b"</body></html>")


def test_legal_links_whole_words_same_host():
    links = discover.legal_links(PAGE, "https://rrr.lt/en/terms-of-use", {"id": "ovoko-terms"})
    urls = [u for u, _ in links]
    assert urls == ["https://rrr.lt/en/privacy-policy", "https://rrr.lt/en/chat-terms-of-use",
                    "https://rrr.lt/en/regulamin/zalacznik-nr-1-towary-zabronione", "https://rrr.lt/en/help"]
    assert dict(links)["https://rrr.lt/en/help"] == "Taisyklės"            # matched on the link text
    within = discover.legal_links(PAGE, "https://rrr.lt/en/x", {"discover": {"within": "/en/regulamin"}})
    assert [u for u, _ in within] == ["https://rrr.lt/en/regulamin/zalacznik-nr-1-towary-zabronione"]
    custom = discover.legal_links(PAGE, "https://rrr.lt/", {"discover": {"follow": "privacy"}})
    assert [u for u, _ in custom] == ["https://rrr.lt/en/privacy-policy"]


def test_child_entries_inherit_from_the_parent():
    parent = {"id": "ovoko-terms", "site": "webdoc", "mode": "crawl", "fetch": "auto", "language": "en",
              "jurisdiction": "platform:ovoko", "doc_type": "terms", "tags": ["marketplace:ovoko"],
              "url": "https://rrr.lt/en/terms-of-use", "discover": {"from": ["https://rrr.lt/en"], "within": "/en/"}}
    cid = discover.child_id("ovoko-terms", "https://rrr.lt/en/privacy-policy")
    assert cid == "ovoko-terms--en-privacy-policy"
    e = discover.child_entry(parent, "https://rrr.lt/en/privacy-policy", cid, "Privacy policy")
    assert e["mode"] == "fetch" and e["fetch"] == "auto" and e["doc_type"] == "policy" and e["parent"] == "ovoko-terms"
    assert e["tags"] == ["marketplace:ovoko", "from:ovoko-terms"] and "discover" not in e
    assert discover.start_pages(parent) == ["https://rrr.lt/en/terms-of-use", "https://rrr.lt/en"]
    assert discover.covers(parent, "https://rrr.lt/en/chat-terms-of-use")
    assert not discover.covers(parent, "https://rrr.lt/lt/taisykles") and not discover.covers(parent, "https://x.lt/en/a")


class _Stub:
    def __init__(self, r):
        self.r, self.calls = r, 0

    def get(self, *a, **kw):
        self.calls += 1
        return self.r


def test_auto_fetch_uses_the_browser_only_when_needed():
    ok = Response("ok", 200, b"<html><body>" + b"Terms. " * 200 + b"</body></html>", "text/html")
    for http_r, expect_browser in [(ok, False),
                                   (Response("blocked", 403, error="HTTP 403"), True),
                                   (Response("blocked", error="disallowed by robots.txt"), False),
                                   (Response("ok", 200, b"<html><body><div id=root></div></body></html>", "text/html"), True),
                                   (Response("ok", 200, b"%PDF-1.7 ...", "application/pdf"), False)]:
        f = AutoFetcher.__new__(AutoFetcher)
        f.http, f.browser = _Stub(http_r), _Stub(Response("ok", 200, b"<html>rendered</html>", "text/html"))
        f.get("https://example.org/terms")
        assert f.browser.calls == int(expect_browser), http_r


def test_capture_parks_the_page_and_needs_the_key_to_read(monkeypatch):
    from docai import config
    from docai.api import app
    from docai.db import conn
    try:
        with conn() as db:
            db.execute("SELECT 1 FROM crawl.captures LIMIT 1")
    except Exception:
        pytest.skip("database not available")
    monkeypatch.setattr(config.settings(), "api_key", "s3cret")
    c = TestClient(app)
    r = c.post("/capture", data={"url": "https://rrr.lt/en/terms-of-use", "title": "Terms", "html": "<html>x</html>"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/#capture/")
    token = r.headers["location"].rsplit("/", 1)[1]
    with conn() as db:
        assert db.execute("SELECT url FROM crawl.captures WHERE token=%s", (token,)).fetchone()["url"] \
            == "https://rrr.lt/en/terms-of-use"
    assert c.get(f"/api/capture/{token}").status_code == 401                 # reading/saving needs the key
    assert c.post(f"/api/capture/{token}", json={}).status_code == 401
    assert c.post("/capture", data={"url": "file:///etc/passwd", "html": "x"}).status_code == 400
    assert c.get("/api/capture/nope", headers={"X-API-Key": "s3cret"}).status_code == 404
