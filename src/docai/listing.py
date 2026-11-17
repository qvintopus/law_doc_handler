"""Listing checker: does a car-part listing hit a banned/restricted rule, and which clauses say so?

Two layers:
  1. rules.yaml — explicit terms (multilingual) → verdict + legal basis clauses (deterministic, explainable);
  2. search over banned-goods/marketplace sources for related clauses the rules may not cover yet.
The result is a pointer for a human or an AI to decide; "no rule matched" is not a clearance.
"""
import re
from pathlib import Path

import yaml

from .search import Scope, search
from .tools import get_clauses

SEVERITY = {"ban": 3, "restrict": 2, "review": 1}


def rules_path() -> Path:
    for p in [Path(__file__).resolve().parents[2] / "rules.yaml", Path("/app/rules.yaml"), Path("rules.yaml")]:
        if p.is_file():
            return p
    raise FileNotFoundError("rules.yaml not found")


def load_rules(path: Path | None = None) -> list[dict]:
    return yaml.safe_load((path or rules_path()).read_text())["rules"]


def _term_re(t: str) -> str:
    return r"(?<![\w])" + re.escape(t.lower())


def match_rules(text: str, rules: list[dict], marketplace: str | None = None) -> list[dict]:
    low = " " + re.sub(r"\s+", " ", text.lower()) + " "
    hits = []
    for r in rules:
        if marketplace and r.get("marketplaces") and marketplace not in r["marketplaces"]:
            continue
        txt = low
        for t in (t for terms in (r.get("unless") or {}).values() for t in terms):   # phrases that are something else
            txt = re.sub(_term_re(t) + r"\w*", " ", txt)
        found = sorted({t for terms in r.get("terms", {}).values() for t in terms
                        if re.search(_term_re(t), txt)})
        if found:
            hits.append({**r, "matched_terms": found})
    return sorted(hits, key=lambda h: -SEVERITY.get(h.get("verdict"), 0))


def check(title: str, description: str = "", marketplace: str | None = None, related: int = 5) -> dict:
    text = f"{title}\n{description}".strip()
    hits = match_rules(text, load_rules(), marketplace)
    rules_out = []
    for h in hits:
        basis = []
        for ref in h.get("legal_basis", []):
            src, _, path = ref.partition(":")
            try:
                basis += [{"clause_id": c["clause_id"], "citation": c["citation"], "text": c["text"]}
                          for c in get_clauses(paths=[path], source_id=src)]
            except LookupError:
                basis.append({"citation": ref, "text": None, "missing": True})
        rules_out.append({"rule": h["id"], "name": h["name"], "verdict": h["verdict"], "note": h.get("note"),
                          "matched_terms": h["matched_terms"], "legal_basis": basis})
    tags = ["topic:banned-goods"] + ([f"marketplace:{marketplace}"] if marketplace else [])
    # sanctions annexes are long customs-code tables that match almost any part name; they aren't a basis here
    rel = search(f"Is it allowed to sell: {title}", Scope(tags=tags, exclude_tags=["topic:sanctions"]),
                 limit=related, client="listing")["results"]
    verdict = hits[0]["verdict"] if hits else "no_rule_matched"
    return {"listing": title, "verdict": verdict, "rules": rules_out,
            "related_clauses": [{"clause_id": r["clause_id"], "citation": r["citation"], "text": r["text"][:600]}
                                for r in rel],
            "note": "Rules list known bans only; read the related clauses. Not legal advice." if not hits else None}
