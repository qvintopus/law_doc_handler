"""Refetch comparison: page chrome / hidden widgets / bot walls never count as a change.
Pure tests always run; the fetch_url flow needs the DB (skipped without it)."""
import pytest

from docai.crawl import state
from docai.crawl.browser import challenge
from docai.crawl.fetcher import Response
from docai.db import conn
from docai.sites import get_reader

E = {"id": "zz-test-refetch", "site": "webdoc", "mode": "fetch", "url": "https://example.test/policy",
     "language": "en", "jurisdiction": "test", "title": "Refetch test"}
BODY = b"<main><h1>Policy</h1><h2>1. Fees</h2><p>The fee is 5%.</p><h2>2. Returns</h2><p>Returns in 14 days.</p>"


def page(nav: bytes = b"", extra: bytes = b"", text: bytes = BODY) -> bytes:
    return b"<html><head><title>Policy</title></head><body><nav>" + nav + b"</nav>" + text + extra + b"</main></body></html>"


R = get_reader("webdoc")


def h(data: bytes, entry: dict = E) -> str:
    return R.content_hash(data, "text/html", entry, "en")


def test_main_content_hash_ignores_chrome_and_hidden_widgets():
    a = page(b"session 9373a1f:1a1f Sign in")
    b = page(b"session 0000beef Hi Jane", b'<div class="hide">Need more help?</div><div hidden>Loading</div>'
                                         b'<div style="display: none">Suggested</div>')
    assert R.clean_hash(a, "text/html") != R.clean_hash(b, "text/html")     # old key: full page text differs
    assert h(a) == h(b) and h(a).startswith("c:")


def test_manifest_exclude_selector():
    a = page()
    b = page(extra=b'<div class="contact_container"><h2>Need more help</h2><p>Contact an agent</p></div>')
    assert h(a) != h(b)
    assert h(a, {**E, "exclude": [".contact_container"]}) == h(b, {**E, "exclude": [".contact_container"]})


def test_real_text_change_is_a_change():
    assert h(page()) != h(page(text=BODY.replace(b"5%", b"6%")))


def test_security_measure_page_is_a_challenge():
    ebay = (b"<html><head><title>Security Measure | eBay</title></head><body><form id='captcha_form'>"
            b"Please verify yourself to continue</form></body></html>")
    assert challenge(200, ebay)
    padded = ebay.replace(b"</form>", b"</form><div>" + b"We use cookies and other technologies. " * 200 + b"</div>")
    assert challenge(200, padded)                       # cookie banner text does not hide the wall


class OneShot:
    def __init__(self, data: bytes):
        self.data = data

    def get(self, url, **kw):
        return Response("ok", 200, self.data, "text/html; charset=utf-8", {})


def _db() -> bool:
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM crawl.urls LIMIT 1")
        return True
    except Exception:
        return False


@pytest.fixture
def url(monkeypatch):
    if not _db():
        pytest.skip("database not available")
    monkeypatch.setattr(state.files, "put", lambda data, ct: (f"test/{len(data)}.html", "raw"))
    state.upsert_source(E)
    with conn() as c:
        c.execute("DELETE FROM crawl.urls WHERE source_id=%s", (E["id"],))
    run = state.start_run(E["id"], "manual")
    yield run, lambda: state.ensure_url(E["id"], E["url"], "html", "en")
    with conn() as c:
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (E["id"],))


def _fetch(run, u, data, hasher=None):
    return state.fetch_url(OneShot(data), run, u, 86400, hasher or (lambda d, ct: h(d)), force=True,
                           page_hash=R.clean_hash)


def test_refetch_flow(url):
    run, get = url
    first = _fetch(run, get(), page(b"Sign in"))
    assert first.result == "new"
    assert _fetch(run, get(), page(b"Hi Jane", b'<div hidden>x</div>')).result == "unchanged"
    wall = b"<html><head><title>Security Measure | eBay</title></head><body><form id=captcha_form></form></body></html>"
    out = _fetch(run, get(), wall)
    assert out.result == "failed" and out.snapshot_id == first.snapshot_id          # wall never stored
    assert get()["status"] != "blocked"                                              # still scheduled
    assert _fetch(run, get(), page(text=BODY.replace(b"5%", b"6%"))).result == "changed"


def test_legacy_hash_still_matches(url):
    run, get = url
    data = page(b"Sign in")
    assert _fetch(run, get(), data).result == "new"
    with conn() as c:                                   # as stored before the main-content key existed
        c.execute("UPDATE crawl.urls SET content_hash=%s, page_hash=NULL WHERE id=%s",
                  (R.clean_hash(data, "text/html"), get()["id"]))
    assert _fetch(run, get(), data).result == "unchanged"
    assert get()["content_hash"].startswith("c:") and get()["page_hash"]     # upgraded in place


def test_parser_fix_is_not_a_page_change(url):
    run, get = url
    data = page(b"Sign in")
    assert _fetch(run, get(), data).result == "new"
    fixed = lambda d, ct: "c:other-parser-output"       # noqa: E731 — same bytes, different extraction
    assert _fetch(run, get(), data, fixed).result == "unchanged"


class Walled:
    def get(self, url, **kw):
        return Response("blocked", 403, error="Blocked by anti-bot protection: Cloudflare JS challenge")


def test_browser_wall_with_snapshot_stays_scheduled(url):
    run, get = url
    first = _fetch(run, get(), page())
    out = state.fetch_url(Walled(), run, get(), 86400, lambda d, ct: h(d), force=True)
    assert out.result == "failed" and out.snapshot_id == first.snapshot_id and get()["status"] != "blocked"


ALLEGRO = """<html><body><main><nav>Allegro &gt; Regulamin</nav><a href="#c">Przejdź</a></main>
<div><h2>Regulamin Allegro</h2><h3>Spis treści</h3><h4>I. POSTANOWIENIA OGÓLNE</h4>
<ul><li><a href="#a4">Artykuł 4. TOWARY ZAKAZANE</a></li></ul>
<h3>II. POSTANOWIENIA SZCZEGÓŁOWE</h3><h4>Artykuł 4. TOWARY ZAKAZANE</h4>
<p>4.1.</p><p>Sprzedający zobowiązują się do niewystawiania Towarów, którymi obrót narusza prawo.</p>
<p>4.2.</p><p>Zabronione jest oferowanie przedmiotów wymienionych w Załączniku nr 1 do Regulaminu.</p>
<p>W ramach nowego Konta liczba Ofert nie może przekroczyć 20.000.</p>
<p>Spółka</p></div></body></html>""".encode()


def test_allegro_layout_main_outside_landmark_split_numbers_and_toc():
    from docai.model import flatten
    rows = flatten(R.parse(ALLEGRO, {"id": "x", "site": "webdoc", "url": "https://x/"}, "pl").nodes)
    by = {r["path"]: r["full_text"] for r in rows}
    assert "Art. 4" in by and by["4.1"].startswith("4.1. Sprzedający")          # terms found beside <main>
    assert "20.000" in by["4.2"]                                                 # follow-on sentence joins 4.2
    assert not any("spis" in p for p in by)                                      # table of contents skipped
    assert any(t == "Spółka" for t in by.values())                               # short heading-like line kept apart
