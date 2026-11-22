from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DOCAI_", env_file=".env", extra="ignore")

    database_url: str = "postgresql://docai:docai@localhost:5433/docai"
    embed_url: str = "http://localhost:8080"
    gotenberg_url: str = "http://localhost:3000"
    browser_url: str = "http://localhost:11235"      # Crawl4AI (headless Chromium) for `fetch: browser|auto` sources
    browser_token: str = "docai-internal-browser"    # its CRAWL4AI_API_TOKEN (docker-compose.yml sets both)
    embed_model: str = "BAAI/bge-m3"
    embed_batch: int = 16
    files_dir: Path = Path("data/files")
    manifest: Path = Path("sources.yaml")
    user_agent: str = "docai/0.1 (+legal research crawler)"
    min_delay_seconds: float = 2.0          # per domain
    request_timeout: float = 60.0
    max_retries: int = 3
    max_fail_count: int = 5                 # then status=failed, no more automatic retries
    max_interval_days: int = 30             # adaptive recrawl ceiling
    log_level: str = "INFO"
    public_url: str | None = None           # base of links when there's no request to derive it from (separate
                                            # :8001 MCP server, CLI); requests use their own origin
    api_key: str | None = None              # when set, REST + MCP require it (Bearer or X-API-Key)
    mcp_allowed_hosts: str | None = None    # extra Host names MCP accepts when no api_key is set (comma-separated)
    # internet exposure (see docs/DEPLOY.md)
    cors_origins: str | None = None         # comma-separated browser origins allowed to call the API ("*" = any)
    max_body_mb: float = 25.0               # request body limit (uploads included)
    forwarded_allow_ips: str = "127.0.0.1"  # proxies trusted for X-Forwarded-For/Proto (prod compose: Caddy)
    rate_limit_per_minute: int = 240        # per API key (or client IP without one); 0 = off
    # structured JSON events for other systems (change.detected, crawl.failed), HMAC-signed with the secret
    event_webhook_url: str | None = None
    event_webhook_secret: str | None = None
    # notices (all optional; without them notices are only logged in ops.notifications)
    notify_webhook: str | None = None       # Slack/Mattermost/Discord incoming webhook URL
    notify_email_to: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str = "docai@localhost"
    smtp_starttls: bool = True


@lru_cache
def settings() -> Settings:
    return Settings()
