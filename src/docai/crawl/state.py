"""crawl.* bookkeeping: sources, runs, per-URL state, snapshots, fetch log.

Every fetch goes through `fetch_url`, which applies the skip rules in order:
already known (normalized URL) → not due → 304 → same content hash. Only real changes
produce a new snapshot.
"""
import json
import logging
import os
import re
import socket
from dataclasses import dataclass
from typing import Callable

from psycopg.types.json import Jsonb

from .. import files
from ..config import settings
from ..db import conn
from .fetcher import Fetcher
from .urls import normalize

log = logging.getLogger(__name__)
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

SCHEDULES = {"hourly": 3600, "daily": 86400, "weekly": 7 * 86400, "monthly": 30 * 86400}


def schedule_seconds(schedule: str | None) -> int:
    """daily | weekly | monthly | hourly | '12h' | '3d'. None → weekly (used only by the scheduler)."""
    if not schedule:
        return SCHEDULES["weekly"]
    if schedule in SCHEDULES:
        return SCHEDULES[schedule]
    m = re.fullmatch(r"(\d+)\s*([hd])", schedule.strip())
    if m:
        return int(m[1]) * (3600 if m[2] == "h" else 86400)
    return SCHEDULES["weekly"]   # cron expressions are interpreted by the scheduler (step 5)


# ── sources & runs ──
def upsert_source(entry: dict) -> None:
    with conn() as c:
        c.execute(
            """INSERT INTO crawl.sources (id, site, mode, schedule, config, tags, enabled)
               VALUES (%(id)s, %(site)s, %(mode)s, %(schedule)s, %(config)s, %(tags)s, %(enabled)s)
               ON CONFLICT (id) DO UPDATE SET site=EXCLUDED.site, mode=EXCLUDED.mode,
                 schedule=EXCLUDED.schedule, config=EXCLUDED.config, tags=EXCLUDED.tags,
                 enabled=EXCLUDED.enabled, updated_at=now()""",
            {"id": entry["id"], "site": entry["site"], "mode": entry.get("mode", "fetch"),
             "schedule": entry.get("schedule"), "config": Jsonb(json.loads(json.dumps(entry, default=str))), "tags": entry.get("tags", []),
             "enabled": entry.get("enabled", True)},
        )


def start_run(source_id: str, trigger: str) -> int:
    with conn() as c:
        return c.execute("INSERT INTO crawl.runs (source_id, trigger) VALUES (%s, %s) RETURNING id",
                         (source_id, trigger)).fetchone()["id"]


def finish_run(run_id: int, stats: dict, status: str = "ok", error: str | None = None) -> None:
    with conn() as c:
        c.execute("UPDATE crawl.runs SET finished_at=now(), stats=%s, status=%s, error=%s WHERE id=%s",
                  (Jsonb(stats), status, error, run_id))


# ── urls ──
def ensure_url(source_id: str, url: str, role: str = "page", language: str | None = None,
               discovered_from: int | None = None, depth: int = 0) -> dict:
    url = normalize(url)
    with conn() as c:
        return c.execute(
            """INSERT INTO crawl.urls (source_id, url, role, language, discovered_from, depth)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (url) DO UPDATE SET role=EXCLUDED.role, language=EXCLUDED.language
               RETURNING *""",
            (source_id, url, role, language, discovered_from, depth),
        ).fetchone()


def claim(url_id: int, lease_minutes: int = 15) -> dict | None:
    """Take a lease on one URL so no other worker fetches it at the same time."""
    with conn() as c:
        return c.execute(
            """UPDATE crawl.urls SET locked_by=%s, locked_until=now() + make_interval(mins => %s),
                      status = CASE WHEN status='queued' THEN 'fetching' ELSE status END
               WHERE id=%s AND (locked_until IS NULL OR locked_until < now()) RETURNING *""",
            (WORKER_ID, lease_minutes, url_id),
        ).fetchone()


