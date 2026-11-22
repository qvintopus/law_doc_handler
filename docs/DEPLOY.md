# Moving docai to the cloud (v2)

The same images run in the cloud; what changes is where Postgres, files and the embedding model live,
and that the API must be protected. Nothing below is needed for local use.

## 0. Moving the local setup to another machine (e.g. one with a GPU)

Data is not in git (the dump with vectors is ~100 MB and grows). `data/` holds the fetched law documents and
uploads (`data/files/`, content-addressed) and the database dump (`data/db/docai.dump`: documents, clauses, vectors,
crawl state, templates). Copy it alongside the repo:

```bash
# old machine
docker compose exec -T postgres pg_dump -U docai -Fc docai > data/db/docai.dump
rsync -a --info=progress2 data/ newhost:law_doc_handler/data/      # or restore from ./backups + a files copy
# new machine (repo cloned, .env copied, NVIDIA driver + nvidia-container-toolkit installed)
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d postgres embeddings gotenberg
docker compose exec -T postgres pg_restore -U docai -d docai --clean --if-exists < data/db/docai.dump
docker compose run --rm docai docai embed                      # vectors for clauses ingested with --no-embed
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d docai mcp worker
```

Starting from scratch instead (no dump) is also fine: `docai migrate`, `docai ingest`, `docai templates sync`, and
re-upload the manual sources. Keep the same embedding model (bge-m3): vectors from different models must not be mixed.

## 1. Minimum for a single server (simplest)

One VM in an EU region (8 vCPU / 16 GB is enough for the current data; a small GPU makes embedding ~20× faster):

```bash
git clone … && cd law_doc_handler
cp .env.example .env
echo "DOCAI_API_KEY=$(openssl rand -hex 24)" >> .env      # REST + MCP now require it
docker compose up -d
docker compose run --rm docai docai migrate
docker compose run --rm docai docai ingest
docker compose run --rm docai docai templates sync
```

For an internet-facing server use the prod override instead of plain `docker compose up -d`:

```bash
echo "DOCAI_DOMAIN=docai.example.eu" >> .env                 # DNS A/AAAA record → this server; ports 80+443 open
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

It adds Caddy (automatic TLS, `Caddyfile`) in front of the web app, which serves UI, REST (`/v1`) and MCP (`/mcp`);
the separate :8001 MCP server is not started (`--profile separate-mcp` if wanted). Restart policies, a healthcheck
on `docai`, and a `backup` service writing a nightly `pg_dump` to `./backups` (kept `DOCAI_BACKUP_KEEP_DAYS`, 14).
Claude Code then connects with:

```json
{"mcpServers": {"docai": {"type": "http", "url": "https://docai.example.eu/mcp",
                          "headers": {"Authorization": "Bearer <DOCAI_API_KEY>"}}}}
```

Backups: copy `./backups` and the `data/files` folder (content-addressed, so rsync is cheap) off the machine.

## 1b. Integrating another project over the internet

- Base URL: `https://<host>/v1/…` (same routes as unprefixed; OpenAPI at `/openapi.json`, docs at `/docs`).
  MCP for AI clients: `https://<host>/mcp`.
- One key per integration: `docai keys create my-app --scope read` (or `POST /keys` with the admin key);
  `docai keys list`, `docai keys revoke my-app`. Scopes: `read` = GETs and read-only POSTs (`/search`,
  `/search/compact`, `/documents`, `/clauses`, `/listings/check`); `write` = reviews, uploads, edits and MCP;
  `admin` = `/keys`. Check a key with `GET /v1/whoami`.
- Browser apps on another origin: `DOCAI_CORS_ORIGINS`. Limits: `DOCAI_MAX_BODY_MB`, `DOCAI_RATE_LIMIT_PER_MINUTE`
  (per key, in-process).
- Push instead of poll: `DOCAI_EVENT_WEBHOOK_URL` (+ `_SECRET`) receives `change.detected` / `crawl.failed` JSON;
  verify `X-Docai-Signature` = `sha256=` HMAC-SHA256 of `"<X-Docai-Timestamp>.<raw body>"`.
- Uploads for manual/web sources: `POST /v1/sources/{id}/upload` (multipart `file`, optional `language`,
  `original_url`); `GET /v1/sources` lists which take uploads.

## 2. Managed services (when one server is not enough)

| Piece | Local | Cloud option | What to change |
|---|---|---|---|
| Postgres + pgvector | `pgvector/pgvector:pg17` | Managed Postgres 16/17 with the `vector` and `pg_trgm` extensions (most EU providers offer both) | `DOCAI_DATABASE_URL`; run `docai migrate` once |
| Job queue | Procrastinate tables in the same DB | unchanged | – |
| File store | `./data/files` volume | S3-compatible bucket (EU) | `files.py` is the only module touching files (`put`, `get`, `path`); add an S3 branch there |
| Embeddings | TEI CPU container | TEI GPU image, or a hosted embedding endpoint with the same `/embed` API | `DOCAI_EMBED_URL` (keep the same model: vectors from different models must not be mixed) |
| PDF conversion | Gotenberg container | unchanged (stateless) | `DOCAI_GOTENBERG_URL` |
| API / MCP / worker | 3 containers | any container service; scale `docai`/`mcp` horizontally, `worker` to 2+ (jobs use locks) | – |

## 3. Before client documents go in

Client documents (planned "later") need more than an API key:
- users and per-client access (Postgres row-level security on `source.documents` by tenant, or a schema per client);
- encryption at rest for the bucket and database (provider setting) and an audit trail (`ops.query_log` exists);
- a data-processing agreement with the hosting provider (GDPR Art. 28), EU region only.

## 4. Scaling triggers (from the design)

Move vectors to a dedicated engine (e.g. Qdrant) only past several million clauses or when filtered vector
queries get slow; the tool layer (`search.py`) is the only place that would change.
