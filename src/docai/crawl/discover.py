"""`mode: crawl`: find the legal documents a start page links to (terms, annexes, policies, privacy, rules).

```yaml
- id: ovoko-terms
  site: webdoc
  mode: crawl
  fetch: auto                       # http | browser | auto
  url: https://rrr.lt/en/terms-of-use        # the source's own document
  discover:
    from: [https://rrr.lt/en]       # more pages to read links from (url itself is always read)
    within: /en/                    # only paths under this prefix (default: anywhere on the same host)
    follow: "terms|policy"          # regex on the link's path or text (default: LEGAL below)
    max_pages: 20                   # (default 30)
    depth: 1                        # 2 = also read links on the pages found (default 1)
```

Each page found becomes a child source `<parent>--<slug>` (crawl.discovered) that inherits the parent's site, fetch,
language, jurisdiction and tags (+ `from:<parent>`); `load_manifest()` adds the children, so they are crawled on
schedule, versioned and diffed like any source. A URL that is already another manifest entry's `url` is left to
that entry. Links that disappear get `gone_at`; their documents stay.
"""
import hashlib
import logging
import re
from urllib.parse import urljoin, urlsplit

from ..db import conn
from .urls import normalize

log = logging.getLogger(__name__)

# whole words in the link path or text, in the languages we track
LEGAL = (r"terms?|conditions|polic(?:y|ies)|privacy|rules|agreement|legal|cookies?|gdpr|imprint|"
         r"regulamin\w*|za[łl][aą]cznik\w*|polityk\w*|warunk\w*|prywatno\w*|"
         r"noteikum\w*|privātum\w*|politika|taisykl\w*|s[aą]lyg\w*|privatum\w*|tingimus\w*|privaatsus\w*|"
         r"правил\w*|соглашени\w*|конфиденциальн\w*|agb|datenschutz\w*|impressum|nutzungsbedingungen")
SKIP_EXT = re.compile(r"(?i)\.(jpe?g|png|gif|svg|webp|css|js|zip|mp4|ico)$")
DEFAULT_MAX = 30


def _matcher(pattern: str | None) -> re.Pattern:
    return re.compile(rf"(?i)(?<![^\W\d_])(?:{pattern or LEGAL})(?![^\W\d_])")