def claim_due(limit: int = 10, source_id: str | None = None) -> list[dict]:
    """Scheduler/worker entry point: lease the next due URLs (SKIP LOCKED → safe with many workers)."""
    with conn() as c:
        return c.execute(
            """UPDATE crawl.urls u SET locked_by=%s, locked_until=now() + interval '15 minutes'
               WHERE u.id IN (SELECT id FROM crawl.urls
                              WHERE next_fetch_at <= now() AND status NOT IN ('gone','blocked','failed')
                                AND (locked_until IS NULL OR locked_until < now())
                                AND (%s::text IS NULL OR source_id = %s)
                              ORDER BY next_fetch_at LIMIT %s FOR UPDATE SKIP LOCKED)
               RETURNING u.*""",
            (WORKER_ID, source_id, source_id, limit),
        ).fetchall()


@dataclass
class FetchOutcome:
    result: str                  # not_due | not_modified | unchanged | changed | new | failed | blocked | gone
    snapshot_id: int | None      # current snapshot (new or previous)
    changed: bool                # new content stored


def _log(c, run_id, url_id, result, status=None, nbytes=None, ms=None, error=None):
    c.execute("""INSERT INTO crawl.fetch_log (run_id, url_id, result, http_status, bytes, duration_ms, error)
                 VALUES (%s,%s,%s,%s,%s,%s,%s)""", (run_id, url_id, result, status, nbytes, ms, error))


def _same(u: dict, chash: str, phash: str | None) -> bool:
    """Same content as the stored snapshot when either key matches: the main-content key (page chrome, session ids,
    hidden widgets changed) or the whole-page key (same page, but a parser fix changed what was extracted)."""
    return bool((u.get("content_hash") and chash == u["content_hash"])
                or (phash and phash in (u.get("page_hash"), u.get("content_hash"))))


def _challenge(r) -> str | None:
    ct = (r.content_type or "").lower()
    if not r.data or ("html" not in ct and r.data.lstrip()[:1] != b"<"):
        return None
    from .browser import challenge
    return challenge(r.status, r.data)


