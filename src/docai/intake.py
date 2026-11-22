"""Guided manual intake: sources that cannot be fetched automatically wait as tasks until an admin supplies files.

Flow: sync() opens a task for each blocked / manual source → guide() says where to download → add_file() per dropped
file (reference URL prefilled from earlier sessions) → complete() ingests every accepted file as an upload.
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import files
from .crawl import discover, state
from .crawl.urls import normalize
from .db import conn
from .ingest import CONTENT_TYPES, entry_for_url, hand_only, load_manifest, takes_uploads, upload_bytes

log = logging.getLogger(__name__)
MAX_FILE = 25 * 1024 * 1024
OPEN = ("pending", "in_progress")

DEFAULT_STEPS = [
    "Open the page in your own browser (sign in or pass the bot check if asked).",
    "Save the page: Ctrl+S → 'Webpage, HTML only', or Print → 'Save as PDF'. Download any linked PDF/annex too.",
    "Drop the saved file(s) below, then confirm the online address each one came from.",
]


def is_mhtml(data: bytes) -> bool:
    """MHTML by content: browsers' 'Save as' sometimes names the archive .html."""
    head = data[:4096].lower()
    return b"mime-version:" in head and b"multipart/related" in head and not head.lstrip().startswith(b"<")


def from_mhtml(data: bytes) -> tuple[bytes, str | None]:
    """A single-file web page archive (.mhtml/.mht, Chrome 'Save as MHTML') → (its main HTML as UTF-8, the address it
    was saved from). Styles, scripts and images in the archive are dropped: only the page text matters."""
    import email
    import email.policy
    import re
    msg = email.message_from_bytes(data, policy=email.policy.default)
    loc = (msg.get("Snapshot-Content-Location") or "").strip() or None
    parts = [p for p in msg.walk() if p.get_content_type() == "text/html"]
    if not parts:
        raise ValueError("no HTML page found inside this MHTML file")
    main = next((p for p in parts if loc and (p.get("Content-Location") or "").strip() == loc), parts[0])
    loc = loc or (main.get("Content-Location") or "").strip() or None
    raw = main.get_payload(decode=True) or b""
    declared = main.get_content_charset() or (re.search(rb"(?i)charset=[\"']?([\w-]+)", raw[:4096]) or [None, b""])[1]
    try:
        html = raw.decode(declared.decode() if isinstance(declared, bytes) else declared or "utf-8")
    except (LookupError, UnicodeDecodeError):
        html = raw.decode("utf-8", "replace")
    html = re.sub(r"(?is)<meta[^>]+charset[^>]*>", "", html)       # the text is UTF-8 now whatever it declared
    html = re.sub(r"(?i)<head([^>]*)>", r'<head\1><meta charset="utf-8">', html, count=1) \
        if re.search(r"(?i)<head", html) else '<meta charset="utf-8">' + html
    return html.encode("utf-8"), loc


def _entries() -> dict[str, dict]:
    return {e["id"]: e for e in load_manifest()}


CHALLENGE_RE = re.compile(r"(?i)challenge|captcha|anti-bot|waf")
BLOCKED_REASONS = ("blocked", "challenge", "script_shell")
STALE_DAYS = 90               # a manual source gets a 'stale' task when its newest copy is older (sources.yaml manual.refresh_days)


def block_reason(err: str | None) -> str:
    """Why a URL ended 'blocked', from the fetcher's error text."""
    if err and err.startswith("script shell"):
        return "script_shell"
    if err and CHALLENGE_RE.search(err):
        return "challenge"
    return "blocked"