def legal_links(data: bytes, base_url: str, entry: dict) -> list[tuple[str, str]]:
    """(url, link text) of legal-looking links on a page, same host as the page, deduplicated, in page order."""
    cfg = entry.get("discover") or {}
    follow = _matcher(cfg.get("follow"))
    within = cfg.get("within")
    hosts = {urlsplit(base_url).hostname, *(cfg.get("hosts") or [])}
    from ..sites.base import html_doc            # UTF-8 unless the page declares otherwise
    try:
        doc = html_doc(data)
    except Exception:
        return []
    out, seen = [], set()
    for a in doc.xpath("//a[@href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = normalize(urljoin(base_url, href))
        sp = urlsplit(url)
        if sp.scheme not in ("http", "https") or sp.hostname not in hosts or SKIP_EXT.search(sp.path):
            continue
        if within and not sp.path.startswith(within):
            continue
        text = re.sub(r"\s+", " ", a.text_content() or a.get("title") or "").strip()
        path_words = re.sub(r"[-_/.]+", " ", sp.path)
        if not (follow.search(path_words) or follow.search(text)):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append((url, text[:200]))
    return out


def child_id(parent_id: str, url: str) -> str:
    from ..sites.webdoc import slug
    sp = urlsplit(url)
    tail = "-".join(x for x in sp.path.strip("/").split("/")[-2:] if x) or sp.hostname or "page"
    if sp.query:
        tail += "-" + sp.query
    return f"{parent_id}--{slug(tail, 60)}"


def _assign_id(c, parent_id: str, url: str, taken: dict[str, str]) -> str:
    """Stable child id for (parent, url): the stored one if known, else child_id(); when two URLs slug to the same
    id (long paths/queries are truncated), the later one gets a short URL hash so ids stay unique."""
    r = c.execute("SELECT child_id FROM crawl.discovered WHERE parent_id=%s AND url=%s", (parent_id, url)).fetchone()
    if r:
        cid = r["child_id"]
    else:
        cid = child_id(parent_id, url)
        owner = taken.get(cid)
        if owner is None:
            row = c.execute("SELECT url FROM crawl.discovered WHERE child_id=%s", (cid,)).fetchone()
            owner = row["url"] if row else None
        if owner is not None and owner != url:
            cid = f"{cid}-{hashlib.sha1(url.encode()).hexdigest()[:8]}"
    taken[cid] = url
    return cid


def child_entry(parent: dict, url: str, child: str, title: str | None) -> dict:
    keep = ("site", "fetch", "language", "jurisdiction", "schedule", "respect_robots", "exclude")
    e = {k: parent[k] for k in keep if k in parent}
    words = f"{url} {title or ''}".lower()
    e.update({
        # linked pages are always fetched automatically; manual upload is only the fallback when a fetch is blocked
        "id": child, "url": url, "mode": "fetch", "parent": parent["id"],
        "title": title or child,
        "doc_type": "policy" if re.search(r"polic|privacy|privat|polityk|cookie|załącznik|zalacznik", words)
        else parent.get("doc_type", "terms"),
        "tags": list(dict.fromkeys([*(parent.get("tags") or []), f"from:{parent['id']}"])),
    })
    return e


def children(parents: list[dict]) -> list[dict]:
    """Child entries of these crawl sources from crawl.discovered (links still on the page)."""
    by_id = {p["id"]: p for p in parents if p.get("mode") in ("crawl", "manual")}
    if not by_id:
        return []
    with conn() as c:
        if not c.execute("SELECT to_regclass('crawl.discovered') IS NOT NULL AS ok").fetchone()["ok"]:
            return []
        rows = c.execute("""SELECT parent_id, url, child_id, title FROM crawl.discovered
                            WHERE parent_id = ANY(%s) AND gone_at IS NULL ORDER BY parent_id, first_seen, url""",
                         (list(by_id),)).fetchall()
    return [child_entry(by_id[r["parent_id"]], r["url"], r["child_id"], r["title"]) for r in rows]


def record(parent: dict, found: list[tuple[str, str]], complete: bool) -> list[dict]:
    """Store what the start pages link to; returns the child entries. `complete` = every start page was read,
    so links not seen now are marked gone."""
    taken: dict[str, str] = {}
    with conn() as c:
        for url, title in found:
            c.execute("""INSERT INTO crawl.discovered (parent_id, url, child_id, title) VALUES (%s,%s,%s,%s)
                         ON CONFLICT (parent_id, url) DO UPDATE SET last_seen = now(), gone_at = NULL,
                           title = coalesce(nullif(EXCLUDED.title, ''), crawl.discovered.title)""",
                      (parent["id"], url, _assign_id(c, parent["id"], url, taken), title or None))
        if complete:
            c.execute("""UPDATE crawl.discovered SET gone_at = now()
                         WHERE parent_id = %s AND gone_at IS NULL AND NOT (url = ANY(%s))""",
                      (parent["id"], [u for u, _ in found]))
    return children([parent])


def add_child(parent: dict, url: str, title: str | None = None) -> dict:
    """A page under a crawl source that was sent by hand (Send to docai) becomes its child."""
    url = normalize(url)
    with conn() as c:
        c.execute("""INSERT INTO crawl.discovered (parent_id, url, child_id, title) VALUES (%s,%s,%s,%s)
                     ON CONFLICT (parent_id, url) DO UPDATE SET last_seen = now(), gone_at = NULL""",
                  (parent["id"], url, _assign_id(c, parent["id"], url, {}), title))
        r = c.execute("SELECT child_id, title FROM crawl.discovered WHERE parent_id=%s AND url=%s",
                      (parent["id"], url)).fetchone()
    return child_entry(parent, url, r["child_id"], r["title"])


def covers(parent: dict, url: str) -> bool:
    """Would this crawl source's discovery accept `url` (same host, under `within`)?"""
    cfg = parent.get("discover") or {}
    sp = urlsplit(normalize(url))
    starts = [parent.get("url"), *(cfg.get("from") or [])]
    hosts = {urlsplit(s).hostname for s in starts if s} | set(cfg.get("hosts") or [])
    return sp.hostname in hosts and (not cfg.get("within") or sp.path.startswith(cfg["within"]))


def start_pages(parent: dict) -> list[str]:
    """The source's own page (its links count too, also when it was sent by hand) and the `from` pages."""
    cfg = parent.get("discover") or {}
    pages = cfg.get("from") or []
    pages = [pages] if isinstance(pages, str) else list(pages)
    return list(dict.fromkeys([*([parent["url"]] if parent.get("url") else []), *pages]))


def limits(parent: dict) -> tuple[int, int]:
    cfg = parent.get("discover") or {}
    return int(cfg.get("max_pages", DEFAULT_MAX)), int(cfg.get("depth", 1))
