# docai — AI-oriented legal document database

Laws, regulations and marketplace terms, fetched from their official sites (or uploaded when a site blocks
automated access), split into clauses (articles, paragraphs, points), mapped to the printed PDF pages, embedded
for meaning-based search, versioned over time, and served to AI clients through MCP and REST with one scope filter
(include / within / exclude / as of). Drafting from DOCX templates, with every cited clause tracked.
Design: the shared "Design v2" doc.

## Quick start (local Docker)

```bash
cp .env.example .env
docker compose up -d postgres embeddings gotenberg   # first start downloads bge-m3 (~2.3 GB)
docker compose run --rm docai docai migrate
docker compose run --rm docai docai ingest              # every enabled source in sources.yaml
docker compose run --rm docai docai templates sync
docker compose up -d docai mcp worker                   # REST :8000, MCP :8001, scheduler
```

Claude Code picks up `.mcp.json` in this folder (MCP at `http://localhost:8000/mcp`; with `DOCAI_API_KEY` set, export a key as `DOCAI_MCP_KEY` — `docai keys create claude-code --scope write` — or add the server with `claude mcp add --scope local … --header "Authorization: Bearer <key>"`). MCP is also served by the web
app at `http://localhost:8000/mcp`, so from another machine one tunnel is enough:
`cloudflared tunnel --url http://localhost:8000`, then
`claude mcp add --transport http docai-remote https://<tunnel-host>/mcp --header "X-API-Key: <key>"`.
The web UI is at `http://localhost:8000/`: search, documents, crawl, intake, changes, drafting, listing check,
plus admin tabs: alerts (impact notes), watch-lists, links (edge review queue, clause versions, tags),
tags vocabulary, collections + summaries, eval history, system (corpus, worker jobs, API keys).
Set `DOCAI_API_KEY` in `.env` to require a key on REST and MCP (`Authorization: Bearer …`); see docs/DEPLOY.md.
Without Docker for the app: `uv sync`, then the same commands as `uv run docai …` (Postgres on :5433,
embeddings on :8080, Gotenberg on :3001, set `DOCAI_GOTENBERG_URL=http://localhost:3001`).

The embedding service runs on CPU (~1.3 clauses/s on 8 cores; ~5 GB RAM). Use `--no-embed` and `docai embed`
later for big batches. With an NVIDIA GPU: set `TEI_IMAGE_TAG` in `.env` for the card and start with
`docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d` (roughly 20–50× faster).

## Day-to-day (after setup)

Code is baked into the image: rebuild after any pull/edit.

```bash
d="docker compose run --rm docai docai"
docker compose up -d                                   # start everything (worker crawls on schedule)
curl -s localhost:8000/health                          # 200 = REST + MCP up; UI at http://localhost:8000/
git pull && docker compose build && docker compose up -d && $d migrate   # update code + schema
$d ingest --only eu-dsa                                # refresh one source now (--force ignores schedule)
$d ingest --rebuild --only eu-ucpd                     # re-parse stored snapshots after a parser fix
$d crawl status                                        # per-source health; `crawl failed` for blocked URLs
$d changes                                             # changes awaiting review
$d upload allegro-zalacznik-1 page.mhtml --lang pl     # site blocks bots → load a saved page
$d search "right of withdrawal" --source eu-crd
$d eval --fail-below recall@10=0.9                     # search quality gate
docker compose logs -f worker                          # scheduler / job output
```

Tests: `DOCAI_DATABASE_URL=postgresql://docai:docai@localhost:5433/docai uv run pytest -q` (DB tests skip without it).
Claude Code: `/mcp` should list `docai` as connected; if auth fails, check `DOCAI_MCP_KEY` matches a key from
`$d keys create …`. Sites with anti-bot protection (Allegro / DataDome) report `blocked`: use the UI's
"Send to docai" button or `upload`.

## Commands

