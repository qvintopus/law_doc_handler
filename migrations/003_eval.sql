-- Retrieval quality over time (golden set, see tests/golden.yaml).
CREATE TABLE ops.eval_runs (
  id         bigserial PRIMARY KEY,
  at         timestamptz NOT NULL DEFAULT now(),
  mode       text NOT NULL,
  questions  integer NOT NULL,
  recall_5   real,
  recall_10  real,
  mrr        real,
  details    jsonb NOT NULL DEFAULT '[]'
);
