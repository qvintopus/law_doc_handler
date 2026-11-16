"""Polite HTTP fetcher: per-domain delay, robots.txt, conditional GET, retries with backoff."""
import logging
import time
import urllib.robotparser
from dataclasses import dataclass, field

import httpx

from ..config import settings
from .urls import domain

log = logging.getLogger(__name__)


@dataclass
class Response:
    result: str                      # ok | not_modified | gone | blocked | failed
    status: int | None = None
    data: bytes = b""
    content_type: str | None = None
    headers: dict = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0


class Fetcher:
    def __init__(self, min_delay: float | None = None):
        s = settings()
        self.min_delay = s.min_delay_seconds if min_delay is None else min_delay
        self.client = httpx.Client(
            headers={"User-Agent": s.user_agent, "Accept-Language": "en,lv;q=0.8"},
            timeout=s.request_timeout,
            follow_redirects=True,
        )
        self._last: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ── politeness ──
    def _wait(self, host: str):
        last = self._last.get(host)
        if last is not None:
            gap = self.min_delay - (time.monotonic() - last)
            if gap > 0:
                time.sleep(gap)
        self._last[host] = time.monotonic()

    def allowed(self, url: str) -> bool:
        host = domain(url)
        if host not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                self._wait(host)
                r = self.client.get(f"https://{host}/robots.txt")
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                    self._robots[host] = rp
                else:
                    self._robots[host] = None   # no robots.txt → allowed
            except httpx.HTTPError:
                self._robots[host] = None
        rp = self._robots[host]
        return True if rp is None else rp.can_fetch(settings().user_agent, url)

    # ── fetch ──
    def get(self, url: str, etag: str | None = None, last_modified: str | None = None,
            respect_robots: bool = True, extra_headers: dict | None = None) -> Response:
        if respect_robots and not self.allowed(url):
            return Response("blocked", error="disallowed by robots.txt")
        headers = dict(extra_headers or {})
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        host = domain(url)
        err = None
        for attempt in range(settings().max_retries):
            self._wait(host)
            t0 = time.monotonic()
            try:
                r = self.client.get(url, headers=headers)
            except httpx.HTTPError as e:
                err = f"{type(e).__name__}: {e}"
                log.warning("fetch %s attempt %d: %s", url, attempt + 1, err)
                time.sleep(2 ** attempt)
                continue
            ms = int((time.monotonic() - t0) * 1000)
            hdrs = {k.lower(): v for k, v in r.headers.items()
                    if k.lower() in ("etag", "last-modified", "content-type", "content-length", "date")}
            if r.status_code == 304:
                return Response("not_modified", 304, headers=hdrs, duration_ms=ms)
            if r.status_code in (404, 410):
                return Response("gone", r.status_code, headers=hdrs, duration_ms=ms)
            if r.status_code == 202 and r.headers.get("x-amzn-waf-action"):
                return Response("blocked", 202, headers=hdrs, duration_ms=ms,
                                error="bot challenge (AWS WAF): use an official API or manual upload")
            if r.status_code in (401, 403):
                return Response("blocked", r.status_code, headers=hdrs, duration_ms=ms,
                                error=f"HTTP {r.status_code} (try headless browser or manual upload)")
            if r.status_code == 429 or r.status_code >= 500:
                err = f"HTTP {r.status_code}"
                retry_after = r.headers.get("retry-after")
                time.sleep(int(retry_after) if retry_after and retry_after.isdigit() else 2 ** (attempt + 1))
                continue
            if r.status_code >= 400:
                return Response("failed", r.status_code, headers=hdrs, duration_ms=ms, error=f"HTTP {r.status_code}")
            if r.status_code != 200 or not r.content:   # 202/204/empty bodies are never content to store
                return Response("failed", r.status_code, headers=hdrs, duration_ms=ms,
                                error=f"HTTP {r.status_code} with {len(r.content)} bytes")
            return Response("ok", r.status_code, r.content, r.headers.get("content-type"), hdrs, duration_ms=ms)
        return Response("failed", error=err or "retries exhausted")