def sync() -> int:
    """Open a task for each source that needs hands: manual sources with no document, and sources whose URLs are
    blocked by a bot challenge. Idempotent. Returns tasks opened."""
    entries = _entries()
    opened = 0
    with conn() as c:
        blocked = {r["source_id"]: r["last_error"] for r in c.execute(
            "SELECT DISTINCT ON (source_id) source_id, last_error FROM crawl.urls WHERE status='blocked' "
            "ORDER BY source_id, last_fetched_at DESC NULLS LAST").fetchall()}
        have_doc = {r["source_id"] for r in c.execute("SELECT DISTINCT source_id FROM source.documents").fetchall()}
        known = {r["id"] for r in c.execute("SELECT id FROM crawl.sources").fetchall()}
        want: dict[str, tuple[str, str | None]] = {}
        newest = {r["source_id"]: r["newest"] for r in c.execute(
            "SELECT source_id, max(observed_from) AS newest FROM source.documents GROUP BY source_id").fetchall()}
        for sid, err in blocked.items():
            want[sid] = (block_reason(err), err)
        now = datetime.now(timezone.utc)
        for sid, e in entries.items():
            if not hand_only(e) or not e.get("enabled", True):
                continue
            days = (e.get("manual") or {}).get("refresh_days", STALE_DAYS)
            if sid not in have_doc:
                want.setdefault(sid, ("manual_source", "manual source: no file supplied yet"))
            elif days and newest.get(sid) and now - newest[sid] > timedelta(days=days):
                want.setdefault(sid, ("stale", f"newest copy from {newest[sid]:%Y-%m-%d}, refresh due after {days} days"))
        for sid, (reason, detail) in want.items():
            if sid not in entries:
                continue
            if sid not in known:                  # a page linked from an uploaded file: register its source
                state.upsert_source(entries[sid])
            if c.execute("""INSERT INTO crawl.intake_tasks (source_id, reason, detail) VALUES (%s,%s,%s)
                            ON CONFLICT (source_id) WHERE status IN ('pending','in_progress') DO NOTHING
                            RETURNING id""", (sid, reason, detail)).fetchone():
                opened += 1
        # sources fetched automatically now (have a url) do not wait for files; a blocked fetch reopens a task
        auto = [sid for sid, e in entries.items() if not hand_only(e)]
        c.execute("""UPDATE crawl.intake_tasks SET status='dismissed', updated_at=now()
                     WHERE status='pending' AND reason IN ('manual_source','stale') AND source_id = ANY(%s)""", (auto,))
        # sources no longer in the manifest (e.g. a linked page outside the discover scope) need no files
        c.execute("""UPDATE crawl.intake_tasks SET status='dismissed', updated_at=now()
                     WHERE status='pending' AND NOT (source_id = ANY(%s))""", (list(entries),))
        # a blocked source that was since fetched/uploaded no longer needs its task
        c.execute("""UPDATE crawl.intake_tasks t SET status='done', updated_at=now()
                     WHERE status='pending' AND reason = ANY(%s) AND NOT EXISTS (
                       SELECT 1 FROM crawl.urls u WHERE u.source_id=t.source_id AND u.status='blocked')""",
                  (list(BLOCKED_REASONS),))
        # a refresh task is done once a copy newer than the task exists
        c.execute("""UPDATE crawl.intake_tasks t SET status='done', updated_at=now()
                     WHERE status='pending' AND reason='stale' AND EXISTS (
                       SELECT 1 FROM source.documents d WHERE d.source_id=t.source_id AND d.observed_from > t.created_at)""")
    return opened


def guide(entry: dict, reason: str) -> dict:
    """Where to go and what to download. sources.yaml `manual: {open_url, steps, download_hint}` overrides."""
    m = entry.get("manual") or {}
    steps = m.get("steps") or list(DEFAULT_STEPS)
    if m.get("download_hint"):
        steps = steps[:1] + [m["download_hint"]] + steps[1:]
    return {"open_url": m.get("open_url") or entry.get("url"), "steps": steps,
            "why": {"blocked": "The site blocks automated access (bot check), so docai cannot fetch it.",
                    "manual_source": "This source is supplied by hand; no file has been loaded yet.",
                    "challenge": "The site shows a bot challenge (CAPTCHA / verification), so docai cannot fetch it.",
                    "script_shell": "The page is drawn by JavaScript and the headless browser could not read it.",
                    "stale": "A newer copy is due: the last file is older than the refresh period."}.get(reason, "")}


def _task_row(c, task_id: int) -> dict:
    t = c.execute("SELECT * FROM crawl.intake_tasks WHERE id=%s", (task_id,)).fetchone()
    if not t:
        raise LookupError(f"no intake task {task_id}")
    return t