def fetch_url(fetcher: Fetcher, run_id: int, u: dict, base_interval: int,
              clean_hash: Callable[[bytes, str | None], str], force: bool = False,
              respect_robots: bool = True, fetch_as: str | None = None,
              headers: dict | None = None,
              page_hash: Callable[[bytes, str | None], str] | None = None) -> FetchOutcome:
    """fetch_as/headers: download from another URL than the one tracked (e.g. Cellar for a EUR-Lex link).
    clean_hash = main-content key; page_hash = whole-page text key (see _same)."""
    s = settings()
    has_snapshot = u["last_snapshot_id"] is not None

    # Rule 2: not due yet
    if not force and has_snapshot:
        with conn() as c:
            due = c.execute("SELECT next_fetch_at <= now() AS due FROM crawl.urls WHERE id=%s", (u["id"],)).fetchone()["due"]
            if not due:
                _log(c, run_id, u["id"], "not_due")
                return FetchOutcome("not_due", u["last_snapshot_id"], False)

    if claim(u["id"]) is None:
        log.info("url %s is leased by another worker; skipping", u["url"])
        return FetchOutcome("not_due", u["last_snapshot_id"], False)

    # Rule 3: conditional GET (only meaningful when we hold the previous content)
    r = fetcher.get(fetch_as or u["url"], etag=u["etag"] if has_snapshot else None,
                    last_modified=u["last_modified"] if has_snapshot else None,
                    respect_robots=respect_robots, extra_headers=headers)
    cap = max(base_interval, min(base_interval * 8, s.max_interval_days * 86400))
    interval = u["interval_seconds"] or base_interval
    # A bot wall / captcha served with 200 is not the page: never store or compare it. With a good snapshot it is
    # a transient failure (retried with backoff, current version kept); without one the URL is blocked.
    from dataclasses import replace
    if r.result == "ok" and (why := _challenge(r)):
        r = replace(r, result="failed" if has_snapshot else "blocked", data=b"",
                    error=f"bot challenge page ({why}); kept the last good snapshot" if has_snapshot else
                    f"bot challenge page ({why}): use the Send to docai button or upload")
    elif r.result == "blocked" and has_snapshot and "robots.txt" not in (r.error or ""):
        r = replace(r, result="failed", error=f"{r.error}; kept the last good snapshot")

    with conn() as c:
        common = dict(id=u["id"], status=r.status)
        if r.result in ("failed", "blocked", "gone"):
            fails = u["fail_count"] + 1
            if r.result == "failed":
                status = "failed" if fails >= s.max_fail_count else ("queued" if not has_snapshot else u["status"])
                if status == "fetching":
                    status = "queued"
                backoff = min(3600 * 2 ** fails, cap)
            else:
                status, backoff = r.result, cap
            c.execute("""UPDATE crawl.urls SET status=%(st)s, fail_count=%(f)s, last_error=%(e)s, http_status=%(status)s,
                         last_fetched_at=now(), next_fetch_at=now() + make_interval(secs => %(b)s),
                         locked_by=NULL, locked_until=NULL WHERE id=%(id)s""",
                      {**common, "st": status, "f": fails, "e": r.error, "b": backoff})
            _log(c, run_id, u["id"], r.result, r.status, None, r.duration_ms, r.error)
            return FetchOutcome(r.result, u["last_snapshot_id"], False)

        if r.result == "not_modified":
            interval = min(interval * 2, cap)
            c.execute("""UPDATE crawl.urls SET status='unchanged', http_status=304, fail_count=0, last_error=NULL,
                         last_fetched_at=now(), interval_seconds=%(i)s, next_fetch_at=now() + make_interval(secs => %(i)s),
                         locked_by=NULL, locked_until=NULL WHERE id=%(id)s""", {**common, "i": interval})
            _log(c, run_id, u["id"], "not_modified", 304, 0, r.duration_ms)
            return FetchOutcome("not_modified", u["last_snapshot_id"], False)

        # 200: Rule 4 — same cleaned content?
        chash = clean_hash(r.data, r.content_type)
        phash = page_hash(r.data, r.content_type) if page_hash else None
        etag, lm = r.headers.get("etag"), r.headers.get("last-modified")
        if has_snapshot and _same(u, chash, phash):
            interval = min(interval * 2, cap)
            c.execute("""UPDATE crawl.urls SET status='unchanged', http_status=%(status)s, fail_count=0, last_error=NULL,
                         etag=%(etag)s, last_modified=%(lm)s, last_fetched_at=now(), interval_seconds=%(i)s,
                         content_hash=%(h)s, page_hash=%(ph)s,
                         next_fetch_at=now() + make_interval(secs => %(i)s), locked_by=NULL, locked_until=NULL
                         WHERE id=%(id)s""", {**common, "etag": etag, "lm": lm, "i": interval, "h": chash, "ph": phash})
            _log(c, run_id, u["id"], "unchanged", r.status, len(r.data), r.duration_ms)
            return FetchOutcome("unchanged", u["last_snapshot_id"], False)

        ref, raw_hash = files.put(r.data, r.content_type)
        snap = c.execute(
            """INSERT INTO crawl.snapshots (url_id, content_hash, raw_hash, file_ref, content_type, bytes, headers)
               VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (u["id"], chash, raw_hash, ref, r.content_type, len(r.data), Jsonb(r.headers)),
        ).fetchone()["id"]
        result = "changed" if has_snapshot else "new"
        c.execute("""UPDATE crawl.urls SET status=%(st)s, http_status=%(status)s, fail_count=0, last_error=NULL,
                     etag=%(etag)s, last_modified=%(lm)s, content_hash=%(h)s, page_hash=%(ph)s, last_snapshot_id=%(snap)s,
                     last_fetched_at=now(), last_changed_at=now(), interval_seconds=%(i)s,
                     next_fetch_at=now() + make_interval(secs => %(i)s), locked_by=NULL, locked_until=NULL
                     WHERE id=%(id)s""",
                  {**common, "st": "changed" if has_snapshot else "fetched", "etag": etag, "lm": lm,
                   "h": chash, "ph": phash, "snap": snap, "i": base_interval})
        _log(c, run_id, u["id"], result, r.status, len(r.data), r.duration_ms)
        return FetchOutcome(result, snap, True)


def record_upload(run_id: int, u: dict, data: bytes, content_type: str,
                  clean_hash: Callable[[bytes, str | None], str], filename: str,
                  page_hash: Callable[[bytes, str | None], str] | None = None) -> FetchOutcome:
    """A manually supplied file goes through the same snapshot/hash rules as a fetch."""
    chash = clean_hash(data, content_type)
    phash = page_hash(data, content_type) if page_hash else None
    with conn() as c:
        if u["last_snapshot_id"] is not None and _same(u, chash, phash):
            c.execute("""UPDATE crawl.urls SET status='unchanged', content_hash=%s, page_hash=%s, last_fetched_at=now()
                         WHERE id=%s""", (chash, phash, u["id"]))
            _log(c, run_id, u["id"], "unchanged", None, len(data), 0)
            return FetchOutcome("unchanged", u["last_snapshot_id"], False)
        ref, raw_hash = files.put(data, content_type)
        snap = c.execute(
            """INSERT INTO crawl.snapshots (url_id, content_hash, raw_hash, file_ref, content_type, bytes, headers)
               VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (u["id"], chash, raw_hash, ref, content_type, len(data), Jsonb({"uploaded_file": filename})),
        ).fetchone()["id"]
        c.execute("""UPDATE crawl.urls SET status=%s, content_hash=%s, page_hash=%s, last_snapshot_id=%s,
                     last_fetched_at=now(), last_changed_at=now(), fail_count=0, last_error=NULL WHERE id=%s""",
                  ("changed" if u["last_snapshot_id"] else "fetched", chash, phash, snap, u["id"]))
        _log(c, run_id, u["id"], "uploaded", None, len(data), 0)
        return FetchOutcome("uploaded", snap, True)


