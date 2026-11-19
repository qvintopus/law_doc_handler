-- Reference URL read from the saved file itself (MHTML records the address it was saved from).
ALTER TABLE crawl.intake_files DROP CONSTRAINT IF EXISTS intake_files_url_origin_check;
ALTER TABLE crawl.intake_files ADD CONSTRAINT intake_files_url_origin_check
  CHECK (url_origin IN ('previous','source','typed','file'));
