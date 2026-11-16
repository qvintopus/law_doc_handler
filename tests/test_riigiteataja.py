from pathlib import Path

from docai.model import flatten
from docai.sites import get_reader

XML = (Path(__file__).parent / "fixtures" / "riigiteataja_sample.xml").read_bytes()


def test_riigiteataja_structure():
    pd = get_reader("riigiteataja").parse(XML, {"id": "t"}, "en")
    rows = {r["path"]: r for r in flatten(pd.nodes)}
    assert pd.title == "Test Act" and pd.doc_type == "law" and pd.meta["valid_from"] == "2026-01-01"
    assert {"Chapter 1", "Chapter 1 Division 1", "§ 1", "§ 1(1)", "§ 1(1) pt 1", "§ 1(1¹)", "§ 1¹"} <= set(rows)
    assert rows["§ 1(1) pt 1"]["ancestors"] == ["Chapter 1", "Chapter 1 Division 1", "§ 1", "§ 1(1)"]
    assert rows["§ 1¹"]["text"] == "Single unnumbered text." and rows["§ 1¹"]["is_unit"]
    assert rows["§ 1"]["heading"] == "Airbags"
