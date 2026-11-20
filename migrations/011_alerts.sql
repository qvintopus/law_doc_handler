-- Alerts: a changed/removed clause that something depends on (templates, drafts, other clauses) or that is watched.
CREATE TABLE ops.alerts (
  id                  bigserial PRIMARY KEY,
  change_id           bigint NOT NULL REFERENCES crawl.changes(id) ON DELETE CASCADE,
  canonical_id        uuid NOT NULL,
  kind                text NOT NULL CHECK (kind IN ('changed','removed','added','moved')),
  source_id           text NOT NULL,
  language            text,
  path                text NOT NULL,
  old_text            text,
  new_text            text,
  effective_from      date,
  change_kind         text,                       -- official_amendment | silent_change | reparse
  source              jsonb NOT NULL DEFAULT '{}', -- provenance links of the new document
  affected_templates  text[] NOT NULL DEFAULT '{}',
  affected_generated  bigint[] NOT NULL DEFAULT '{}',
  affected_clauses    jsonb NOT NULL DEFAULT '[]', -- [{canonical_id, source_id, path, via}]
  watchlists          integer[] NOT NULL DEFAULT '{}',
  impact_note         text,                        -- lawyer-reviewed
  review_status       text NOT NULL DEFAULT 'new' CHECK (review_status IN ('new','confirmed','dismissed')),
  reviewed_by         text,
  reviewed_at         timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (change_id, canonical_id, kind)
);
CREATE INDEX alerts_status_idx ON ops.alerts (review_status, created_at DESC);
CREATE INDEX alerts_source_idx ON ops.alerts (source_id);

-- Watch-lists: clauses or whole sources a user follows (audit seeding, "what to monitor").
CREATE TABLE ops.watchlists (
  id          serial PRIMARY KEY,
  name        text NOT NULL,
  owner       text,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE ops.watchlist_items (
  id            serial PRIMARY KEY,
  watchlist_id  integer NOT NULL REFERENCES ops.watchlists(id) ON DELETE CASCADE,
  canonical_id  uuid REFERENCES clause.canonical(id) ON DELETE CASCADE,
  source_id     text,
  note          text,
  CHECK (canonical_id IS NOT NULL OR source_id IS NOT NULL)
);
CREATE UNIQUE INDEX watchlist_items_uq ON ops.watchlist_items
  (watchlist_id, coalesce(canonical_id, '00000000-0000-0000-0000-000000000000'), coalesce(source_id, ''));
