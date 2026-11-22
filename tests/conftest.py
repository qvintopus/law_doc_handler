"""Tests run without the local .env's API key / public URL (they set them explicitly when needed)."""
import pytest


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    from docai import config
    s = config.settings()
    monkeypatch.setattr(s, "api_key", None)
    monkeypatch.setattr(s, "public_url", None)
    monkeypatch.setattr(s, "rate_limit_per_minute", 0)
    yield
