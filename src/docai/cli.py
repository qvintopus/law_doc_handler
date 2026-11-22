"""docai command line."""
import json
import logging
from pathlib import Path
from typing import Optional

import typer

from .config import settings

app = typer.Typer(no_args_is_help=True, help="AI-oriented legal document database")
crawl_app = typer.Typer(no_args_is_help=True, help="Crawl state and status")
app.add_typer(crawl_app, name="crawl")
tpl_app = typer.Typer(no_args_is_help=True, help="Document templates")
app.add_typer(tpl_app, name="templates")
keys_app = typer.Typer(no_args_is_help=True, help="Named API keys for outside integrations (DOCAI_API_KEY = admin)")
app.add_typer(keys_app, name="keys")


@keys_app.command("create")
def keys_create(name: str, scope: str = typer.Option("read", help="read | write | admin")):
    """Create a key (printed once)."""
    from .auth import create_key
    _print(create_key(name, scope))


@keys_app.command("list")
def keys_list():
    from .auth import list_keys
    _table(list_keys(), ["id", "name", "scope", "prefix", "last_used_at", "revoked_at"])


@keys_app.command("revoke")
def keys_revoke(name: str):
    from .auth import revoke_key
    _print(revoke_key(name=name))


@tpl_app.command("sync")
def templates_sync():
    """Load templates/<id>/ into the database (new version when changed)."""
    from .templates import sync
    _print(sync())


@tpl_app.command("list")
def templates_list():
    from .templates import list_templates
    _table(list_templates(), ["id", "version", "name", "language"])


@tpl_app.command("render")
def templates_render(template_id: str, values_file: Path, cite: list[int] = typer.Option(None, "--cite"),
                     no_pdf: bool = False):
    """Render a draft from a JSON file of values (cited clause ids via --cite)."""
    from .templates import render
    _print(render(template_id, json.loads(values_file.read_text()), cite or [], created_by="cli", pdf=not no_pdf))


