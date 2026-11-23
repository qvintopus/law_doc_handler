"""Headless-browser fetching through Crawl4AI (docker service `crawl4ai`), for pages that need JavaScript.

Same contract as `Fetcher.get()`: robots.txt is checked and the per-host delay applies before the browser is
asked, and the honest docai User-Agent is sent. No stealth, CAPTCHA solving or proxies: a page that answers with a
bot challenge is reported as `blocked`, and the user sends it from their own browser instead (Send to docai button,
`upload_document`, `docai upload`).

`fetch:` in sources.yaml picks the fetcher: http (default) | browser | auto (plain HTTP first; the browser only when
that is refused or returns a challenge / script-only page).
"""
import logging
import re
import time

import httpx

from ..config import settings
from .fetcher import Fetcher, Response
from .urls import domain

log = logging.getLogger(__name__)

BLOCK_HINT = ("site blocks automated browsers: open the page in your browser and use the Send to docai button "
              "(or upload_document / docai upload)")
# Bot-challenge pages (Cloudflare, DataDome, PerimeterX, Imperva, AWS WAF, generic CAPTCHAs)
CHALLENGE = re.compile(
    rb"(?i)<title>\s*just a moment|cf-chl-|challenges\.cloudflare\.com|captcha-delivery\.com|geo\.captcha|"
    rb"datadome|px-captcha|_incapsula_resource|awswaf|g-recaptcha|h-captcha|hcaptcha\.com/1/api|captcha_form")
# A wall's own title: decisive even on pages padded with cookie banners and scripts.
CHALLENGE_TITLE = re.compile(
    rb"(?i)<title[^>]*>\s*(?:security measure|access denied|attention required|pardon our interruption|"
    rb"are you a robot|just a moment)")


def challenge(status: int | None, data: bytes, error: str | None = None) -> str | None:
    """Why this response is a bot wall rather than the page, or None."""
    if error and re.search(r"(?i)anti-bot|captcha|blocked", error):
        return error
    head = data[:200_000]
    if CHALLENGE_TITLE.search(head[:20_000]):
        return "bot challenge page"
    if CHALLENGE.search(head) and len(_text(head)) < 3000:
        return "bot challenge page"
    if status in (401, 403, 429):
        return f"HTTP {status}"
    return None


def _text(html: bytes) -> str:
    html = re.sub(rb"(?is)<(script|style|noscript)\b.*?</\1>", b" ", html)
    return re.sub(r"\s+", " ", re.sub(rb"<[^>]+>", b" ", html).decode("utf-8", "replace")).strip()


def script_shell(data: bytes) -> bool:
    """An HTML page with almost no text: content is rendered by JavaScript."""
    return data.lstrip()[:1] == b"<" and len(_text(data[:500_000])) < 400


class BrowserFetcher:
    def __init__(self, http: Fetcher | None = None):
        self.http = http or Fetcher()
        self._own_http = http is None
        s = settings()
        self.client = httpx.Client(base_url=s.browser_url.rstrip("/"), timeout=180,
                                   headers={"Authorization": f"Bearer {s.browser_token}"})

    def close(self):
        self.client.close()
        if self._own_http:
            self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def get(self, url: str, etag: str | None = None, last_modified: str | None = None,
            respect_robots: bool = True, extra_headers: dict | None = None) -> Response:
        if respect_robots and not self.http.allowed(url):
            return Response("blocked", error="disallowed by robots.txt")
        self.http._wait(domain(url))
        body = {"urls": [url],
                "browser_config": {"type": "BrowserConfig",
                                   "params": {"headless": True, "user_agent": settings().user_agent}},
                "crawler_config": {"type": "CrawlerRunConfig",
                                   # pages with chat widgets/trackers never go network-idle: wait for the DOM,
                                   # then give scripts a moment to render the text
                                   "params": {"cache_mode": "bypass", "wait_until": "domcontentloaded",
                                              "delay_before_return_html": 3.0, "page_timeout": 60000}}}
        t0 = time.monotonic()
        try:
            r = self.client.post("/crawl", json=body)
        except httpx.HTTPError as e:
            return Response("failed", error=f"browser service at {settings().browser_url} not reachable "
                                            f"(docker compose up -d crawl4ai): {type(e).__name__}")
        ms = int((time.monotonic() - t0) * 1000)
        if r.status_code != 200:
            return Response("failed", r.status_code, duration_ms=ms, error=f"browser service HTTP {r.status_code}")
        res = (r.json().get("results") or [{}])[0]
        data = (res.get("html") or "").encode()
        status = res.get("status_code")
        why = challenge(status, data, None if res.get("success") else res.get("error_message"))
        if why:
            return Response("blocked", status, duration_ms=ms, error=f"{why}: {BLOCK_HINT}")
        if status in (404, 410):
            return Response("gone", status, duration_ms=ms)
        if not res.get("success") or not data:
            return Response("failed", status, duration_ms=ms, error=res.get("error_message") or "empty page")
        return Response("ok", status or 200, data, "text/html; charset=utf-8", {"content-type": "text/html"},
                        duration_ms=ms)


class AutoFetcher:
    """Plain HTTP first; the browser when HTTP is refused, challenged, or the page is only a script shell."""

    def __init__(self, http: Fetcher | None = None):
        self.http = http or Fetcher()
        self.browser = BrowserFetcher(self.http)
        self._own_http = http is None

    def close(self):
        self.browser.client.close()
        if self._own_http:
            self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def get(self, url: str, etag: str | None = None, last_modified: str | None = None,
            respect_robots: bool = True, extra_headers: dict | None = None) -> Response:
        r = self.http.get(url, etag, last_modified, respect_robots, extra_headers)
        if r.error == "disallowed by robots.txt" or r.result in ("not_modified", "gone"):
            return r
        html = r.result == "ok" and "html" in (r.content_type or "")
        if r.result == "blocked" or (r.result == "failed" and r.status in (429, 503)) \
                or (html and (challenge(r.status, r.data) or script_shell(r.data))):
            log.info("fetch %s: %s → trying the browser", url, r.error or "challenge/script page")
            shell = html and not challenge(r.status, r.data)
            b = self.browser.get(url, respect_robots=False, extra_headers=extra_headers)
            if shell and (b.result != "ok" or script_shell(b.data or b"")):
                return Response("blocked", r.status, duration_ms=b.duration_ms,
                                error=f"script shell: page text is rendered by JavaScript and the browser did not "
                                      f"get it ({b.error or 'still empty'}): {BLOCK_HINT}")
            return b
        return r


def fetcher_for(entry: dict, http: Fetcher):
    """The fetcher a source asks for (`fetch:` key); shares the HTTP fetcher's robots cache and delays."""
    kind = entry.get("fetch", "http")
    if kind == "browser":
        return BrowserFetcher(http)
    if kind == "auto":
        return AutoFetcher(http)
    return http
