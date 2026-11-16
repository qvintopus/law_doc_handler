from docai.listing import load_rules, match_rules


def test_rules_match_multilingual_terms():
    rules = load_rules()
    assert [h["id"] for h in match_rules("VW Golf 7 driver AIRBAG module, original", rules)] == ["pyrotechnic-airbag"]
    assert match_rules("Poduszka powietrzna pasażera Audi A4", rules)[0]["id"] == "pyrotechnic-airbag"
    assert match_rules("Drošības spilvens BMW E90", rules)[0]["id"] == "pyrotechnic-airbag"
    assert match_rules("Seat belt pretensioner left", rules)[0]["id"] == "pyrotechnic-pretensioner"
    assert match_rules("Front bumper, silver, no damage", rules) == []
    assert match_rules("Hairbagel stand", rules) == []          # word-start matching, not substrings