def _setup_logging():
    logging.basicConfig(level=settings().log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _print(obj):
    typer.echo(json.dumps(obj, default=str, ensure_ascii=False, indent=2))


def _table(rows: list[dict], cols: list[str]):
    if not rows:
        typer.echo("(none)")
        return
    widths = {c: max(len(c), *(len(str(r.get(c, "") if r.get(c) is not None else "")) for r in rows)) for c in cols}
    widths = {c: min(w, 60) for c, w in widths.items()}
    typer.echo("  ".join(c.ljust(widths[c]) for c in cols))
    for r in rows:
        typer.echo("  ".join(str(r.get(c) if r.get(c) is not None else "")[:60].ljust(widths[c]) for c in cols))


@app.callback()
def main():
    _setup_logging()


@app.command()
def migrate():
    """Apply database migrations."""
    from .db import migrate as m
    from .worker import apply_schema
    applied = m()
    typer.echo(f"applied: {', '.join(applied) if applied else 'nothing (up to date)'}")
    if apply_schema():
        typer.echo("job queue schema created")


@app.command()
def ingest(manifest: Path = typer.Argument(None, help="sources.yaml (default: DOCAI_MANIFEST)"),
           only: list[str] = typer.Option(None, "--only", help="source id(s) to run"),
           force: bool = typer.Option(False, help="fetch even if not due (still uses 304 / hash checks)"),
           reparse: bool = typer.Option(False, help="re-parse stored snapshots even if unchanged"),
           no_embed: bool = typer.Option(False, help="skip embedding (run `docai embed` later)"),
           rebuild: bool = typer.Option(False, help="re-parse stored snapshots in place after a parser change "
                                                     "(no new version, no change record)")):
    """Fetch, parse and store the sources in the manifest. Unchanged sources are skipped."""
    from .ingest import ingest_entry, load_manifest
    entries = [e for e in load_manifest(manifest) if e.get("enabled", True) and (not only or e["id"] in only)]
    if only and len(entries) != len(only):
        raise typer.BadParameter(f"unknown or disabled ids in --only: {set(only) - {e['id'] for e in entries}}")
    for e in entries:
        r = ingest_entry(e, force=force, reparse=reparse, do_embed=not no_embed, rebuild=rebuild)
        _print(r)


@app.command()
def upload(source_id: str, file: Path, language: Optional[str] = typer.Option(None, "--lang"),
           url: Optional[str] = typer.Option(None, help="original URL the file was saved from (for citations)"),
           no_embed: bool = False):
    """Ingest a saved page or file for a manual or web source, e.g. a marketplace's terms saved as HTML/PDF."""
    from .ingest import load_manifest, takes_uploads, upload as up
    entry = next((e for e in load_manifest() if e["id"] == source_id), None)
    if entry is None:
        raise typer.BadParameter(f"unknown source id {source_id} (add it to sources.yaml first)")
    if not takes_uploads(entry):
        raise typer.BadParameter(f"{source_id} is a law fetched from its official site; uploads are for manual "
                                 "and webdoc sources")
    _print(up(entry, file, language, url, do_embed=not no_embed))


@app.command()
def embed(centroid: bool = typer.Option(False, "--centroid", help="only recompute the mean vectors (search.CENTER)")):
    """Embed all current clauses that have no vector yet."""
    if centroid:
        from .embed import refresh_centroids
        _print(refresh_centroids())
        return
    from .ingest import embed_pending
    _print(embed_pending())


@app.command()
def equivalents(source: Optional[str] = typer.Option(None, "--source", help="national source id, e.g. lv-pyrotechnics"),
                check: bool = typer.Option(False, "--check", help="only list the stored pairs")):
    """Link national-law clauses to the EU provisions they transpose (also done after embedding)."""
    from . import equivalents as eq
    if not check:
        _print(eq.build())
    for r in eq.check(source):
        typer.echo(f"{r['national']:<22} {r['national_path']:<18} ≙ {r['eu']} {r['eu_path']:<14} {r['sim']}")


@app.command()
def search(query: str, source: list[str] = typer.Option(None, "--source"),
           within: Optional[str] = typer.Option(None, help="SOURCE:PATH, e.g. eu-ai-act:'Chapter III'"),
           exclude_source: list[str] = typer.Option(None, "--exclude-source"),
           language: list[str] = typer.Option(None, "--lang"),
           mode: str = "hybrid", limit: int = 5, as_of: Optional[str] = None):
    """Search clauses from the terminal."""
    from .search import Scope, Within
    from .tools import search as s
    w = []
    if within:
        src, _, path = within.partition(":")
        w = [Within(source_id=src or None, path=path or None)]
    scope = Scope(source_ids=source or [], within=w, exclude_source_ids=exclude_source or [],
                  language=language or [], as_of=as_of)
    r = s(query, scope, mode=mode, limit=limit, client="cli")
    for n in r["notes"]:
        typer.secho(n, fg="yellow")
    for i, x in enumerate(r["results"], 1):
        typer.secho(f"{i}. {x['citation']}  [{x['language']}]  score={x['score']}", bold=True)
        if x["context"]:
            typer.echo(f"   {x['context']}")
        typer.echo("   " + x["text"][:300].replace("\n", " ") + "\n")
    typer.echo(f"{r['count']} results in {r['ms']} ms")


@crawl_app.command("status")
def crawl_status():
    """Per source: last run, URLs, due, problems, unreviewed changes."""
    from .crawl.state import status_by_source
    _table(status_by_source(), ["source", "site", "schedule", "last_run", "last_run_status", "urls", "due",
                                "problems", "new_changes", "next_fetch"])


@crawl_app.command("failed")
def crawl_failed(source: Optional[str] = None):
    """URLs that failed, are blocked or gone."""
    from .crawl.state import problem_urls
    _table(problem_urls(source), ["id", "source_id", "status", "http_status", "fail_count", "last_error", "url"])


@crawl_app.command("due")
def crawl_due(source: Optional[str] = None):
    """URLs due for fetching."""
    from .crawl.state import due_urls
    _table(due_urls(source), ["id", "source_id", "status", "next_fetch_at", "interval_seconds", "url"])


@crawl_app.command("runs")
def crawl_runs(source: Optional[str] = None, limit: int = 10):
    """Recent runs with their stats."""
    from .crawl.state import runs
    rows = runs(source, limit)
    for r in rows:
        st = r["stats"] or {}
        r["summary"] = " ".join(f"{k}={v}" for k, v in st.items() if v and k != "errors")
    _table(rows, ["id", "source_id", "trigger", "status", "started_at", "summary"])


@app.command()
def changes(review: bool = typer.Option(True, help="only unreviewed"), source: Optional[str] = None):
    """Detected changes between document versions."""
    from .tools import list_changes
    _table(list_changes("new" if review else None, source),
           ["id", "source_id", "language", "detected_at", "review_status", "added", "changed", "removed"])


@app.command("check-listing")
def check_listing(title: str, description: str = "", marketplace: Optional[str] = None):
    """Check a part listing against banned/restricted rules and related clauses."""
    from .listing import check
    r = check(title, description, marketplace)
    typer.secho(f"verdict: {r['verdict']}", bold=True, fg="red" if r["verdict"] == "ban" else None)
    for x in r["rules"]:
        typer.echo(f"  rule {x['rule']} ({x['verdict']}): matched {', '.join(x['matched_terms'])}")
        for b in x["legal_basis"]:
            typer.echo(f"    basis: {b['citation']}")
    typer.echo("  related clauses:")
    for c in r["related_clauses"]:
        typer.echo(f"    {c['citation']}")


@app.command("eval")
def eval_cmd(mode: list[str] = typer.Option(["keyword", "semantic", "hybrid"], "--mode"),
             show_misses: bool = typer.Option(True),
             url: Optional[str] = typer.Option(None, "--url", help="Evaluate a running server instead of the local DB"),
             api_key: Optional[str] = typer.Option(None, "--api-key", envvar="DOCAI_API_KEY"),
             strictness: float = typer.Option(0.0, "--strictness", min=0, max=1),
             sets: list[str] = typer.Option(None, "--set", help="sweep tuning knobs: center=0,0.2,0.4  rare_df=0,25 "
                                                                 "full_match=0,0.9 keyword_weight=0.1 (every combination is run)"),
             only: list[str] = typer.Option(None, "--only", help="class=definition | lang=lv | source=eu-gdpr"),
             breakdown: bool = typer.Option(True, help="per class / language tables (and per source with --by-source)"),
             by_source: bool = typer.Option(False, "--by-source"),
             fail_below: list[str] = typer.Option(None, "--fail-below", help="gate: recall@10=0.8 mrr=0.6 … (exit 1)"),
             max_drop: Optional[float] = typer.Option(None, "--max-drop", help="gate: max fall vs the previous saved run"),
             as_json: bool = typer.Option(False, "--json")):
    """Golden-set retrieval quality (recall@1/@5/@10, MRR, nDCG@10, latency, negatives) per search mode."""
    import itertools
    import json as _json
    from .evaluate import METRICS, gate, previous, run
    knobs = {}
    for x in sets or []:
        k, _, v = x.partition("=")
        if k not in ("center", "rare_df", "keyword_weight", "full_match") or not v:
            raise typer.BadParameter(f"--set {x}: use center=…, rare_df=…, full_match=… or keyword_weight=…")
        knobs[k] = [int(y) if k == "rare_df" else float(y) for y in v.split(",")]
    flt = dict(x.partition("=")[::2] for x in only or [])
    floors = {}
    for x in fail_below or []:
        k, _, v = x.partition("=")
        if k not in METRICS or not v:
            raise typer.BadParameter(f"--fail-below {x}: metric one of {', '.join(METRICS)}")
        floors[k] = float(v)
    combos = [dict(zip(knobs, vals)) for vals in itertools.product(*knobs.values())] or [{}]
    fails, outs = [], []
    for m in mode:
        for tune in combos:
            r = run(m, url=url, api_key=api_key, strictness=strictness, tune=tune, only=flt)
            outs.append(r)
            if as_json:
                continue
            label = " ".join(f"{k}={v}" for k, v in tune.items())
            typer.secho(f"{m:9s} {label} questions={r['questions']} " + " ".join(f"{k}={r.get(k)}" for k in METRICS)
                        + f" p50={r['p50_ms']}ms p95={r['p95_ms']}ms" + (f" run=#{r['run_id']}" if r.get("run_id") else ""),
                        bold=True)
            ng = r["negatives"]
            if ng["questions"]:
                sug = ng["suggested"]
                typer.echo(f"   negatives: {ng['flagged']}/{ng['questions']} flagged weak at {ng['threshold']}; "
                           f"answerable flagged {ng['answerable_flagged']}"
                           + (f"; best cut {sug['threshold']} (kept {sug['answerable_kept']}, "
                              f"flagged {sug['negatives_flagged']})" if sug else ""))
            if breakdown and not tune:
                for f in ("class", "lang") + (("source",) if by_source else ()):
                    for key, s in r["by"][f].items():
                        typer.echo(f"   {f}={key:28s} n={s['questions']:<3} r@5={s['recall@5']:<5} "
                                   f"r@10={s['recall@10']:<5} mrr={s['mrr']:<5} ndcg={s['ndcg@10']}")
            if show_misses:
                for x in r["misses"]:
                    typer.echo(f"   miss: {x['q']}  expected {x['expect']}  got {x['top'][:3]}")
            if floors or max_drop is not None:
                prev = previous(m, before=r.get("run_id")) if r.get("run_id") else None
                fails += [f"{m}: {f}" for f in gate(r, floors, max_drop, prev)]
    if as_json:
        typer.echo(_json.dumps([{k: v for k, v in o.items() if k != "rows"} for o in outs], default=str, indent=1))
    for f in fails:
        typer.secho(f"FAIL {f}", fg="red", err=True)
    if fails:
        raise typer.Exit(1)


@app.command()
def worker(concurrency: int = 2):
    """Run the scheduler + job worker (checks for due sources every 10 minutes)."""
    from .worker import run
    run(concurrency)


@app.command()
def schedule(run_now: bool = typer.Option(False, "--run", help="queue every due source now")):
    """Show which sources are due (and optionally queue them for the worker)."""
    from .worker import due_sources, enqueue, sync_manifest
    sync_manifest()
    due = due_sources()
    typer.echo(f"due: {', '.join(due) if due else '(none)'}")
    if run_now:
        for s in due:
            typer.echo(f"  {s}: {'queued' if enqueue(s, 'manual') else 'already queued'}")


@app.command()
def notices(limit: int = 20):
    """Recent change/failure notices."""
    from .db import conn
    with conn() as c:
        rows = c.execute("SELECT id, at, kind, source_id, subject, channels, errors FROM ops.notifications "
                         "ORDER BY at DESC LIMIT %s", (limit,)).fetchall()
    _table(rows, ["id", "at", "kind", "source_id", "subject", "channels", "errors"])


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000):
    """Run the REST API."""
    import uvicorn
    uvicorn.run("docai.api:app", host=host, port=port, proxy_headers=True,
                forwarded_allow_ips=settings().forwarded_allow_ips)


@app.command()
def mcp(host: str = "127.0.0.1", port: int = 8001, transport: str = typer.Option("streamable-http", help="or stdio")):
    """Run the MCP server for Claude Code."""
    from .mcp_server import run
    run(host, port, transport)


if __name__ == "__main__":
    app()
