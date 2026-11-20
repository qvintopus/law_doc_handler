-- Own version counter, official version, legal (effective) vs observed (crawl) time axes, change kind.
ALTER TABLE source.documents
  ADD COLUMN rev              integer,
  ADD COLUMN official_version text,          -- what the publisher calls it (consolidation id/date), null = not disclosed
  ADD COLUMN effective_from   date,          -- legal axis: in force from (may be in the future)
  ADD COLUMN effective_to     date,
  ADD COLUMN observed_from    timestamptz,   -- our axis: when we first saw this text
  ADD COLUMN observed_to      timestamptz,   -- when a newer text replaced it
  ADD COLUMN change_kind      text CHECK (change_kind IN ('initial','official_amendment','silent_change','reparse'));

UPDATE source.documents d SET rev = r.n
  FROM (SELECT id, row_number() OVER (PARTITION BY source_id, language ORDER BY id) AS n FROM source.documents) r
 WHERE r.id = d.id;
UPDATE source.documents SET effective_from = valid_from, effective_to = valid_to, observed_from = created_at,
  official_version = COALESCE(meta->>'official_version', meta->>'consolidated_celex', meta->>'globaalID'),
  change_kind = CASE WHEN rev = 1 THEN 'initial' ELSE 'silent_change' END;
UPDATE source.documents d SET observed_to = n.created_at
  FROM source.documents n
 WHERE n.source_id = d.source_id AND n.language = d.language AND n.rev = d.rev + 1;

ALTER TABLE source.documents ALTER COLUMN rev SET NOT NULL, ALTER COLUMN observed_from SET NOT NULL,
  ALTER COLUMN observed_from SET DEFAULT now(), ALTER COLUMN change_kind SET NOT NULL;
CREATE UNIQUE INDEX documents_rev_uq ON source.documents (source_id, language, rev);

ALTER TABLE crawl.changes ADD COLUMN change_kind text, ADD COLUMN old_official text, ADD COLUMN new_official text;
UPDATE crawl.changes ch SET change_kind = d.change_kind, new_official = d.official_version
  FROM source.documents d WHERE d.id = ch.new_document_id;