def last_error(url_id: int) -> str | None:
    with conn() as c:
        r = c.execute("SELECT last_error FROM crawl.urls WHERE id=%s", (url_id,)).fetchone()
    return r and r["last_error"]


# ── status views (CLI + MCP) ──
def status_by_source() -> list[dict]:
    with conn() as c:
        return c.execute(
            """SELECT s.id AS source, s.site, s.mode, s.schedule, s.enabled,
                      (SELECT max(started_at) FROM crawl.runs r WHERE r.source_id=s.id) AS last_run,
                      (SELECT status FROM crawl.runs r WHERE r.source_id=s.id ORDER BY started_at DESC LIMIT 1) AS last_run_status,
                      count(u.id) AS urls,
                      count(u.id) FILTER (WHERE u.next_fetch_at <= now() AND u.status NOT IN ('gone','blocked','failed')) AS due,
                      count(u.id) FILTER (WHERE u.status IN ('failed','blocked','gone')) AS problems,
                      (SELECT count(*) FROM crawl.changes ch WHERE ch.source_id=s.id AND ch.review_status='new') AS new_changes,
                      min(u.next_fetch_at) AS next_fetch,
                      (SELECT count(*) FROM source.documents d WHERE d.source_id=s.id AND d.valid_to IS NULL) AS documents,
                      (SELECT max(d.created_at) FROM source.documents d WHERE d.source_id=s.id AND d.valid_to IS NULL)
                        AS last_loaded
               FROM crawl.sources s LEFT JOIN crawl.urls u ON u.source_id=s.id
               GROUP BY s.id ORDER BY s.id"""
        ).fetchall()


def problem_urls(source_id: str | None = None) -> list[dict]:
    with conn() as c:
        return c.execute(
            """SELECT id, source_id, url, status, http_status, fail_count, last_error, last_fetched_at, next_fetch_at
               FROM crawl.urls WHERE status IN ('failed','blocked','gone') AND (%s::text IS NULL OR source_id=%s)
               ORDER BY last_fetched_at DESC NULLS LAST""", (source_id, source_id)).fetchall()


def due_urls(source_id: str | None = None, limit: int = 100) -> list[dict]:
    with conn() as c:
        return c.execute(
            """SELECT id, source_id, url, status, next_fetch_at, interval_seconds FROM crawl.urls
               WHERE next_fetch_at <= now() AND status NOT IN ('gone','blocked','failed')
                 AND (%s::text IS NULL OR source_id=%s) ORDER BY next_fetch_at LIMIT %s""",
            (source_id, source_id, limit)).fetchall()


def runs(source_id: str | None = None, limit: int = 20) -> list[dict]:
    with conn() as c:
        return c.execute(
            """SELECT id, source_id, trigger, status, started_at, finished_at, stats, error FROM crawl.runs
               WHERE (%s::text IS NULL OR source_id=%s) ORDER BY started_at DESC LIMIT %s""",
            (source_id, source_id, limit)).fetchall()


def dumps(obj) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False, indent=2)

