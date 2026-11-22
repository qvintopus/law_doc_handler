"""EUR-Lex/Cellar layouts other than the OJ format: consolidated texts and the old flat <p> layout."""
import datetime as dt

from docai.crawl.fetcher import Fetcher
from docai.model import flatten
from docai.sites import get_reader
from docai.sites import eurlex

CONSOLIDATED = """<html><body>
<p class="title-doc-first">DIRECTIVE 2099/1/EU on testing</p>
<p class="title-doc-first">DIRECTIVE 2099/1/EU on testing</p>
<div class="eli-subdivision" id="enc_1"><div id="cpt_I">
 <p class="title-division-1">CHAPTER I</p><p class="title-division-2">GENERAL</p>
 <p class="modref"><a>▼M2</a></p>
 <div class="eli-subdivision" id="art_6a">
  <p class="title-article-norm">Article 6a</p>
  <div class="eli-title" id="art_6a.tit_1"><p class="stitle-article-norm">Online marketplaces</p></div>
  <div class="norm"><span class="no-parag">1.  </span>
   <div class="norm inline-element"><p class="norm inline-element">The provider shall inform the consumer:</p>
    <div class="grid-container grid-list"><div class="list grid-list-column-1"><span>(a) </span></div>
     <div class="grid-list-column-2"><p class="norm">whether the seller is a trader;</p></div></div>
   </div></div>
  <div class="norm"><span class="no-parag">2.  </span><p class="norm inline-element">Member States may add more.</p></div>
  <div class="norm"><span class="no-parag">3.  </span>
   <div class="norm inline-element">Text placed straight in the div, as in Reg. 833/2014 Art. 3h(1).</div></div>
 </div></div></div>
<div id="anx_I"><p class="title-annex-1">ANNEX I</p><p class="norm">Model form.</p></div>
</body></html>""".encode()

OLD_EN = b"""<html><body><p>Directive 2099/2/EC of the European Parliament on old things</p>
<p>Whereas:</p><p>(1) Old acts matter.</p><p>HAVE ADOPTED THIS DIRECTIVE:</p>
<p>CHAPTER I</p><p>GENERAL PROVISIONS</p><p>Article 1</p><p>Scope</p>
<p>1. This Directive applies to:</p><p>(a) parts;</p><p>(i) used parts,</p><p>(b) tools.</p>
<p>2. It does not apply to cars.</p><p>Article 2</p><p>Member States shall comply.</p>
<p>Done at Brussels, 8 June 2000.</p><p>(1) OJ C 30, 5.2.1999, p. 4.</p>
<p>ANNEX</p><p>DEROGATIONS</p><p>- copyright,</p></body></html>"""

OLD_LV = """<html><body><p>Eiropas Parlamenta Direktīva 2099/2/EK par vecām lietām</p>
<p>tā kā:</p><p>(1) Vecie akti ir svarīgi.</p><p>IR PIEŅĒMUŠI ŠO DIREKTĪVU.</p>
<p>I NODAĻA</p><p>VISPĀRĪGI NOTEIKUMI</p><p>1. pants</p><p>Joma</p>
<p>1. Šo direktīvu piemēro:</p><p>a) detaļām;</p><p>i) lietotām detaļām,</p><p>b) instrumentiem.</p>
<p>2. To nepiemēro automašīnām.</p><p>2. pants</p><p>Dalībvalstis izpilda.</p>
<p>Briselē, 2000. gada 8. jūnijā.</p><p>PIELIKUMS</p><p>ATKĀPES</p><p>- autortiesības,</p></body></html>""".encode()


def _paths(data, celex="32099L0001", lang="en"):
    d = get_reader("eurlex").parse(data, {"celex": celex}, lang)
    return d, {r["path"]: r for r in flatten(d.nodes)}


def test_consolidated_layout():
    d, rows = _paths(CONSOLIDATED)
    assert d.title == "DIRECTIVE 2099/1/EU on testing"          # repeated title block not doubled
    assert rows["Chapter I"]["heading"] == "GENERAL"
    assert rows["Art. 6a"]["heading"] == "Online marketplaces"
    assert rows["Art. 6a(1)(a)"]["text"] == "whether the seller is a trader;"
    assert rows["Art. 6a(2)"]["text"] == "Member States may add more."
    assert rows["Art. 6a(3)"]["text"].startswith("Text placed straight in the div")   # leaf div text is kept
    assert "▼M2" not in "".join(r["full_text"] for r in rows.values())
    assert "Annex I" in rows


