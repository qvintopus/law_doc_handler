"""Routes behind the admin UI tabs: system overview, alerts filter, watch-list round trip, UI tab wiring."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from docai.api import app


def _db():
    try:
        from docai.db import conn
        with conn() as c:
            c.execute("SELECT 1 FROM ops.alerts LIMIT 1")
        return True
    except Exception:
        return False


db = pytest.mark.skipif(not _db(), reason="database not available")
c = TestClient(app)


def test_ui_has_a_section_and_loader_per_tab():
    html = (Path(__file__).parents[1] / "src/docai/static/index.html").read_text()
    tabs = re.findall(r'<button data-tab="(\w+)"', html)
    assert {"alerts", "watch", "graph", "tags", "collections", "eval", "system"} <= set(tabs)
    for t in tabs:
        assert f'<section id="{t}"' in html, t
        assert f'"{t}"' in html.split("const TABS")[1].split(";")[0], t


@db
def test_system_overview():
    r = c.get("/system")
    assert r.status_code == 200
    j = r.json()
    assert {"documents", "clauses", "embedded", "proposed_edges", "new_alerts"} <= set(j["corpus"])
    assert "api_key" not in j["settings"] and isinstance(j["settings"]["auth"], bool)


@db
def test_alerts_all_filter():
    assert c.get("/alerts?review_status=all").status_code == 200
    assert c.get("/alerts?review_status=bogus").status_code == 422


@db
def test_watchlist_round_trip():
    w = c.post("/watchlists", json={"name": "pytest-watch"}).json()
    try:
        it = c.post(f"/watchlists/{w['id']}/items", json={"source_id": "eu-ai-act", "note": "t"}).json()
        assert it["item_id"]
        assert [i["source_id"] for i in c.get(f"/watchlists/{w['id']}").json()["items"]] == ["eu-ai-act"]
        assert c.delete(f"/watchlist-items/{it['item_id']}").status_code == 200
    finally:
        assert c.delete(f"/watchlists/{w['id']}").json() == {"deleted": w["id"]}
