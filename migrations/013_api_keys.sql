-- Named API keys for outside integrations. Only a SHA-256 of the key is stored. scope: read < write < admin.
-- DOCAI_API_KEY (env) stays the bootstrap admin key; auth is on only while it is set.
CREATE TABLE IF NOT EXISTS ops.api_keys (
  id           bigserial PRIMARY KEY,
  name         text NOT NULL UNIQUE,
  key_hash     text NOT NULL UNIQUE,
  prefix       text NOT NULL,
  scope        text NOT NULL CHECK (scope IN ('read','write','admin')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  revoked_at   timestamptz
);
