from fastapi.testclient import TestClient


def test_api_key_required_when_set(monkeypatch):
    from docai import config
    from docai.api import app
    monkeypatch.setattr(config.settings(), "api_key", "s3cret")
    c = TestClient(app)
    assert c.get("/templates").status_code == 401
    assert c.get("/templates", headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.get("/", ).status_code == 200                                   # UI page itself is open
    r = c.get("/templates", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code in (200, 500)                                       # passes auth (500 only without DB)
    monkeypatch.setattr(config.settings(), "api_key", None)
    assert c.get("/templates").status_code in (200, 500)
