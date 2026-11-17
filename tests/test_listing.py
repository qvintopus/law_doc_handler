from docai.listing import load_rules, match_rules


def test_rules_match_multilingual_terms():
    rules = load_rules()
    assert [h["id"] for h in match_rules("VW Golf 7 driver AIRBAG module, original", rules)] == ["pyrotechnic-airbag"]
    assert match_rules("Poduszka powietrzna pasażera Audi A4", rules)[0]["id"] == "pyrotechnic-airbag"
    assert match_rules("Drošības spilvens BMW E90", rules)[0]["id"] == "pyrotechnic-airbag"
    assert match_rules("Seat belt pretensioner left", rules)[0]["id"] == "pyrotechnic-pretensioner"
    assert match_rules("Front bumper, silver, no damage", rules) == []
    assert match_rules("Hairbagel stand", rules) == []          # word-start matching, not substrings


def test_airbag_electronics_are_review_not_ban():
    rules = load_rules()
    first = lambda t: [(h["id"], h["verdict"]) for h in match_rules(t, rules)]
    assert first("Airbag control unit SRS module BMW E90") == [("airbag-electronics", "review")]
    assert first("Sterownik poduszek powietrznych Audi A4") == [("airbag-electronics", "review")]
    # the airbag itself is still mentioned → still banned
    assert first("Airbag kit: dashboard airbags + control unit")[0] == ("pyrotechnic-airbag", "ban")
