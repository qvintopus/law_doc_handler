-- Richer eval runs: nDCG@10, p95 latency, breakdowns (class / language / source) and negatives in `summary`.
ALTER TABLE ops.eval_runs ADD COLUMN IF NOT EXISTS ndcg_10 real;
ALTER TABLE ops.eval_runs ADD COLUMN IF NOT EXISTS p95_ms integer;
ALTER TABLE ops.eval_runs ADD COLUMN IF NOT EXISTS summary jsonb NOT NULL DEFAULT '{}';
