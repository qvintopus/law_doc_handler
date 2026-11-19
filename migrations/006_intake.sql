-- Guided manual intake: pages that cannot be fetched automatically (bot challenge, no robots permission, login) wait
-- here as tasks for an admin, who opens the guide, drops the downloaded files and confirms where each came from.
CREATE TABLE crawl.intake_tasks (
  id          bigserial PRIMARY KEY,
  source_id   text NOT NULL REFERENCES crawl.sources(id) ON DELETE CASCADE,
  reason      text NOT NULL CHECK (reason IN ('blocked','manual_source','stale')),
  detail      text,
  status      text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','in_progress','done','dismissed')),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
-- one open task per source
CREATE UNIQUE INDEX intake_open_idx ON crawl.intake_tasks (source_id) WHERE status IN ('pending','in_progress');

CREATE TABLE crawl.intake_files (
  id            bigserial PRIMARY KEY,
  task_id       bigint NOT NULL REFERENCES crawl.intake_tasks(id) ON DELETE CASCADE,
  filename      text NOT NULL,
  file_ref      text NOT NULL,
  content_type  text,
  bytes         integer NOT NULL,
  reference_url text,                 -- the online page the content is from (used for citations)
  url_origin    text CHECK (url_origin IN ('previous','source','typed')),
  accepted      boolean NOT NULL DEFAULT false,
  result        jsonb,                -- outcome of the ingest when the task is completed
  created_at    timestamptz NOT NULL DEFAULT now()
);

-- Pages posted by the Send to docai bookmarklet; kept in the file store so they survive a restart.
CREATE TABLE crawl.captures (
  token       text PRIMARY KEY,
  url         text NOT NULL,
  title       text,
  file_ref    text NOT NULL,
  bytes       integer NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
