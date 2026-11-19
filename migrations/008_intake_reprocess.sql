-- dirty: file changed since it was last processed (new/edited/replaced); reprocess: re-parse even if identical.
ALTER TABLE crawl.intake_files ADD COLUMN dirty boolean NOT NULL DEFAULT true;
ALTER TABLE crawl.intake_files ADD COLUMN reprocess boolean NOT NULL DEFAULT false;
UPDATE crawl.intake_files SET dirty=false WHERE result->>'ok' = 'true';

-- Repair: an earlier "Dismiss" on a reopened, already-saved task hid it. Tasks that had files and whose source
-- has documents are history, not dismissals.
UPDATE crawl.intake_files f SET result='{"ok": true, "restored": true}'::jsonb, dirty=false
 FROM crawl.intake_tasks t
 WHERE f.task_id=t.id AND t.status='dismissed' AND f.result IS NULL
   AND EXISTS (SELECT 1 FROM source.documents d WHERE d.source_id=t.source_id);
UPDATE crawl.intake_tasks t SET status='done', updated_at=now()
 WHERE t.status='dismissed'
   AND EXISTS (SELECT 1 FROM crawl.intake_files f WHERE f.task_id=t.id)
   AND EXISTS (SELECT 1 FROM source.documents d WHERE d.source_id=t.source_id);
