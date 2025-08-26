BEGIN;
-- Leads: enrichment fields
ALTER TABLE leads ADD COLUMN IF NOT EXISTS primary_email TEXT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS all_emails_json JSONB;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS enrichment_score INT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS last_enriched_at TIMESTAMPTZ;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS enrichment_attempts INT DEFAULT 0;

-- Flags (jsonb) if not already present
ALTER TABLE leads ADD COLUMN IF NOT EXISTS flags_json JSONB DEFAULT '{}'::jsonb;

-- Helpful indexes for the worker
CREATE INDEX IF NOT EXISTS idx_leads_data_status_scraped_at ON leads (data_status, scraped_at);
CREATE INDEX IF NOT EXISTS idx_leads_primary_email ON leads (primary_email);

-- Canonical events log
CREATE TABLE IF NOT EXISTS lead_status_events (
  id BIGSERIAL PRIMARY KEY,
  lead_id BIGINT NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
  event TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  ts TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Owner names assist table
CREATE TABLE IF NOT EXISTS owner_names (
  id BIGSERIAL PRIMARY KEY,
  lead_id BIGINT NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
  first_name TEXT,
  last_name  TEXT,
  source     TEXT,
  confidence INT,
  created_at TIMESTAMPTZ DEFAULT now()
);
COMMIT;