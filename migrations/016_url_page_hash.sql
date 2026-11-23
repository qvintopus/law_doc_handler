-- Second comparison key per URL: hash of the whole page text (Reader.clean_hash). content_hash is now the parsed
-- main content. Same content = either key matches, so page chrome noise and parser fixes are not page changes.
ALTER TABLE crawl.urls ADD COLUMN IF NOT EXISTS page_hash text;
UPDATE crawl.urls SET page_hash = content_hash WHERE page_hash IS NULL AND content_hash NOT LIKE 'c:%';
