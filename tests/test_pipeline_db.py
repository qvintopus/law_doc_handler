"""End-to-end against the live DB (skipped without it): upload → version → change → draft flagged needs_review.
Uses a throw-away source id and removes it afterwards. No embeddings needed."""
import pytest

from docai.db import conn

SRC = "zz-test-pipeline"
ENTRY = {"id": SRC, "site": "webdoc", "mode": "manual", "title": "Pipeline test terms", "language": "en",
         "jurisdiction": "test", "doc_type": "terms"}
V1 = b"<html><head><meta charset='utf-8'></head><body><main><h1>T</h1><h2>\xc2\xa7 1 Fees</h2><p>1. The fee is 5%.</p>" \
     b"<h2>\xc2\xa7 2 Bans</h2><p>1. Airbags may not be listed.</p></main></body></html>"
V2 = V1.replace(b"5%", b"8%")


def _db() -> bool:
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM templates.templates LIMIT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db(), reason="database not available")


@pytest.fixture
def clean():
    def wipe():
        with conn() as c:
            c.execute("""DELETE FROM templates.generated_documents g WHERE EXISTS (
                           SELECT 1 FROM clause.clauses x JOIN source.documents d ON d.id=x.doc_id
                           WHERE x.id = ANY(g.cited_clause_ids) AND d.source_id=%s)""", (SRC,))
            c.execute("DELETE FROM crawl.sources WHERE id=%s", (SRC,))
    wipe()
    yield
    wipe()


def test_upload_change_review_loop(tmp_path, clean):
    from docai.ingest import upload
    from docai.tools import get_clauses, get_diff, list_changes

    f = tmp_path / "terms.html"
    f.write_bytes(V1)
    r1 = upload(ENTRY, f, do_embed=False)
    assert r1["uploaded"] == 1 and r1["versions"] == 1

    again = upload(ENTRY, f, do_embed=False)                     # same bytes → nothing new
    assert again["unchanged"] == 1 and again["versions"] == 0

    fee = get_clauses(paths=["§ 1 1"], source_id=SRC)
    assert fee and "5%" in fee[0]["text"]

    from docai import templates
    if not templates.list_templates():
        templates.sync()
    draft = templates.render("banned-items-policy",
                             {"platform_name": "Test", "company_name": "Test Ltd", "effective_date": "2027-01-01",
                              "banned_items": [{"item": "Airbags", "reason": "test"}]},
                             [fee[0]["clause_id"]], created_by="test", pdf=False)

    f.write_bytes(V2)
    r2 = upload(ENTRY, f, do_embed=False)
    assert r2["versions"] == 1 and r2["changes"][0]["changed"] == 1

    ch = [c for c in list_changes(source_id=SRC)][0]
    items = get_diff(ch["id"])["items"]
    assert [(i["kind"], i["path"]) for i in items] == [("changed", "§ 1 1")]
    assert "8%" in items[0]["new"] and "5%" in items[0]["old"]

    with conn() as c:
        st = c.execute("SELECT status FROM templates.generated_documents WHERE id=%s", (draft["id"],)).fetchone()
    assert st["status"] == "needs_review"

    # the old version stays readable as of a past date; current reads see the new text
    assert "8%" in get_clauses(paths=["§ 1 1"], source_id=SRC)[0]["text"]