def _view(t: dict, entries: dict, files_rows: list[dict] | None = None) -> dict:
    e = entries.get(t["source_id"], {"id": t["source_id"]})
    out = {"id": t["id"], "source_id": t["source_id"], "title": e.get("title"), "status": t["status"],
           "reason": t["reason"], "detail": t["detail"], "updated_at": t["updated_at"],
           "guide": guide(e, t["reason"])}
    if files_rows is not None:
        out["files"] = files_rows
    return out


def list_tasks(status: str = "open") -> list[dict]:
    sync()
    entries = _entries()
    with conn() as c:
        q = "SELECT * FROM crawl.intake_tasks " + ("WHERE status IN ('pending','in_progress') " if status == "open"
                                                   else "WHERE status=%s " if status != "all" else "")
        rows = c.execute(q + ("ORDER BY updated_at DESC" if status == "done" else "ORDER BY created_at"), (status,) if status not in ("open", "all") else ()).fetchall()
        names: dict[int, list[dict]] = {}
        for r in c.execute("SELECT task_id, filename, reference_url FROM crawl.intake_files ORDER BY id").fetchall():
            names.setdefault(r["task_id"], []).append({"filename": r["filename"], "reference_url": r["reference_url"]})
    return [{**_view(t, entries), "files": len(names.get(t["id"], [])), "file_list": names.get(t["id"], [])}
            for t in rows]


def get_task(task_id: int) -> dict:
    with conn() as c:
        t = _task_row(c, task_id)
        rows = c.execute("SELECT * FROM crawl.intake_files WHERE task_id=%s ORDER BY id", (task_id,)).fetchall()
    return _view(t, _entries(), rows)


def _prefill(c, source_id: str, filename: str, entry: dict) -> tuple[str | None, str | None]:
    """Reference URL from earlier sessions: the same file name first, else the latest accepted URL of this source."""
    r = c.execute("""SELECT f.reference_url FROM crawl.intake_files f JOIN crawl.intake_tasks t ON t.id=f.task_id
                     WHERE t.source_id=%s AND f.accepted AND f.reference_url IS NOT NULL
                     ORDER BY (f.filename=%s) DESC, f.id DESC LIMIT 1""", (source_id, filename)).fetchone()
    if r:
        return r["reference_url"], "previous"
    if entry.get("url"):
        return entry["url"], "source"
    return None, None


