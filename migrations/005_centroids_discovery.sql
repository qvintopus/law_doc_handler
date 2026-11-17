-- Mean clause vector per language ('' = all languages). Meaning search subtracts a share of it from the query,
-- which lowers clauses that are close to everything (long lists, tariff tables): see search.CENTER.
CREATE TABLE vector.centroids (
  language    text PRIMARY KEY,
  embedding   vector(1024) NOT NULL,
  n           integer NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Pages found by `mode: crawl` sources (legal links under the start page). Each row is a child source that the
-- manifest loader adds to sources.yaml's list; gone_at marks links no longer on the page (documents are kept).
CREATE TABLE crawl.discovered (
  parent_id   text NOT NULL,
  url         text NOT NULL,
  child_id    text NOT NULL,
  title       text,
  first_seen  timestamptz NOT NULL DEFAULT now(),
  last_seen   timestamptz NOT NULL DEFAULT now(),
  gone_at     timestamptz,
  PRIMARY KEY (parent_id, url)
);
CREATE UNIQUE INDEX discovered_child_idx ON crawl.discovered (child_id);
