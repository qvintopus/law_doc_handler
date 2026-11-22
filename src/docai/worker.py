"""Scheduler and worker (Procrastinate: a job queue inside the same Postgres — no Redis).

  tick (every 10 min): sync sources.yaml into crawl.sources, queue `ingest_source` for every due source.
  ingest_source(source_id): fetch → parse → version → embed, then send notices for changes/failures.
A source is due when it has never been fetched, when any of its URLs reached next_fetch_at, or — for a cron
`schedule:` such as '0 6 * * 1' — when the last cron time passed since its last run.
One job per source at a time (queueing_lock + lock), so ticks never pile up duplicate work.
"""
import logging
from datetime import datetime, timezone

import procrastinate
from croniter import croniter

from . import notify
from .config import settings
from .db import conn

log = logging.getLogger(__name__)

app = procrastinate.App(connector=procrastinate.PsycopgConnector(conninfo=settings().database_url))


def _is_cron(schedule: str | None) -> bool:
    return bool(schedule) and len(schedule.split()) == 5


def sync_manifest() -> int:
    """Manifest → crawl.sources (new/changed entries picked up without restarting anything)."""
    from .crawl import state
    from .ingest import load_manifest
    try:
        entries = load_manifest()
    except FileNotFoundError:
        return 0
    for e in entries:
        state.upsert_source(e)
    with conn() as c:   # entries removed from the manifest stop being scheduled (history is kept)
        c.execute("UPDATE crawl.sources SET enabled=false WHERE NOT (id = ANY(%s)) AND enabled",
                  ([e["id"] for e in entries],))
    return len(entries)


def due_sources(now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    with conn() as c:
        rows = c.execute(
            """SELECT s.id, s.schedule, s.mode,
                      (SELECT max(started_at) FROM crawl.runs r WHERE r.source_id=s.id AND r.trigger='schedule') AS last_run,
                      (SELECT count(*) FROM crawl.urls u WHERE u.source_id=s.id) AS urls,
                      (SELECT count(*) FROM crawl.urls u WHERE u.source_id=s.id AND u.next_fetch_at <= now()
                         AND u.status NOT IN ('gone','blocked','failed')) AS due
               FROM crawl.sources s WHERE s.enabled AND s.schedule IS NOT NULL
                 AND (s.mode <> 'manual' OR s.config->>'url' IS NOT NULL)""").fetchall()
    out = []
    for r in rows:
        if _is_cron(r["schedule"]):
            prev = croniter(r["schedule"], now).get_prev(datetime)
            if r["last_run"] is None or r["last_run"] < prev:
                out.append(r["id"])
        elif r["urls"] == 0 or r["due"] > 0:
            out.append(r["id"])
    return out


@app.task(name="ingest_source", queue="crawl", retry=2)
def ingest_source(source_id: str, trigger: str = "schedule") -> dict:
    from .ingest import ingest_entry
    with conn() as c:
        row = c.execute("SELECT config FROM crawl.sources WHERE id=%s", (source_id,)).fetchone()
    if not row:
        return {"skipped": f"unknown source {source_id}"}
    entry = row["config"]
    try:
        result = ingest_entry(entry, trigger=trigger, force=_is_cron(entry.get("schedule")))
    except Exception as e:
        notify.send("failure", f"{entry.get('title') or source_id}: ingest failed", f"{type(e).__name__}: {e}",
                    source_id)
        raise
    notify.after_ingest(entry, result)
    return {k: v for k, v in result.items() if v}


def enqueue(source_id: str, trigger: str = "schedule") -> bool:
    """Queue one ingest job per source (False if one is already waiting). Works inside and outside the worker."""
    def _defer():
        ingest_source.configure(lock=f"source:{source_id}", queueing_lock=f"source:{source_id}").defer(
            source_id=source_id, trigger=trigger)
    try:
        try:
            _defer()
        except procrastinate.exceptions.AppNotOpen:
            with app.open():
                _defer()
        return True
    except procrastinate.exceptions.AlreadyEnqueued:
        return False


@app.periodic(cron="*/10 * * * *", periodic_id="tick")
@app.task(name="tick", queue="schedule", queueing_lock="tick")
def tick(timestamp: int) -> dict:
    n = sync_manifest()
    queued = [s for s in due_sources() if enqueue(s)]
    if queued:
        log.info("tick: queued %s", ", ".join(queued))
    return {"sources": n, "queued": queued}


@app.periodic(cron="30 3 * * *", periodic_id="nightly-eval")
@app.task(name="nightly_eval", queue="schedule", queueing_lock="nightly-eval")
def nightly_eval(timestamp: int) -> dict:
    """Retrieval quality check; notice when recall@10 drops versus the previous run."""
    from . import evaluate
    r = evaluate.run("hybrid")
    prev = evaluate.previous("hybrid")
    if prev and r["recall@10"] is not None and prev["recall_10"] is not None and r["recall@10"] < prev["recall_10"] - 0.02:
        notify.send("eval", "Search quality dropped",
                    f"recall@10 {prev['recall_10']:.2f} → {r['recall@10']:.2f}; misses: "
                    + "; ".join(m["q"] for m in r["misses"][:10]))
    return {k: v for k, v in r.items() if k != "misses"}


def apply_schema() -> bool:
    """Create Procrastinate's tables once (called by `docai migrate`)."""
    with conn() as c:
        exists = c.execute("SELECT to_regclass('public.procrastinate_jobs') IS NOT NULL AS e").fetchone()["e"]
    if exists:
        return False
    with app.open():
        app.schema_manager.apply_schema()
    return True


def run(concurrency: int = 2) -> None:
    with app.open():
        app.run_worker(queues=["schedule", "crawl"], concurrency=concurrency)
