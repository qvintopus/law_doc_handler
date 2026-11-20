-- Stable clause identity + shared clause graph.
-- A canonical id names "the same clause" across versions of a document (per source+language), so edges, tags
-- and alerts survive new versions. Templates and generated drafts get a canonical id too (kind), so they are graph nodes.

CREATE TABLE clause.canonical (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id   text NOT NULL,                  -- source id, or 'template:<id>' / 'generated:<id>' for non-law nodes
  language    text NOT NULL DEFAULT '',
  kind        text NOT NULL DEFAULT 'clause' CHECK (kind IN ('clause','template','generated')),
  ref         text,                           -- template id / generated document id for non-clause nodes
  created_at  timestamptz NOT NULL DEFAULT now(),
  retired_at  timestamptz                     -- last version no longer has the clause
);
CREATE INDEX canonical_source_idx ON clause.canonical (source_id, language);
CREATE UNIQUE INDEX canonical_node_uq ON clause.canonical (kind, ref) WHERE ref IS NOT NULL;

ALTER TABLE clause.clauses ADD COLUMN canonical_id uuid REFERENCES clause.canonical(id);
ALTER TABLE clause.clauses ADD COLUMN moved_from text;     -- previous path when matched to the earlier version by content
CREATE INDEX clauses_canonical_idx ON clause.clauses (canonical_id);

-- Backfill: one canonical id per (source, language, path); versions already stored are matched by path only.
CREATE TEMP TABLE _canon ON COMMIT DROP AS
  SELECT gen_random_uuid() AS id, d.source_id, d.language, c.path
  FROM source.documents d JOIN clause.clauses c ON c.doc_id = d.id
  GROUP BY d.source_id, d.language, c.path;
INSERT INTO clause.canonical (id, source_id, language) SELECT id, source_id, language FROM _canon;
UPDATE clause.clauses c SET canonical_id = k.id
FROM source.documents d, _canon k
WHERE d.id = c.doc_id AND k.source_id = d.source_id AND k.language = d.language AND k.path = c.path;

-- Typed edges between canonical nodes, with provenance and a review state.
CREATE TABLE clause.edges (
  id              bigserial PRIMARY KEY,
  from_canonical  uuid NOT NULL REFERENCES clause.canonical(id) ON DELETE CASCADE,
  to_canonical    uuid REFERENCES clause.canonical(id) ON DELETE CASCADE,
  to_external     text,                       -- CELEX / law id when the target is not loaded
  to_path         text,
  type            text NOT NULL CHECK (type IN ('references','annex_of','amends','transposes','implements','depends_on',
                                                'conflicts_with','equivalent','derived_from_template','supersedes')),
  provenance      text NOT NULL CHECK (provenance IN ('parser','embedding','ai','human')),
  confidence      real,
  status          text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','confirmed','rejected')),
  confirmed_by    text,
  confirmed_at    timestamptz,
  valid_from_doc  bigint,                     -- document row the edge was first seen in (parser edges)
  valid_to_doc    bigint,                     -- set when a later version no longer has it
  meta            jsonb NOT NULL DEFAULT '{}',
  created_at      timestamptz NOT NULL DEFAULT now(),
  CHECK (to_canonical IS NOT NULL OR to_external IS NOT NULL)
);
CREATE UNIQUE INDEX edges_uq ON clause.edges (from_canonical, type, coalesce(to_canonical, '00000000-0000-0000-0000-000000000000'),
                                              coalesce(to_external, ''), coalesce(to_path, ''));
CREATE INDEX edges_from_idx ON clause.edges (from_canonical);
CREATE INDEX edges_to_idx ON clause.edges (to_canonical);
CREATE INDEX edges_ext_idx ON clause.edges (to_external) WHERE to_canonical IS NULL;

-- Backfill from parser references ('refers_to' → references) and embedding equivalents (one row per pair).
INSERT INTO clause.edges (from_canonical, to_external, to_path, type, provenance, status, valid_from_doc)
SELECT DISTINCT c.canonical_id, r.to_external_id, r.to_path,
       CASE r.kind WHEN 'refers_to' THEN 'references' WHEN 'amends' THEN 'amends' WHEN 'implements' THEN 'implements'
                   WHEN 'transposes' THEN 'transposes' ELSE 'references' END,
       'parser', 'confirmed', c.doc_id
FROM clause.references r JOIN clause.clauses c ON c.id = r.from_clause_id
WHERE r.to_external_id IS NOT NULL AND c.canonical_id IS NOT NULL
ON CONFLICT DO NOTHING;

INSERT INTO clause.edges (from_canonical, to_canonical, type, provenance, confidence, status)
SELECT DISTINCT a.canonical_id, b.canonical_id, 'equivalent', 'embedding', q.sim, 'proposed'
FROM clause.equivalents q JOIN clause.clauses a ON a.id = q.clause_id JOIN clause.clauses b ON b.id = q.equivalent_id
WHERE q.clause_id < q.equivalent_id AND a.canonical_id IS NOT NULL AND b.canonical_id IS NOT NULL
  AND a.canonical_id <> b.canonical_id
ON CONFLICT DO NOTHING;

-- Lawyer-owned vocabulary and tags (AI proposes, a person confirms).
CREATE TABLE clause.vocabulary (
  id          serial PRIMARY KEY,
  term        text NOT NULL UNIQUE,
  definition  text,
  owner       text,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE clause.tags (
  canonical_id  uuid NOT NULL REFERENCES clause.canonical(id) ON DELETE CASCADE,
  term_id       integer NOT NULL REFERENCES clause.vocabulary(id) ON DELETE CASCADE,
  status        text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','confirmed','rejected')),
  proposed_by   text,
  confirmed_by  text,
  confirmed_at  timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (canonical_id, term_id)
);
CREATE INDEX tags_term_idx ON clause.tags (term_id);

-- Diffs now also list moved clauses (same canonical id, different path): see graph.match_clauses.