| Command | What it does |
|---|---|
| `docai ingest [--only ID] [--force] [--reparse] [--rebuild] [--no-embed]` | Fetch → parse → new version only if the text changed → embed. `--rebuild` re-parses in place after a parser change |
| `docai upload ID FILE [--lang pl] [--url ORIGINAL]` | Ingest a saved page/PDF for a manual or web (`webdoc`) source |
| `docai embed [--centroid]` | Embed clauses without vectors (`--centroid`: only recompute the mean vectors used by search) |
| `docai search "…" [--source ID] [--within ID:PATH] [--lang lv] [--as-of DATE]` | Search from the terminal |
| `docai crawl status` / `failed` / `due` / `runs` | Crawl state per source and URL |
| `docai changes` | Detected changes between versions, awaiting review |
| `docai schedule [--run]` | Which sources are due (and queue them) |
| `docai worker` | Scheduler + jobs (tick every 10 min, nightly eval 03:30) |
| `docai notices` | Change / failure notices sent (webhook / e-mail, see `.env.example`) |
| `docai templates sync` / `list` / `render ID values.json [--cite ID]` | Templates and drafts |
| `docai eval [--mode hybrid] [--url URL] [--set center=0,0.3] [--only class=cross] [--by-source] [--fail-below recall@10=0.9] [--max-drop 0.02] [--json]` | Golden-set retrieval quality (tests/golden.yaml); `--set` sweeps search knobs; `--fail-below`/`--max-drop` gate (exit 1) |
| `docai check-listing "title" [--description …] [--marketplace allegro]` | Listing vs banned/restricted rules (rules.yaml) + related clauses |
| `docai serve` / `docai mcp` | REST API / MCP server |

## Sources and readers

| Reader | Sites | Notes |
|---|---|---|
| `eurlex` | EUR-Lex by CELEX, downloaded from the Publications Office's Cellar | HTML structure + official PDF pages; any language (`languages: [en, lv]`); `consolidated: true` = newest consolidated text (no recitals, no PDF pages); OJ, consolidated and pre-2008 flat layouts |
| `likumilv` | likumi.lv by id | Laws and MK rules; Latvian superscript numbering kept in paths (`Art. 4¹`); EU directives a law transposes → references. robots.txt forbids historic versions, so versions accumulate from our own snapshots |
| `webdoc` | any page or uploaded HTML/PDF/TXT | Sections from headings and numbering (`§ 4`, `4.2`); used for marketplace terms |
| `riigiteataja` | Riigi Teataja act XML (Estonia) | `translation_id` for English translations, or upload the XML saved from the act page |

eur-lex.europa.eu itself now answers automated requests with an AWS WAF challenge (HTTP 202). The reader keeps
the EUR-Lex link as the tracked and cited URL but downloads the same files from Cellar
(`publications.europa.eu/resource/celex/…`, the Publications Office's machine-access endpoint) by content
negotiation; the newest consolidated version is looked up on its SPARQL endpoint.

Lithuanian e-TAR is behind a Cloudflare challenge: use `webdoc` + `docai upload` for LT acts.

### Marketplace terms: browser crawler, discovery and the Send to docai button

`fetch: browser` / `fetch: auto` sources are loaded through **Crawl4AI** (the `crawl4ai` compose service, headless
Chromium), so pages that build their text with JavaScript work. `mode: crawl` also follows the legal links on the
source's page (terms, policies, privacy, regulamin/załączniki, noteikumi, taisyklės, …; `discover:` in
sources.yaml) and keeps each page found as its own source `<id>--<page>`, versioned and diffed like any other.

Intake is automatic: every source with a `url` (and every legal page it links to) is fetched on schedule. Manual
upload is only the fallback: an Intake task opens when a fetch is **blocked**, and for `mode: manual` sources that have
no url at all. Once a page is supplied, its task closes; the next scheduled fetch tries again automatically.

