"""crawl.discovered child ids stay unique when long URLs slug to the same id (skipped without DB)."""
import pytest

from docai.crawl import discover, state
from docai.db import conn

P = {"id": "zz-test-discover", "site": "webdoc", "mode": "crawl", "url": "https://example.test/terms",
     "language": "en", "jurisdiction": "test"}
LONG = "https://example.test/regulaminy/ustawienia-plikow-cookies-" + "x" * 80


def _db() -> bool:
    try:
        with conn() as c:
            c.execute("SELECT 1 FROM crawl.discovered LIMIT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db(), reason="database not available")


@pytest.fixture
def parent():
    state.upsert_source(P)
    yield P
    with conn() as c:
        c.execute("DELETE FROM crawl.discovered WHERE parent_id=%s", (P["id"],))
        c.execute("DELETE FROM crawl.sources WHERE id=%s", (P["id"],))


def test_colliding_slugs_get_unique_stable_ids(parent):
    a, b = LONG + "?a=1", LONG + "?b=2"
    assert discover.child_id(P["id"], a) == discover.child_id(P["id"], b)
    ids1 = {e["url"]: e["id"] for e in discover.record(parent, [(a, "A"), (b, "B")], True)}
    assert len(set(ids1.values())) == 2
    ids2 = {e["url"]: e["id"] for e in discover.record(parent, [(b, "B"), (a, "A")], True)}
    assert ids1 == ids2                                   # rerun in other order keeps ids
    assert discover.add_child(parent, b)["id"] == ids1[b]
