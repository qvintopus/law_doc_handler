-- docai v1 schema: five stores in one Postgres (source, clause, vector, templates, crawl) + ops.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE SCHEMA IF NOT EXISTS crawl;
CREATE SCHEMA IF NOT EXISTS source;
CREATE SCHEMA IF NOT EXISTS clause;
CREATE SCHEMA IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS templates;
CREATE SCHEMA IF NOT EXISTS ops;

-- ───────────────────────────── crawl: what to fetch, what was fetched ─────────────────────────────
CREATE TABLE crawl.sources (
  id          text PRIMARY KEY,                 -- sources.yaml id
  site        text NOT NULL,                    -- reader: eurlex, likumilv, ...
  mode        text NOT NULL DEFAULT 'fetch' CHECK (mode IN ('fetch','crawl','manual')),
  schedule    text,                             -- daily | weekly | cron expr | null = manual only
  config      jsonb NOT NULL DEFAULT '{}',      -- the full manifest entry
  tags        text[] NOT NULL DEFAULT '{}',
  enabled     boolean NOT NULL DEFAULT true,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE crawl.snapshots (
  id            bigserial PRIMARY KEY,
  url_id        bigint NOT NULL,
  fetched_at    timestamptz NOT NULL DEFAULT now(),
  content_hash  text NOT NULL,                  -- hash of cleaned content (stable across noise)
  raw_hash      text NOT NULL,                  -- hash of the stored bytes = file name
  file_ref      text NOT NULL,                  -- path in the file store
  content_type  text,
  bytes         integer,
  headers       jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE crawl.urls (
  id                bigserial PRIMARY KEY,
  source_id         text NOT NULL REFERENCES crawl.sources(id) ON DELETE CASCADE,
  url               text NOT NULL UNIQUE,       -- normalized
  role              text NOT NULL DEFAULT 'page', -- html | pdf | page | index (reader-defined)
  language          text,
  discovered_from   bigint REFERENCES crawl.urls(id) ON DELETE SET NULL,
  depth             integer NOT NULL DEFAULT 0,
  status            text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued','fetching','fetched','unchanged','changed','failed','blocked','gone','skipped')),
  first_seen_at     timestamptz NOT NULL DEFAULT now(),
  last_fetched_at   timestamptz,
  last_changed_at   timestamptz,
  next_fetch_at     timestamptz NOT NULL DEFAULT now(),
  interval_seconds  integer,                    -- current adaptive recrawl interval
  etag              text,
  last_modified     text,
  content_hash      text,
  last_snapshot_id  bigint REFERENCES crawl.snapshots(id) ON DELETE SET NULL,
  http_status       integer,
  fail_count        integer NOT NULL DEFAULT 0,
  last_error        text,
  locked_by         text,
  locked_until      timestamptz
);
CREATE INDEX urls_due_idx ON crawl.urls (next_fetch_at) WHERE status NOT IN ('gone','blocked');
CREATE INDEX urls_source_idx ON crawl.urls (source_id, status);
ALTER TABLE crawl.snapshots ADD CONSTRAINT snapshots_url_fk FOREIGN KEY (url_id) REFERENCES crawl.urls(id) ON DELETE CASCADE;
CREATE INDEX snapshots_url_idx ON crawl.snapshots (url_id, fetched_at DESC);

CREATE TABLE crawl.runs (
  id           bigserial PRIMARY KEY,
  source_id    text REFERENCES crawl.sources(id) ON DELETE CASCADE,
  trigger      text NOT NULL DEFAULT 'manual' CHECK (trigger IN ('manual','schedule','forced')),
  started_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  status       text NOT NULL DEFAULT 'running' CHECK (status IN ('running','ok','partial','failed')),
  stats        jsonb NOT NULL DEFAULT '{}',     -- discovered/fetched/not_modified/unchanged/changed/failed/skipped
  error        text
);
CREATE INDEX runs_source_idx ON crawl.runs (source_id, started_at DESC);

CREATE TABLE crawl.fetch_log (
  id           bigserial PRIMARY KEY,
  run_id       bigint REFERENCES crawl.runs(id) ON DELETE CASCADE,
  url_id       bigint NOT NULL REFERENCES crawl.urls(id) ON DELETE CASCADE,
  at           timestamptz NOT NULL DEFAULT now(),
  result       text NOT NULL,                   -- not_due | not_modified | unchanged | changed | new | failed | blocked
  http_status  integer,
  bytes        integer,
  duration_ms  integer,
  error        text
);
CREATE INDEX fetch_log_url_idx ON crawl.fetch_log (url_id, at DESC);

-- ───────────────────────────── source: documents and pages ─────────────────────────────
CREATE TABLE source.documents (
  id                bigserial PRIMARY KEY,
  source_id         text NOT NULL REFERENCES crawl.sources(id) ON DELETE CASCADE,
  external_id       text,                       -- CELEX, likumi.lv id, ...
  eli               text,
  title             text NOT NULL,
  short_title       text,
  jurisdiction      text NOT NULL,              -- EU, LV, LT, EE, platform:allegro ...
  doc_type          text NOT NULL,              -- regulation, directive, law, terms, policy ...
  language          text NOT NULL,
  version_label     text,
  valid_from        date,                       -- null = since always (first known version)
  valid_to          date,                       -- null = current version
  content_hash      text NOT NULL,              -- hash of the parsed structure
  html_snapshot_id  bigint REFERENCES crawl.snapshots(id) ON DELETE SET NULL,
  pdf_snapshot_id   bigint REFERENCES crawl.snapshots(id) ON DELETE SET NULL,
  page_count        integer NOT NULL DEFAULT 0,
  tags              text[] NOT NULL DEFAULT '{}',
  meta              jsonb NOT NULL DEFAULT '{}',
  created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX documents_current_uq ON source.documents (source_id, language) WHERE valid_to IS NULL;
CREATE INDEX documents_tags_idx ON source.documents USING gin (tags);
CREATE INDEX documents_ext_idx ON source.documents (external_id);

CREATE TABLE source.pages (
  doc_id    bigint NOT NULL REFERENCES source.documents(id) ON DELETE CASCADE,
  page_no   integer NOT NULL,
  text      text NOT NULL,
  file_ref  text,
  PRIMARY KEY (doc_id, page_no)
);

CREATE TABLE source.collections (
  id           text PRIMARY KEY,
  name         text NOT NULL,
  description  text,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE source.collection_documents (
  collection_id  text NOT NULL REFERENCES source.collections(id) ON DELETE CASCADE,
  source_id      text NOT NULL REFERENCES crawl.sources(id) ON DELETE CASCADE,  -- by source: survives new versions
  PRIMARY KEY (collection_id, source_id)
);

CREATE TABLE source.summaries (
  doc_id      bigint NOT NULL REFERENCES source.documents(id) ON DELETE CASCADE,
  path        text NOT NULL DEFAULT '',          -- '' = whole document, else clause path (chapter ...)
  summary     text NOT NULL,
  model       text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (doc_id, path)
);

-- ───────────────────────────── clause: structured legal units ─────────────────────────────
CREATE TABLE clause.clauses (
  id            bigserial PRIMARY KEY,
  doc_id        bigint NOT NULL REFERENCES source.documents(id) ON DELETE CASCADE,
  parent_id     bigint REFERENCES clause.clauses(id) ON DELETE CASCADE,
  ord           integer NOT NULL,               -- document order
  path          text NOT NULL,                  -- 'Art. 5(1)(a)', 'Annex III 1(a)', 'Chapter III', 'Recital 12'
  ancestors     text[] NOT NULL DEFAULT '{}',   -- paths of all containers, for `within`
  level         text NOT NULL,                  -- chapter, section, article, paragraph, point, recital, annex, ...
  label         text,                           -- '(a)', '1.', 'Article 5'
  heading       text,
  text          text NOT NULL DEFAULT '',       -- own text only
  full_text     text NOT NULL DEFAULT '',       -- own text + all descendants
  is_unit       boolean NOT NULL DEFAULT false, -- retrieval unit: searched and embedded
  clause_type   text,                           -- definition, obligation, prohibition, ... (later)
  page_start    integer,
  page_end      integer,
  content_hash  text NOT NULL,
  tsv           tsvector GENERATED ALWAYS AS (
                  setweight(to_tsvector('simple', coalesce(heading,'')), 'A') ||
                  setweight(to_tsvector('simple', left(full_text, 200000)), 'B')) STORED,
  UNIQUE (doc_id, path)
);
CREATE INDEX clauses_doc_ord_idx ON clause.clauses (doc_id, ord);
CREATE INDEX clauses_tsv_idx ON clause.clauses USING gin (tsv);
CREATE INDEX clauses_ancestors_idx ON clause.clauses USING gin (ancestors);
CREATE INDEX clauses_hash_idx ON clause.clauses (content_hash);

CREATE TABLE clause.definitions (
  id         bigserial PRIMARY KEY,
  doc_id     bigint NOT NULL REFERENCES source.documents(id) ON DELETE CASCADE,
  clause_id  bigint NOT NULL REFERENCES clause.clauses(id) ON DELETE CASCADE,
  term       text NOT NULL,
  term_norm  text NOT NULL
);
CREATE INDEX definitions_term_idx ON clause.definitions USING gin (term_norm gin_trgm_ops);

CREATE TABLE clause.references (
  id              bigserial PRIMARY KEY,
  from_clause_id  bigint NOT NULL REFERENCES clause.clauses(id) ON DELETE CASCADE,
  to_clause_id    bigint REFERENCES clause.clauses(id) ON DELETE CASCADE,
  to_external_id  text,                          -- CELEX or law id when target is not loaded
  to_path         text,
  kind            text NOT NULL DEFAULT 'refers_to' -- refers_to, amends, implements, transposes
);
CREATE INDEX references_from_idx ON clause.references (from_clause_id);
CREATE INDEX references_to_idx ON clause.references (to_clause_id);

-- ───────────────────────────── vector: embeddings ─────────────────────────────
CREATE TABLE vector.embeddings (
  clause_id     bigint PRIMARY KEY REFERENCES clause.clauses(id) ON DELETE CASCADE,
  model         text NOT NULL,
  content_hash  text NOT NULL,                  -- embedded text hash, reused across versions
  embedding     vector(1024) NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX embeddings_hnsw_idx ON vector.embeddings USING hnsw (embedding vector_cosine_ops);
CREATE INDEX embeddings_hash_idx ON vector.embeddings (content_hash, model);

-- ───────────────────────────── templates ─────────────────────────────
CREATE TABLE templates.templates (
  id              text NOT NULL,
  version         integer NOT NULL DEFAULT 1,
  name            text NOT NULL,
  language        text NOT NULL,
  file_ref        text NOT NULL,                -- DOCX with docxtpl placeholders
  variables       jsonb NOT NULL DEFAULT '{}',  -- JSON schema
  legal_basis     jsonb NOT NULL DEFAULT '[]',  -- [{source_id, path}]
  instructions    text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (id, version)
);
CREATE TABLE templates.generated_documents (
  id                bigserial PRIMARY KEY,
  template_id       text NOT NULL,
  template_version  integer NOT NULL,
  values            jsonb NOT NULL,
  cited_clause_ids  bigint[] NOT NULL DEFAULT '{}',
  docx_ref          text,
  pdf_ref           text,
  status            text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','needs_review','final')),
  created_by        text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (template_id, template_version) REFERENCES templates.templates(id, version)
);

-- ───────────────────────────── crawl.changes (needs documents) ─────────────────────────────
CREATE TABLE crawl.changes (
  id               bigserial PRIMARY KEY,
  source_id        text NOT NULL REFERENCES crawl.sources(id) ON DELETE CASCADE,
  language         text,
  old_document_id  bigint REFERENCES source.documents(id) ON DELETE SET NULL,
  new_document_id  bigint REFERENCES source.documents(id) ON DELETE SET NULL,
  detected_at      timestamptz NOT NULL DEFAULT now(),
  diff             jsonb NOT NULL,               -- {added:[paths], removed:[paths], changed:[paths]}
  review_status    text NOT NULL DEFAULT 'new' CHECK (review_status IN ('new','seen','accepted','ignored')),
  reviewed_by      text,
  reviewed_at      timestamptz
);
CREATE INDEX changes_review_idx ON crawl.changes (review_status, detected_at DESC);

-- ───────────────────────────── ops: audit ─────────────────────────────
CREATE TABLE ops.query_log (
  id          bigserial PRIMARY KEY,
  at          timestamptz NOT NULL DEFAULT now(),
  client      text,                              -- mcp | rest | cli
  tool        text NOT NULL,
  args        jsonb NOT NULL DEFAULT '{}',
  result_ids  bigint[] NOT NULL DEFAULT '{}',
  duration_ms integer
);
