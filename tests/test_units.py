"""Offline tests: URL normalization, schedules, EUR-Lex structure parsing, parts filter, page mapping."""
from docai.crawl.state import schedule_seconds
from docai.crawl.urls import normalize
from docai.model import flatten
from docai.pages import map_pages
from docai.sites import get_reader
from docai.sites.eurlex import apply_parts

HTML = b"""<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8"/><link rel="canonical" href="https://eur-lex.europa.eu/eli/reg/2099/1/oj/eng"/></head><body>
<p class="oj-doc-ti">REGULATION (EU) 2099/1 on testing</p>
<div class="eli-subdivision" id="rct_1"><table><tbody><tr><td><p class="oj-normal">(1)</p></td>
<td><p class="oj-normal">Testing matters.</p></td></tr></tbody></table></div>
<div id="enc_1">
 <div id="cpt_I"><p class="oj-ti-section-1">CHAPTER I</p>
  <div class="eli-title" id="cpt_I.tit_1"><p>GENERAL</p></div>
  <div class="eli-subdivision" id="art_1"><p class="oj-ti-art">Article 1</p>
   <div class="eli-title" id="art_1.tit_1"><p class="oj-sti-art">Definitions</p></div>
   <p class="oj-normal">For the purposes of this Regulation:</p>
   <table><tbody><tr><td><p class="oj-normal">(1)</p></td><td><p class="oj-normal">\xe2\x80\x98seller\xe2\x80\x99 means a person who sells parts;</p></td></tr></tbody></table>
  </div>
 </div>
 <div id="cpt_II\xc2\xa0"><p class="oj-ti-section-1">CHAPTER II</p>
  <div class="eli-subdivision" id="art_2"><p class="oj-ti-art">Article 2</p>
   <div class="eli-title" id="art_2.tit_1"><p class="oj-sti-art">Prohibitions</p></div>
   <div id="002.001"><p class="oj-normal">1.   The following shall be prohibited:</p>
    <table><tbody><tr><td><p class="oj-normal">(a)</p></td><td><p class="oj-normal">selling airbag modules to consumers;</p>
      <table><tbody><tr><td><p class="oj-normal">(i)</p></td><td><p class="oj-normal">including inflators.</p></td></tr></tbody></table>
    </td></tr></tbody></table>
   </div>
   <div id="002.002"><p class="oj-normal">2.   Paragraph 1 applies from 2030.</p></div>
  </div>
 </div>
</div>
<div class="eli-container" id="anx_I"><p class="oj-doc-ti">ANNEX I</p><p class="oj-doc-ti">Banned parts</p>
 <table><tbody><tr><td><p class="oj-normal">1.</p></td><td><p class="oj-normal">Pyrotechnic parts:</p>
  <table><tbody><tr><td><p class="oj-normal">(a)</p></td><td><p class="oj-normal">airbags</p></td></tr></tbody></table></td></tr></tbody></table>
 <table><tbody><tr><td><p class="oj-normal">\xe2\x80\x94</p></td><td><p class="oj-normal">dash item</p></td></tr></tbody></table>
</div>
</body></html>"""


def parsed_rows(parts=None):
    pd = get_reader("eurlex").parse(HTML, {"celex": "32099R0001", "title": "Test Act", "parts": parts}, "en")
    return pd, {r["path"]: r for r in flatten(pd.nodes)}


def test_normalize_drops_noise_and_sorts():
    assert normalize("HTTPS://Eur-Lex.europa.eu:443/x?b=2&utm_source=n&a=1#frag") == "https://eur-lex.europa.eu/x?a=1&b=2"
    assert normalize("https://e.eu/p?uri=CELEX:32024R1689") == "https://e.eu/p?uri=CELEX:32024R1689"


def test_schedules():
    assert schedule_seconds("daily") == 86400
    assert schedule_seconds("12h") == 43200
    assert schedule_seconds("3d") == 3 * 86400
    assert schedule_seconds(None) == 7 * 86400


def test_eurlex_structure_and_paths():
    pd, rows = parsed_rows()
    assert pd.eli.endswith("/eli/reg/2099/1/oj/eng") and pd.doc_type == "regulation"
    for p in ["Recital 1", "Chapter I", "Art. 1", "Art. 1(1)", "Chapter II", "Art. 2", "Art. 2(1)", "Art. 2(1)(a)",
              "Art. 2(1)(a)(i)", "Art. 2(2)", "Annex I", "Annex I 1", "Annex I 1(a)", "Annex I 2"]:
        assert p in rows, p
    assert rows["Art. 2(1)"]["text"] == "The following shall be prohibited:"
    assert rows["Art. 2(1)(a)"]["ancestors"] == ["Chapter II", "Art. 2", "Art. 2(1)"]
    assert "inflators" in rows["Art. 2(1)"]["full_text"]
    assert rows["Art. 2"]["heading"] == "Prohibitions"
    assert rows["Annex I"]["heading"] == "Banned parts"


def test_units():
    _, rows = parsed_rows()
    assert rows["Art. 2(1)"]["is_unit"] and rows["Art. 2(2)"]["is_unit"]
    assert not rows["Art. 2(1)(a)"]["is_unit"]          # inside a paragraph unit
    assert rows["Art. 1(1)"]["is_unit"]                 # definition directly under article
    assert rows["Annex I 1"]["is_unit"] and rows["Recital 1"]["is_unit"]
    assert not rows["Art. 2"]["is_unit"]


def test_parts_filter():
    _, rows = parsed_rows(["art:2"])
    assert "Art. 2(1)(a)" in rows and "Art. 1" not in rows and "Annex I" not in rows and "Recital 1" not in rows
    _, rows = parsed_rows(["chapter:I", "annex:I"])
    assert "Art. 1" in rows and "Art. 2" not in rows and "Annex I 1(a)" in rows


def test_page_mapping():
    _, rows = parsed_rows()
    ordered = sorted(rows.values(), key=lambda r: r["ord"])
    pages = ["REGULATION ... Testing matters. Article 1 Definitions For the purposes of this Regulation: (1) 'seller' means",
             "a person who sells parts; Article 2 Prohibitions 1. The fol-\nlowing shall be prohibited: (a) selling airbag",
             "modules to consumers; (i) including inflators. 2. Paragraph 1 applies from 2030. ANNEX I Banned parts"]
    map_pages(ordered, pages)
    assert rows["Art. 2(1)"]["page_start"] == 2
    assert rows["Art. 2(2)"]["page_start"] == 3


def test_long_leaf_is_chunked():
    from docai.model import Node
    long = "\n".join(f"Line {i} " + "x" * 200 for i in range(40))
    rows = {r["path"]: r for r in flatten([Node("Annex IX", "annex", text=long)])}
    assert not rows["Annex IX"]["is_unit"]
    chunks = [p for p in rows if p.startswith("Annex IX ¶")]
    assert len(chunks) >= 4 and all(rows[p]["is_unit"] for p in chunks)
    assert all(len(rows[p]["text"]) <= 2100 for p in chunks)


def test_tsquery_drops_stopwords_and_stems():
    from docai.search import _tsquery
    q = _tsquery("Which AI practices are prohibited?")
    assert q == "practi:* | prohibi:*"
    assert _tsquery("the of a") is None
