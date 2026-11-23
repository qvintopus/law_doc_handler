-- Child sources found by `mode: crawl` are ingested with trigger 'discovered'.
ALTER TABLE crawl.runs DROP CONSTRAINT IF EXISTS runs_trigger_check;
ALTER TABLE crawl.runs ADD CONSTRAINT runs_trigger_check CHECK (trigger IN ('manual','schedule','forced','discovered'));