docai identifies itself and respects robots.txt; it does not try to get past bot checks (no stealth browser, CAPTCHA
solving or proxies). Sites that challenge crawlers show up as **blocked** in the Crawl tab, with the reason. As of
20 Nov 2026: Allegro answers with a DataDome CAPTCHA (fallback task). eBay's /help pages are allowed by robots.txt
rules and fetched (its robots.txt header asks for express permission for automated access: operator's call).

For those, use **Send to docai** (Crawl tab): drag the button to the bookmarks bar, open the page in your own
browser and click it. docai opens with the page, matched to its source by address (a page under a crawl source's
site becomes a new child source), and saves it on confirmation. The bookmarklet holds no key: `/capture` only keeps
the page for 15 minutes until you save it in the web app. A page sent by hand also feeds discovery, so sending
Ovoko's terms lists its privacy policy and chat terms as sources to send next. From Claude, `upload_document` does
the same with text you give it; from the shell, `docai upload`.

## Provenance and the reader

Every document, clause and search result says where it came from (`source`):
- `online_url`: the official page, anchored at the clause where the site has anchors (EUR-Lex `#art_5`, `#rct_12`,
  `#anx_III`; likumi.lv `#p12`, `#p4_1`, `#pn3`);
- `pdf_page_url`: the stored official PDF at the clause's page;
- `file_url`: the snapshot as fetched, or the uploaded file with its original name.

Each result also has a `viewer_url`: the whole document in the web reader, at that clause.

`/files/…` shows files in the browser (add `?download=1` to save one). Saved web pages are served sandboxed, so their
scripts never run. All links are absolute and use the host the request came in on (a tunnel works without config);
`DOCAI_PUBLIC_URL` is only the fallback for the separate :8001 MCP server and the CLI.

The web reader (`/#doc/{id}/c/{clause}?q=…`) shows:
- the full text with the matched clause highlighted and its article marked, plus the query words highlighted;
- ◀ ▶ to step through the other matches in that document;
- a table of contents that follows your reading position;
- a language switch that keeps the position;
- an "Online ↗" link that follows the part you're reading;
- the official PDF beside the text, following the page.

Search results are grouped by document. Each hit shows its level (article, paragraph, recital…) and why it matched
(exact words, meaning or both). Long clauses start their snippet at the first matching word.

## Search syntax and refining

The search box works like a web search engine; the same syntax works over REST (`query`, `refine`) and in the MCP `search` tool:

| Write | Means |
|---|---|
| `airbag sale consumers` | plain words: any word form plus same-meaning text (also across languages), ranked |
| `"placing on the market"` | exact phrase, must appear |
| `-recital`, `-"motor vehicle"` | must not appear |
| `source:gdpr`, `source:"AI Act"`, `-source:dsa` | only / not this law (id or short title) |
| `lang:lv` | only that language |
| `in:"Art. 5"`, `in:chapter 3`, `in:"5. pants"` | only inside that part (case and spelling tolerant; `Art. 5` never matches `Art. 50`) |
| `type:article`, `-type:recital` | only / without articles, recitals, annexes |

Only operators and no words (`source:gdpr in:"Art. 6"`) lists that text in document order. **Refine** (the second box above
the results) narrows the same search: every word in it must appear, with the same phrases, exclusions and operators.
The UI filter pills (Laws, Language, Parts, Matching) set the scope; each (i) bubble explains its part with clickable
examples. Searches are linkable: `/#search?q=…&r=…`.

**Word matching, loose ↔ strict** (`strictness` 0…1 over REST/MCP, the slider under Matching). Small words (*can, be,
to*) are ignored and every other word weighs idf², so rare words count most. A passage must hold `strictness` of that
weight: 0 (default, *Loose*) = any key word, passages with more of them first; 1 (*Strict*) = every word. In Smart mode
passages found by meaning still come in whatever the setting; in Words only mode it decides what is found.
When meaning search is down, Smart falls back to word matching and says so.

**Synonyms across languages** (`synonyms.yaml`): a query word in a group is matched as all of the group's terms,
counted as one word, so `airbags` also finds the Latvian law's *drošības spilvenu*. Results list them under
`synonyms` and the UI shows them as “Same as” chips and highlights them. Add a group when a key term is missing; keep
groups to true equivalents. A question in Latvian ranks Latvian law slightly higher (`NATIONAL_LAW_WEIGHT`).

**Lookups and hubs** (`search.py`): a query of one to three words that are all rare in the corpus (`RARE_DF`, e.g.
*autokapsēta*) is treated as a lookup, and the clauses that contain the word lead. Meaning search subtracts a share
(`CENTER`) of the mean clause vector from the question (`vector.centroids`, refreshed after embedding or with
`docai embed --centroid`). That lowers passages that are close to every question, such as the sanctions annexes'
tariff tables. Measure with `docai eval` locally, or `docai eval --url https://host` against a running
server (e.g. the GPU machine, which has every embedding).

**EU provision ↔ national law** (`clause.equivalents`, `docai equivalents [--check]`): a national law that says it
transposes a loaded directive (likumi.lv lists them) gets each clause linked to the directive provision it
implements. The match is made in the same language (the LV law against the LV text of the directive) by meaning, kept
only when close (≥ 0.78) and clearly ahead of the next candidate (≥ 0.045), then copied to the directive's other
languages. Rebuilt automatically after embedding. In search, linked clauses lend each other a quarter of their score
(`EQUIV_SHARE`), so asking about the directive also brings up the Latvian article, and every result, `get_context` and
the reader show the linked clause ("≙ LV · … Art. 12(9)").

**Definitions** (`get_definition`) search the term's synonyms too (`consumer` finds the Latvian *patērētājs*) and list
national law before EU acts, each EU definition once, with citation and links.

## How refetching is avoided

1. URLs are normalized and stored once in `crawl.urls`.
2. Not due (`next_fetch_at` in the future) → skipped; `--force` bypasses.
3. Conditional GET with stored ETag / Last-Modified → `304` downloads nothing.
4. Bot walls / captchas served as `200` (Cloudflare, DataDome, eBay "Security Measure", …) are never stored or
   compared: with a good snapshot it is a transient failure (retried with backoff, current version kept), without
   one the URL is `blocked` (Send to docai / upload).
5. Same content → `unchanged`: no snapshot, no parse. Two keys per URL, either match counts:
   `content_hash` = the parsed main content (clause paths + text; nav, header/footer, hidden elements, `<template>`,
   `display:none` and the manifest's `exclude: [css…]` are not part of it) and `page_hash` = whole-page text.
   Page chrome / session ids / rotating widgets move only `page_hash`; a parser fix moves only `content_hash`;
   a real edit moves both. Add `exclude:` for widgets that sit inside the main content (inherited by crawl children).
6. Same parsed structure → no new document version.
7. Same clause text → embedding copied, not recomputed.

Unchanged fetches double the recrawl interval (capped); a change resets it to the source's schedule.
A real change creates a new version (old one gets `valid_to`), a clause-level diff in `crawl.changes`, a notice,
and marks generated drafts citing changed clauses as `needs_review`.

**Versions.** Each (source, language) has docai's own counter `rev` (v1, v2…) independent of the publisher.
`official_version` = the publisher's marker when disclosed (EUR-Lex consolidated CELEX, Riigi Teataja text id,
manifest `version`); `change_kind` = `initial` | `official_amendment` (marker moved) | `silent_change` (text moved,
no new official version, or the source has no marker) | `reparse` (same text, better parser). Two time axes:
legal `effective_from/to` (may be future) and crawl `observed_from/to`. `Scope.as_of` filters the legal axis,
`Scope.observed_at` the crawl axis ("what we held then"). `GET /documents/{id}/versions` / MCP `list_versions`
list history with snapshot hash and diff counts. Note: without `as_of`, "current" = latest observed version,
even if its `effective_from` is still in the future.

**Clause graph.** Every clause has a stable `canonical_id` (per source+language) that survives new versions: a new
version is matched to the old one by identical text, then similar text (renumbered/moved/edited), then same path;
the rest is added/deleted. `crawl.changes.diff` lists added/removed/changed/**moved**. `clause.edges` are typed
(references, transposes, amends, depends_on, conflicts_with, equivalent, derived_from_template, ...) with provenance
(parser|embedding|ai|human), confidence and status (proposed|confirmed|rejected); only humans confirm. Parser
references and EU↔national equivalents are written as edges automatically; templates `depends_on` their legal basis
and drafts are `derived_from_template` + `depends_on` cited clauses. Tags use a lawyer-owned vocabulary
(`clause.vocabulary`, `clause.tags`; AI tags stay proposed). REST: `/clauses/{id}/graph|history|tags`, `/edges`,
`/edges/{id}/review`, `/vocabulary`, `/tags/{term}/clauses`. MCP: `get_graph`, `list_edges`, `propose_edge`,
`confirm_edge`, `get_clause_history`, `list_vocabulary`, `tag_clause`, `find_tagged_clauses`.

**Alerts.** On each new version, every changed/removed clause that something depends on becomes an `ops.alerts` row:
templates and drafts (`depends_on`/`derived_from_template`, up to 3 hops), linked clauses (transposes, implements,
equivalent, amends, references; one hop) or a watch-list item. It holds old/new text, effective date, change kind
(official vs silent), provenance links and the affected items; a lawyer reviews it and writes the impact note.
REST: `GET /alerts`, `GET /alerts/{id}`, `POST /alerts/{id}/review`; watch-lists (clause or whole source):
`/watchlists`, `/watchlists/{id}/items`. MCP: `list_alerts`, `review_alert`, `list_watchlists`, `watch`.

## Layout

```
migrations/               001 five stores (crawl, source, clause, vector, templates) · 002 notices · 003 eval
src/docai/crawl/          URL normalization, polite fetcher, crawl state
src/docai/sites/          readers: eurlex, likumilv, webdoc, riigiteataja
src/docai/static/         web UI (single page over the REST API) · auth.py optional API key
src/docai/ingest.py       pipeline, versioning, uploads, rebuild
src/docai/search.py       Scope filter + hybrid search (keyword ∪ vectors, RRF)
src/docai/tools.py        functions behind MCP (mcp_server.py) and REST (api.py)
src/docai/templates.py    DOCX templates → drafts (+PDF via Gotenberg)
src/docai/worker.py       Procrastinate scheduler/worker · notify.py notices · evaluate.py golden set
templates/<id>/           template.yaml + template.docx (make_docx.py builds the sample)
sources.yaml              what to ingest
```

## Listing checker

`rules.yaml` holds explicit rules (multilingual terms → verdict → legal-basis clauses). Today: airbags and seat-belt
pretensioners (LV pyrotechnics law Art. 12(9)). Add marketplace bans once their documents are uploaded. The checker
also returns related clauses from sources tagged `topic:banned-goods`; "no rule matched" is not a clearance.
Available as MCP `check_listing`, REST `POST /listings/check`, the UI's "Listing check" tab and the CLI.

## Search quality

`docai eval` runs tests/golden.yaml: 180 questions over all 38 sources (EN / LV / RU, a few LT / PL), each with
the clause(s) that answer it, a class (concept, definition, citation, exact term, cross EU↔national) and 12
negatives that nothing in the corpus answers. It reports recall@1/@5/@10, MRR, nDCG@10, p50/p95 latency and
breakdowns by class, language and source (`--by-source`); runs are kept in `ops.eval_runs` and shown in the Eval tab.

Results (Nov 2026, full local corpus, run #9):

| mode | r@1 | r@5 | r@10 | MRR | nDCG@10 | p95 |
|---|---|---|---|---|---|---|
| hybrid | 0.66 | 0.94 | 0.97 | 0.78 | 0.81 | 169 ms |
| semantic | 0.60 | 0.93 | 0.96 | 0.74 | 0.79 | 52 ms |
| keyword | 0.37 | 0.67 | 0.77 | 0.50 | 0.55 | 122 ms |

Calibration (`--set` sweeps on that corpus): `CENTER` 0.3 and `KEYWORD_WEIGHT` 0.1 stay (best MRR/nDCG, neighbours
within a question or two); `FULL_MATCH` is now off (0.9 cost five ranks for one). **Weak results**: each hit carries
`similarity` (cosine to the question) and a search its best as `confidence`; under `WEAK_SIMILARITY` 0.5 it is
`weak: true` with a note, so AI clients can say "not covered" instead of stretching a hit. Negatives top out at 0.49
and answerable questions start at 0.51, so it is a hint; rare-word lookups and citations are never weak.
**Citations**: "Art. 30 DSA", "GDPR Article 17", "PTAL 12. pants" are read as `source:… in:"Art. N"` (law names and
acronyms from the loaded short titles; ambiguous ones are skipped).

Gate: `docai eval --mode hybrid --fail-below recall@10=0.95 --max-drop 0.02` exits 1 on a regression; the worker
runs the same drop check nightly and sends a notice. Add a question whenever a real query fails.
