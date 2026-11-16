-- Notices sent about detected changes and crawl problems (also the audit trail when no channel is configured).
CREATE TABLE ops.notifications (
  id         bigserial PRIMARY KEY,
  at         timestamptz NOT NULL DEFAULT now(),
  kind       text NOT NULL,                 -- change | failure | eval
  source_id  text,
  subject    text NOT NULL,
  body       text NOT NULL,
  channels   text[] NOT NULL DEFAULT '{}',  -- webhook, email (empty = logged only)
  errors     text
);
CREATE INDEX notifications_at_idx ON ops.notifications (at DESC);
