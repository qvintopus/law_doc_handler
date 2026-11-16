"""likumi.lv parser on a small fixture shaped like the real markup (law + MK-rule numbering)."""
from docai.model import flatten
from docai.sites import get_reader
from docai.sites.likumilv import _celex
from docai.tools import path_variants

LAW = """<html><head><meta charset="utf-8"></head><body><div class="doc-body">
<div class='TV206' data-pfx=''>Saeima ir pieņēmusi un Valsts prezidents izsludina šādu likumu:</div>
<div class='TV207' data-pfx=''>Testa likums</div>
<div class='TV212' data-pfx=''>I nodaļa <br>Vispārīgie noteikumi</div>
<div class='TV213' data-num="1" data-pfx='p'><p class='TV213 TVP'><B>1.pants. Likumā lietotie termini</B></p>
 <p class="TV213">Likumā ir lietoti šādi termini:</p>
 <p class="TV213 limenis2">1) <B>pārdevējs</B> — persona, kas pārdod preci;</p>
 <p class="TV213 limenis2">1<SUP>1</SUP>) <B>platforma</B> — tiešsaistes tirdzniecības vieta;</p>
 <p class='labojumu_pamats'>(Ar grozījumiem, kas izdarīti ar 01.01.2026. likumu)</p></div>
<div class='TV212' data-pfx=''>I<SUP>1</SUP> nodaļa <br>Aizliegumi<p class='labojumu_pamats'>(Nodaļa 2026. likuma redakcijā)</p></div>
<div class='TV213' data-num="4_1" data-pfx='p'><p class='TV213 TVP'><B>4.<SUP>1</SUP> pants. Drošības spilveni</B></p>
 <p class="TV213">(1) Aizliegts pārdot:</p>
 <p class="TV213 limenis2">1) drošības spilvenus;</p>
 <p class="TV213 limenis3">a) atsevišķi;</p>
 <p class="TV213">(1<SUP>1</SUP>) Šo daļu piemēro no 2027. gada.</p></div>
<div class='TV214' data-pfx=''>Pārejas noteikumi</div>
<div class='TV213' data-num="1" data-pfx='pn'><p class='TV213 TVP'>1. Likums stājas spēkā 2027. gadā.</p></div>
<div class='TV403' data-pfx=''>Informatīva atsauce uz Eiropas Savienības direktīvām</div>
<div class='TV208' data-pfx='p'><p class='TV213 TVP'>Likumā iekļautas tiesību normas, kas izriet no:</p>
 <p class="TV213 limenis2">1) Eiropas Parlamenta un Padomes direktīvas 2013/29/ES par pirotehnisko izstrādājumu pieejamību;</p></div>
<div class='TV218' data-pfx=''>1. pielikums<br>likumam</div>
<div class='TV212 P218' data-pfx=''>Aizliegto detaļu saraksts</div>
<div class='TV444 P218' data-pfx=''><table><tr><td>Detaļa</td><td>Kods</td></tr></table></div>
</div></body></html>""".encode()

MK = """<html><head><meta charset="utf-8"></head><body><div class="doc-body">
<div class='TV206' data-pfx=''>Ministru kabineta noteikumi Nr. 1</div>
<div class='TV207' data-pfx=''>Testa noteikumi</div>
<div class='TV212' data-pfx=''>I. Vispārīgie jautājumi</div>
<div class='TV213' data-num="1" data-pfx='p'><p class='TV213 TVP'>1. Noteikumi nosaka:</p>
 <p class="TV213 limenis2">1.1. prasības;</p><p class="TV213 limenis2">1.2. termiņus.</p></div>
<div class='TV213' data-pfx='p'><p class='TV213 TVP'>1.<SUP>1</SUP> Ievietots punkts.</p></div>
</div></body></html>""".encode()


def rows(html, i):
    pd = get_reader("likumilv").parse(html, {"likumi_id": i}, "lv")
    return pd, {r["path"]: r for r in flatten(pd.nodes)}


def test_law_structure():
    pd, r = rows(LAW, 1)
    assert pd.doc_type == "law" and pd.title == "Testa likums"
    for p in ["Chapter I", "Art. 1", "Art. 1 pt 1", "Art. 1 pt 1¹", "Chapter I¹", "Art. 4¹", "Art. 4¹(1)",
              "Art. 4¹(1) pt 1", "Art. 4¹(1) pt 1(a)", "Art. 4¹(1¹)", "Transitional 1", "EU references", "Annex 1"]:
        assert p in r, p
    assert r["Chapter I¹"]["heading"] == "Aizliegumi"            # amendment note stripped
    assert r["Art. 4¹"]["heading"] == "Drošības spilveni"
    assert r["Art. 4¹(1) pt 1(a)"]["ancestors"] == ["Chapter I¹", "Art. 4¹", "Art. 4¹(1)", "Art. 4¹(1) pt 1"]
    assert r["Annex 1"]["heading"] == "Aizliegto detaļu saraksts" and "Detaļa | Kods" in r["Annex 1"]["text"]
    assert pd.meta["references"][0]["celex"] == "32013L0029"
    assert "Art. 1" in pd.meta["amendments"]


def test_mk_rules_numbering():
    pd, r = rows(MK, 2)
    assert pd.doc_type == "regulation"
    assert {"Pt 1", "Pt 1.1", "Pt 1.2", "Pt 1¹"} <= set(r)
    assert r["Pt 1.1"]["ancestors"] == ["Chapter I", "Pt 1"]
    assert r["Pt 1¹"]["text"] == "Ievietots punkts."


def test_celex_from_latvian_citations():
    assert _celex("direktīvas 2008/48/EK un direktīvu 87/102/EEK") == ["32008L0048", "31987L0102"]
    assert _celex("direktīvas 99/44/EK") == ["31999L0044"]
    assert _celex("Regulas (EK) Nr. 765/2008 un Regulas (ES) 2019/1020") == ["32008R0765", "32019R1020"]


def test_path_variants():
    assert path_variants("Art. 4.1") == ["Art. 4.1", "Art. 4¹"]
    assert path_variants("Art. 5 (1)(a)") == ["Art. 5(1)(a)"]
