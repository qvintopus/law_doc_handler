-- Intake reasons: split 'blocked' into HTTP block / bot challenge / script shell; 'stale' = manual source due a refresh.
ALTER TABLE crawl.intake_tasks DROP CONSTRAINT IF EXISTS intake_tasks_reason_check;
ALTER TABLE crawl.intake_tasks ADD CONSTRAINT intake_tasks_reason_check
  CHECK (reason IN ('blocked','challenge','script_shell','manual_source','stale'));
-- existing blocked tasks whose last error was a bot challenge
UPDATE crawl.intake_tasks SET reason='challenge'
WHERE reason='blocked' AND detail ~* 'challenge|captcha|anti-bot|waf';
