"""Search-box query language and refinement. Parser tests always run; DB parts skip without data."""
import pytest

from docai.search import ParsedQuery, parse_query, part_variants


def test_parse_query_operators():
    pq = parse_query('airbag sale "placing on the market" -recital -"motor vehicle" source:"AI Act" '
                     '-source:dsa lang:LV in:art 5(1) -in:Recitals type:article -type:annex e.g:x')
    assert pq.text == "airbag sale e.g:x"
    assert pq.phrases == ["placing on the market"]
    assert pq.exclude == ["recital", "motor vehicle"]
    assert pq.sources == ["AI Act"] and pq.not_sources == ["dsa"]
    assert pq.langs == ["lv"]
    assert pq.parts == ["art 5(1)"] and pq.not_parts == ["Recitals"]
    assert pq.kinds == ["operative"] and pq.not_kinds == ["annex"]


def test_plain_question_unchanged():
    assert parse_query("Can airbags be sold to consumers?") == ParsedQuery(
        text="Can airbags be sold to consumers?", words=["airbags", "sold", "consumers"])


def test_part_variants():
    assert "Art. 5" in part_variants("article 5")
    assert "Art. 5" in part_variants("5. pants")
    assert {"Chapter 3", "Chapter III"} <= set(part_variants("chapter 3"))
    assert "Annex II" in part_variants("annex 2")


def _ready() -> bool:
    try:
        from docai.db import conn
        with conn() as c:
            return c.execute("SELECT count(*) AS n FROM source.documents WHERE source_id='eu-gdpr'").fetchone()["n"] > 0
    except Exception:
        return False


db = pytest.mark.skipif(not _ready(), reason="database with eu-gdpr not available")


@db
def test_operators_only_lists_part_in_order():
    from docai.search import search
    r = search('source:gdpr in:"art 6" lang:en', limit=10)
    assert r["mode"] == "filter"
    assert [x["path"] for x in r["results"]] == ["Art. 6(1)", "Art. 6(2)", "Art. 6(3)", "Art. 6(4)"]


@db
def test_phrase_exclusion_and_refine_are_strict():
    from docai.search import search
    r = search('consent "freely given" source:gdpr -type:recital', mode="keyword", limit=20)
    assert r["results"] and all("freely given" in x["text"].lower() and x["level"] != "recital" for x in r["results"])
    base = search("consent source:gdpr", mode="keyword", limit=40)["results"]
    ref = search("consent source:gdpr", mode="keyword", limit=40, refine='withdraw -"child"')["results"]
    assert 0 < len(ref) < len(base)
    assert all("withdr" in x["text"].lower() and "child" not in x["text"].lower() for x in ref)


@db
def test_within_is_case_and_spelling_tolerant_and_not_prefix():
    from docai.search import Scope, Within, search
    r = search("processing", Scope(source_ids=["eu-gdpr"], within=[Within(path="article 5")]), mode="keyword", limit=20)
    assert r["results"] and all(x["path"].startswith("Art. 5(") or x["path"] == "Art. 5" for x in r["results"])


def test_synonym_slots_cross_languages():
    from docai.search import _keep
    from docai.synonyms import slots
    sl = slots("Can airbags be sold to consumers?", _keep)
    assert [s.text for s in sl] == ["airbags", "sold", "consumers"]
    air = sl[0]
    assert air.group == "airbag" and "drošības spilvens" in air.synonyms and "airbag" not in air.synonyms
    assert "drošīb:* <-> spilve:*" in air.tsquery
    lv = slots("Vai drīkst pārdot drošības spilvenus?", _keep)
    assert [s.group for s in lv] == ["sell", "airbag"]                  # two-word Latvian term is one slot
    assert [s.text for s in slots("air quality of airline", _keep)] == ["air", "quality", "airline"]
    assert slots("consultation", _keep)[0].group is None               # 'consumer' must not swallow 'consult'


def test_query_language_guess():
    from docai.search import query_language
    assert query_language("kas ir patērētājs") == "lv"
    assert query_language("autokapsēta") == "lv"
    assert query_language("Can airbags be sold to consumers?") == "en"
    assert query_language("Как продать подушки безопасности") == "ru"
    assert query_language("airbag") is None                     # one bare term: unsure, no nudge


def test_synonym_expand_whole_term():
    from docai.synonyms import expand
    assert "patērētājs" in expand("consumer")
    assert "consumer" in expand("patērētājs")
    assert expand("brake disc") == ["brake disc"]


def test_centred_query_ranks_like_hub_penalty():
    """Searching with q − λ·c orders clauses exactly like cos(q, x) − λ·(x · c)."""
    import numpy as np
    from docai.search import centered
    rng = np.random.default_rng(1)
    unit = lambda v: v / np.linalg.norm(v)
    xs = [unit(rng.normal(size=16)) for _ in range(40)]
    c = np.mean(xs, axis=0)
    q = unit(rng.normal(size=16))
    lam = 0.6
    qc = centered(q, c, lam)
    by_centred = sorted(range(40), key=lambda i: -float(qc @ xs[i]) / np.linalg.norm(qc))
    by_penalty = sorted(range(40), key=lambda i: -(float(q @ xs[i]) - lam * float(xs[i] @ c)))
    assert by_centred == by_penalty
    assert centered(q, None, lam) is q and centered(q, c, 0) is q


def test_lookup_is_a_few_rare_words():
    from docai.search import is_lookup
    assert is_lookup([3], 25)                  # 'autokapsēta'
    assert is_lookup([3, 12], 25)
    assert not is_lookup([3, 400], 25)         # one common word → a question, not a lookup
    assert not is_lookup([0], 25)              # unknown word: nothing to look up
    assert not is_lookup([1, 1, 1, 1], 25)     # long queries are questions
    assert not is_lookup([3], 0)               # switched off


def test_cite_rewrite():
    from docai.search import cite_rewrite
    a = {"dsa": "eu-dsa", "gdpr": "eu-gdpr", "ptal": "lv-ptal", "ai act": "eu-ai-act", "eu-crd": "eu-crd"}
    assert cite_rewrite("Art. 30 DSA", a) == ('source:eu-dsa in:"Art. 30"', "eu-dsa Art. 30")
    assert cite_rewrite("PTAL 12. pants", a)[0] == 'source:lv-ptal in:"Art. 12"'
    assert cite_rewrite("article 5 of the AI Act", a)[0] == 'source:eu-ai-act in:"Art. 5"'
    assert cite_rewrite("GDPR Article 17 right to erasure", a)[0] == 'source:eu-gdpr in:"Art. 17" right to erasure'
    assert cite_rewrite("what does article 6 say", a) == ("what does article 6 say", None)      # no law named
    assert cite_rewrite("Art. 5 and Art. 6 GDPR", a)[1] is None                                 # two articles
    assert cite_rewrite("source:eu-dsa Art. 30 GDPR", a)[1] is None                             # own operators win