def add_file(task_id: int, filename: str, data: bytes, reference_url: str | None = None,
             replace: bool = False) -> dict:
    """A file already in this task (same content or same name) is not added twice: without `replace` the result
    is {"duplicate": <existing file>} so the caller can ask; with it the existing entry takes the new content and
    is marked for (re)processing."""
    filename = Path(filename).name or "file"
    if not data:
        raise ValueError("empty file")
    if len(data) > MAX_FILE:
        raise ValueError(f"{filename} is too large ({len(data)} bytes, max {MAX_FILE})")
    saved_from = None
    if Path(filename).suffix.lower() in (".mhtml", ".mht") or is_mhtml(data):
        data, saved_from = from_mhtml(data)
        filename = Path(filename).stem + ".html"
        reference_url = reference_url or saved_from
    ct = CONTENT_TYPES.get(Path(filename).suffix.lower())
    if ct is None:
        raise ValueError(f"{filename}: unsupported type (use .mhtml, .html, .pdf, .txt, .md or .xml)")
    ref, _ = files.put(data, ct)
    with conn() as c:
        t = _task_row(c, task_id)
        if t["status"] not in OPEN:
            raise ValueError("task is closed")
        dup = c.execute("SELECT * FROM crawl.intake_files WHERE task_id=%s AND (file_ref=%s OR filename=%s) "
                        "ORDER BY (file_ref=%s) DESC, id DESC LIMIT 1", (task_id, ref, filename, ref)).fetchone()
        if dup and not replace:
            return {"duplicate": dup, "same_content": dup["file_ref"] == ref}
        if dup:
            return c.execute("""UPDATE crawl.intake_files SET file_ref=%s, content_type=%s, bytes=%s, filename=%s,
                                  reference_url=coalesce(%s, reference_url), accepted=false, dirty=true,
                                  reprocess=(file_ref=%s) WHERE id=%s RETURNING *""",
                             (ref, ct, len(data), filename, reference_url, ref, dup["id"])).fetchone()
        entry = _entries().get(t["source_id"], {})
        url, origin = ((reference_url, "file" if reference_url == saved_from else "typed") if reference_url
                       else _prefill(c, t["source_id"], filename, entry))
        c.execute("UPDATE crawl.intake_tasks SET status='in_progress', updated_at=now() WHERE id=%s", (task_id,))
        return c.execute("""INSERT INTO crawl.intake_files (task_id, filename, file_ref, content_type, bytes,
                              reference_url, url_origin) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                         (task_id, filename, ref, ct, len(data), url, origin)).fetchone()


def set_file(file_id: int, reference_url: str | None = None, accepted: bool | None = None) -> dict:
    with conn() as c:
        f = c.execute("SELECT * FROM crawl.intake_files WHERE id=%s", (file_id,)).fetchone()
        if not f:
            raise LookupError(f"no intake file {file_id}")
        url, origin = f["reference_url"], f["url_origin"]
        if reference_url is not None:
            reference_url = reference_url.strip() or None
            if reference_url and not reference_url.lower().startswith(("http://", "https://")):
                raise ValueError("reference URL must start with http:// or https://")
            if reference_url != url:
                url, origin = reference_url, "typed" if reference_url else None
        acc = f["accepted"] if accepted is None else accepted
        if acc and not url:
            raise ValueError("a reference URL is needed before accepting this file")
        changed = url != f["reference_url"] or (acc and not f["accepted"])      # edited or (re)approved → process again
        return c.execute("UPDATE crawl.intake_files SET reference_url=%s, url_origin=%s, accepted=%s, "
                         "dirty = dirty OR %s WHERE id=%s RETURNING *", (url, origin, acc, changed, file_id)).fetchone()


def remove_file(file_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM crawl.intake_files WHERE id=%s AND (result IS NULL OR NOT (result->>'ok')::boolean)", (file_id,))


def accept_prefilled(task_id: int) -> int:
    """One click: accept every file whose reference URL came from earlier sessions or the source."""
    with conn() as c:
        return c.execute("""UPDATE crawl.intake_files SET accepted=true WHERE task_id=%s AND NOT accepted
                            AND reference_url IS NOT NULL AND url_origin IN ('previous','source','file')""",
                         (task_id,)).rowcount


def complete(task_id: int, do_embed: bool = True, reprocess: bool = False) -> dict:
    """Ingest every accepted file that is new/edited/failed as an upload (reference URL = citation URL).
    reprocess=True also re-parses accepted files that did not change. Same content → "nothing new"."""
    from psycopg.types.json import Jsonb
    entries = _entries()
    with conn() as c:
        t = _task_row(c, task_id)
        rows = c.execute("SELECT * FROM crawl.intake_files WHERE task_id=%s ORDER BY id", (task_id,)).fetchall()
    if not rows:
        raise ValueError("no files dropped yet")
    waiting = [f for f in rows if not f["accepted"] and (f["dirty"] or not (f["result"] or {}).get("ok"))]
    if waiting:
        raise ValueError("every file needs a reference URL, accepted, before saving")
    todo = [f for f in rows if f["accepted"] and (reprocess or f["reprocess"] or f["dirty"]
                                                 or not (f["result"] or {}).get("ok"))]
    base = entries.get(t["source_id"])
    if base is None:
        raise LookupError(f"source {t['source_id']} is not in sources.yaml")
    results, failed = [], 0
    for f in todo:
        try:
            entry = _entry_for_file(base, f["reference_url"], entries)
            data = files.get(f["file_ref"])
            redo = reprocess or f["reprocess"]
            r = upload_bytes(entry, data, f["filename"], None, f["reference_url"], do_embed, reprocess=redo)
            outcome = ("new version saved" if r.get("versions") else "reprocessed in place" if r.get("rebuilt") or redo
                       else "identical to the stored version: nothing new" if r.get("unchanged")
                       else "saved")
            res = {"ok": True, "outcome": outcome, **r}
            if f["content_type"] == "text/html":
                res["links_found"] = follow_links(entry, data, f["reference_url"], entries)
        except Exception as e:
            log.exception("intake file %s failed", f["id"])
            res, failed = {"ok": False, "error": f"{type(e).__name__}: {e}"}, failed + 1
        results.append({"file": f["filename"], **res})
        with conn() as c:
            c.execute("UPDATE crawl.intake_files SET result=%s, dirty=%s, reprocess=false WHERE id=%s",
                      (Jsonb(json.loads(json.dumps(res, default=str))), not res["ok"], f["id"]))
    status = "in_progress" if failed else "done"
    with conn() as c:
        c.execute("UPDATE crawl.intake_tasks SET status=%s, updated_at=now() WHERE id=%s", (status, task_id))
    return {"task": task_id, "status": status, "failed": failed, "results": results,
            "message": None if results else "nothing to save: no file was added or changed"}


def reopen_file(file_id: int) -> dict:
    """Edit something already saved: the file goes back to 'not accepted' (change its URL, accept again) and its
    task reopens. Its saved state stays visible; saving again re-ingests it."""
    with conn() as c:
        f = c.execute("SELECT * FROM crawl.intake_files WHERE id=%s", (file_id,)).fetchone()
        if not f:
            raise LookupError(f"no intake file {file_id}")
        reopen(f["task_id"], c)
        return c.execute("UPDATE crawl.intake_files SET accepted=false WHERE id=%s RETURNING *", (file_id,)).fetchone()


def reopen(task_id: int, c=None) -> dict:
    def run(c):
        t = _task_row(c, task_id)
        if t["status"] in OPEN:
            return t
        if c.execute("SELECT 1 FROM crawl.intake_tasks WHERE source_id=%s AND status IN ('pending','in_progress')",
                     (t["source_id"],)).fetchone():
            raise ValueError("another open task exists for this source: finish that one first")
        return c.execute("UPDATE crawl.intake_tasks SET status='in_progress', updated_at=now() WHERE id=%s "
                         "RETURNING *", (task_id,)).fetchone()
    if c is not None:
        return run(c)
    with conn() as c2:
        return run(c2)


def _root(entry: dict, entries: dict) -> dict:
    return entries.get(entry.get("parent"), entry)


def _entry_for_file(base: dict, url: str, entries: dict) -> dict:
    """The source one file belongs to: this task's source when the address matches it (or nothing else does and
    it is the only file), a known source with that address, else a new page linked under the task's source."""
    n = normalize(url)
    if base.get("url") and normalize(base["url"]) == n:
        return base
    for e in entries.values():
        if e.get("url") and normalize(e["url"]) == n and takes_uploads(e):
            return e
    root = _root(base, entries)
    if root.get("mode") == "crawl" and discover.covers(root, url):
        return discover.add_child(root, url)
    if base.get("mode") == "manual" and base.get("url"):          # another page of the same source (fetched from now on)
        return discover.add_child(root, url)
    return base