def test_old_flat_layout_en_and_lv_share_paths():
    d_en, en = _paths(OLD_EN)
    d_lv, lv = _paths(OLD_LV, lang="lv")
    assert d_en.title.startswith("Directive 2099/2/EC")
    assert set(en) == set(lv)
    for p in ["Recital 1", "Chapter I", "Art. 1(1)(a)", "Art. 1(1)(a)(i)", "Art. 1(1)(b)", "Art. 1(2)", "Art. 2", "Annex"]:
        assert p in en, p
    assert en["Art. 1"]["heading"] == "Scope" and lv["Art. 1"]["heading"] == "Joma"
    assert en["Art. 2"]["text"] == "Member States shall comply."
    assert "OJ C 30" not in en["Art. 2"]["full_text"]          # footnotes after "Done at" are dropped
    assert en["Annex"]["heading"] == "DEROGATIONS"


def test_parts_ranges_include_lettered_articles():
    assert eurlex._in_ranges("3k", "1-99") and eurlex._in_ranges("2a", "2") is False
    assert eurlex._in_ranges("XXIII", "XVIII,XXIII")


def test_latest_consolidated_ignores_future_versions(monkeypatch):
    class R:
        def raise_for_status(self): pass
        def json(self):
            vals = ["02014R0833-20270101", "02014R0833-20260724", "02014R0833-20260424", "02014R0833-20260724-x"]
            return {"results": {"bindings": [{"c": {"value": v}} for v in vals]}}
    monkeypatch.setattr(eurlex.httpx, "get", lambda *a, **k: R())
    assert eurlex.latest_consolidated("32014R0833", dt.date(2026, 11, 16)) == "02014R0833-20260724"


def test_targets_fetch_from_cellar_and_skip_pdf_for_consolidated(monkeypatch):
    r = get_reader("eurlex")
    t = r.targets({"celex": "32019R1150", "languages": ["lv"]})
    assert [x.role for x in t] == ["html", "pdf"]
    assert t[0].url.startswith("https://eur-lex.europa.eu/") and t[0].fetch.endswith("/celex/32019R1150")
    assert t[0].headers["Accept-Language"] == "lav"
    monkeypatch.setitem(eurlex._resolved, "32011L0083", "02011L0083-20260927")
    t = r.targets({"celex": "32011L0083", "consolidated": True, "languages": ["en"]})
    assert [x.role for x in t] == ["html"] and "02011L0083-20260927" in t[0].fetch


def test_fetcher_never_stores_challenge_or_empty_bodies(monkeypatch):
    import httpx
    responses = {"https://x.test/waf": httpx.Response(202, headers={"x-amzn-waf-action": "challenge"}),
                 "https://x.test/empty": httpx.Response(202)}
    f = Fetcher(min_delay=0)
    monkeypatch.setattr(f.client, "get", lambda url, headers=None: responses[url])
    assert f.get("https://x.test/waf", respect_robots=False).result == "blocked"
    assert f.get("https://x.test/empty", respect_robots=False).result == "failed"


FLAT_CONSOLIDATED = """<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8"/></head><body>
<p class="title-doc-first">DIREKTĪVA 2099/3/EK</p>
<p class="title-article-norm">1. pants</p><p class="stitle-article-norm">Mērķi</p><p class="norm">Mērķis ir tests.</p>
<p class="title-article-norm">2. pants</p><p class="stitle-article-norm">Definīcijas</p><p class="norm">Šajā direktīvā:</p>
<div class="grid-container grid-list"><div class="list grid-list-column-1"><span>1) </span></div>
 <div class="grid-list-column-2"><p class="norm">“detaļa” nozīmē detaļu;</p></div></div>
<p class="title-annex-1">I PIELIKUMS</p><p class="norm">Prasības.</p>
</body></html>""".encode()


def test_flat_consolidated_layout():
    _, rows = _paths(FLAT_CONSOLIDATED, lang="lv")
    assert rows["Art. 1"]["heading"] == "Mērķi" and rows["Art. 1"]["text"] == "Mērķis ir tests."
    assert rows["Art. 2(1)"]["text"] == "“detaļa” nozīmē detaļu;"
    assert "Annex I" in rows


def test_failed_consolidated_lookup_keeps_last_known_text(monkeypatch):
    """A SPARQL outage must not swap a consolidated source back to the act as adopted (drops amendments)."""
    monkeypatch.setattr(eurlex, "latest_consolidated", lambda celex: None)
    monkeypatch.setattr(eurlex, "_resolved", {})
    monkeypatch.setattr(eurlex, "_last_consolidated", lambda e: "02005L0029-20260927")
    assert eurlex.effective_celex({"id": "x", "celex": "32005L0029", "consolidated": True}) == "02005L0029-20260927"
    monkeypatch.setattr(eurlex, "_resolved", {})
    monkeypatch.setattr(eurlex, "_last_consolidated", lambda e: None)
    assert eurlex.effective_celex({"id": "x", "celex": "32005L0029", "consolidated": True}) == "32005L0029"
