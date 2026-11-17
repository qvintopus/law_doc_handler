-- Clause-level equivalents between national laws and the EU acts they transpose (see src/docai/equivalents.py).
-- Stored both ways; rows go with either clause's document version.
CREATE TABLE clause.equivalents (
  clause_id      bigint NOT NULL REFERENCES clause.clauses(id) ON DELETE CASCADE,
  equivalent_id  bigint NOT NULL REFERENCES clause.clauses(id) ON DELETE CASCADE,
  sim            real NOT NULL,
  method         text NOT NULL DEFAULT 'embedding',
  PRIMARY KEY (clause_id, equivalent_id)
);
CREATE INDEX equivalents_eq_idx ON clause.equivalents (equivalent_id);