def follow_links(entry: dict, data: bytes, url: str, entries: dict) -> int:
    """Legal-looking links in an uploaded page that are not documents/sources yet become linked sources, which
    are fetched automatically (a task opens only if that fetch is blocked)."""
    root = _root(entry, entries)
    if root.get("mode") not in ("crawl", "manual"):
        return 0
    known = {normalize(e["url"]) for e in entries.values() if e.get("url")}
    with conn() as c:
        known |= {r["url"] for r in c.execute("SELECT url FROM crawl.discovered WHERE parent_id=%s", (root["id"],))}
        known |= {r["url"] for r in c.execute("SELECT url FROM crawl.urls WHERE source_id=%s", (root["id"],))}
    cfg_entry = {**root, "discover": {"hosts": [], **(root.get("discover") or {})}}
    max_pages, _ = discover.limits(root)
    new = [(u, t) for u, t in discover.legal_links(data, url, cfg_entry) if u not in known and u != normalize(url)]
    new = new[:max_pages]
    if new:
        discover.record(root, new, complete=False)
    return len(new)


def dismiss(task_id: int) -> str:
    """Drop an open task that was never used. A task that already saved something is history: this just closes
    it again (back to done) and never hides it."""
    with conn() as c:
        saved = c.execute("SELECT 1 FROM crawl.intake_files WHERE task_id=%s AND result->>'ok'='true' LIMIT 1",
                          (task_id,)).fetchone()
        status = "done" if saved else "dismissed"
        c.execute("UPDATE crawl.intake_tasks SET status=%s, updated_at=now() WHERE id=%s AND status IN "
                  "('pending','in_progress')", (status, task_id))
    return status
