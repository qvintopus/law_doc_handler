"""Internet exposure: named keys + scopes, /v1 prefix, cookie only on GET, CORS, body/rate limits, signed events."""
import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from docai import auth, config


def _db():
    try:
        from docai.db import conn
        with conn() as c:
            c.execute("SELECT 1 FROM ops.api_keys LIMIT 1")
        return True
    except Exception:
        return False


def test_needed_scope():
    assert auth.needed_scope("GET", "/alerts") == "read"
    assert auth.needed_scope("POST", "/search") == "read"
    assert auth.needed_scope("POST", "/search/compact") == "read"
    assert auth.needed_scope("POST", "/alerts/1/review") == "write"
    assert auth.needed_scope("POST", "/mcp") == "write"
    assert auth.needed_scope("GET", "/keys") == "admin"


def test_v1_prefix_and_cookie_only_on_get(monkeypatch):
    from docai.api import app
    monkeypatch.setattr(config.settings(), "api_key", "s3cret")
    c = TestClient(app)
    assert c.get("/v1/health").status_code == 200
    assert c.get("/v1/whoami").status_code == 401
    assert c.get("/.well-known/oauth-protected-resource").status_code == 404   # no OAuth: clients use the key
    r = c.get("/v1/whoami", headers={"X-API-Key": "s3cret"})
    assert r.status_code == 200 and r.json()["scope"] == "admin"
    c.cookies.set("docai_key", "s3cret")
    assert c.get("/whoami").status_code == 200                       # UI links / iframes
    assert c.post("/keys", json={"name": "x"}).status_code == 401    # cookie never authorizes writes


@pytest.mark.skipif(not _db(), reason="database not available")
def test_named_key_scopes(monkeypatch):
    from docai.api import app
    monkeypatch.setattr(config.settings(), "api_key", "s3cret")
    admin = {"Authorization": "Bearer s3cret"}
    c = TestClient(app)
    for k in auth.list_keys():
        if k["name"].startswith("pytest-") and not k["revoked_at"]:
            auth.revoke_key(name=k["name"])
    from docai.db import conn
    with conn() as cx:
        cx.execute("DELETE FROM ops.api_keys WHERE name LIKE 'pytest-%%'")
    r = c.post("/v1/keys", json={"name": "pytest-reader", "scope": "read"}, headers=admin)
    assert r.status_code == 200, r.text
    key, kid = r.json()["key"], r.json()["id"]
    rd = {"X-API-Key": key}
    assert c.get("/v1/whoami", headers=rd).json() == {"key": "pytest-reader", "scope": "read", "auth_enabled": True}
    assert c.get("/v1/collections", headers=rd).status_code == 200
    assert c.put("/v1/collections/x", json={"name": "x", "source_ids": []}, headers=rd).status_code == 403
    assert c.get("/v1/keys", headers=rd).status_code == 403
    assert c.post("/mcp", json={}, headers=rd).status_code == 403
    assert c.delete(f"/v1/keys/{kid}", headers=admin).status_code == 200
    assert c.get("/v1/whoami", headers=rd).status_code == 401           # revoked (cache cleared)
    with conn() as cx:
        cx.execute("DELETE FROM ops.api_keys WHERE name LIKE 'pytest-%%'")


def test_rate_and_body_limits(monkeypatch):
    from docai.api import app
    s = config.settings()
    monkeypatch.setattr(s, "max_body_mb", 0.001)
    c = TestClient(app)
    assert c.post("/listings/check", content=b"x" * 5000, headers={"Content-Type": "application/json"}).status_code == 413
    monkeypatch.setattr(s, "max_body_mb", 25.0)
    monkeypatch.setattr(s, "rate_limit_per_minute", 3)
    codes = [c.get("/whoami").status_code for _ in range(5)]
    assert codes[:3] == [200] * 3 and 429 in codes[3:]
    assert c.get("/health").status_code != 429                          # health stays open


def test_cors_preflight(monkeypatch):
    """CORS is set up when the app is built, so build a fresh app with origins set."""
    import importlib
    monkeypatch.setattr(config.settings(), "cors_origins", "https://app.example.com")
    monkeypatch.setattr(config.settings(), "api_key", "s3cret")
    import docai.api as api
    fresh = importlib.reload(api).app
    try:
        r = TestClient(fresh).options("/v1/search", headers={"Origin": "https://app.example.com",
                                                             "Access-Control-Request-Method": "POST",
                                                             "Access-Control-Request-Headers": "authorization"})
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == "https://app.example.com"
    finally:
        monkeypatch.setattr(config.settings(), "cors_origins", None)
        importlib.reload(api)


def test_event_signature(monkeypatch):
    from docai import notify
    sent = {}

    class R:
        def raise_for_status(self):
            return self

    def fake_post(url, content, headers, timeout):
        sent.update(url=url, body=content, headers=headers)
        return R()
    s = config.settings()
    monkeypatch.setattr(s, "event_webhook_url", "https://hook.example.com/docai")
    monkeypatch.setattr(s, "event_webhook_secret", "whsec")
    monkeypatch.setattr(notify.httpx, "post", fake_post)
    assert notify.emit_event("change.detected", {"source_id": "eu-dsa", "change_id": 7})
    h = sent["headers"]
    want = hmac.new(b"whsec", h["X-Docai-Timestamp"].encode() + b"." + sent["body"], hashlib.sha256).hexdigest()
    assert h["X-Docai-Signature"] == f"sha256={want}"
    assert json.loads(sent["body"])["data"]["change_id"] == 7
