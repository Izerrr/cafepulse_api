-- CafePulse Migration 002: Admin Auth Metadata, Audit Queue, Suggestions, Settings, Events & Logs
-- Schema: cafepulse (Supabase PostgreSQL)
-- Safe to run multiple times (idempotent).

BEGIN;

-- 1. Extend cafepulse.cafes with slug, moderation workflow, cluster, and audit timestamp
ALTER TABLE cafepulse.cafes
  ADD COLUMN IF NOT EXISTS slug VARCHAR(180),
  ADD COLUMN IF NOT EXISTS moderation_status VARCHAR(20) NOT NULL DEFAULT 'audited'
    CHECK (moderation_status IN ('pending', 'audited', 'rejected')),
  ADD COLUMN IF NOT EXISTS cluster VARCHAR(40)
    CHECK (cluster IS NULL OR cluster IN ('SPECIALTY_COFFEE', 'WARKOP_WEDANGAN', 'COFFEE_EATERY', 'COWORKING_STUDY')),
  ADD COLUMN IF NOT EXISTS last_audited_at TIMESTAMPTZ;

CREATE UNIQUE INDEX IF NOT EXISTS cafes_slug_uidx
  ON cafepulse.cafes (slug)
  WHERE slug IS NOT NULL;

CREATE INDEX IF NOT EXISTS cafes_moderation_status_idx
  ON cafepulse.cafes (moderation_status, is_active);

-- 2. Extend cafepulse.cafe_amenities with WFC-differentiating fields
ALTER TABLE cafepulse.cafe_amenities
  ADD COLUMN IF NOT EXISTS wifi_policy VARCHAR(20)
    CHECK (wifi_policy IS NULL OR wifi_policy IN ('FREE', 'VOUCHER', 'TIME_LIMITED')),
  ADD COLUMN IF NOT EXISTS seating_type VARCHAR(20)
    CHECK (seating_type IS NULL OR seating_type IN ('SOFA', 'WOODEN', 'BAR', 'OUTDOOR', 'MIXED')),
  ADD COLUMN IF NOT EXISTS price_tier VARCHAR(20)
    CHECK (price_tier IS NULL OR price_tier IN ('BUDGET', 'MID', 'PREMIUM'));

-- 3. Public "Saranin Tempat" suggestion queue
CREATE TABLE IF NOT EXISTS cafepulse.cafe_suggestions (
  id SERIAL PRIMARY KEY,
  maps_url TEXT NOT NULL,
  note TEXT,
  submitter_name VARCHAR(100),
  ip_hash VARCHAR(64),
  status VARCHAR(20) NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'reviewed', 'rejected')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS cafe_suggestions_status_idx
  ON cafepulse.cafe_suggestions (status, created_at DESC);

CREATE INDEX IF NOT EXISTS cafe_suggestions_ip_created_idx
  ON cafepulse.cafe_suggestions (ip_hash, created_at DESC);

-- 4. Runtime web controls & feature toggles managed from /admin
CREATE TABLE IF NOT EXISTS cafepulse.app_settings (
  key VARCHAR(80) PRIMARY KEY,
  value JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_by VARCHAR(150)
);

INSERT INTO cafepulse.app_settings (key, value, updated_by)
VALUES
  ('public_reviews_enabled', 'true'::jsonb, 'system'),
  ('public_map_scan_enabled', 'true'::jsonb, 'system'),
  ('maintenance_banner', '""'::jsonb, 'system'),
  ('default_map_engine', '"leaflet"'::jsonb, 'system'),
  ('hero_announcement', '""'::jsonb, 'system')
ON CONFLICT (key) DO NOTHING;

-- 5. Lightweight non-PII analytics events (recommended retention: 30-60 days)
CREATE TABLE IF NOT EXISTS cafepulse.site_events (
  id BIGSERIAL PRIMARY KEY,
  event_type VARCHAR(50) NOT NULL,
  cafe_id INTEGER REFERENCES cafepulse.cafes(id) ON DELETE SET NULL,
  ip_hash VARCHAR(64),
  metadata JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS site_events_created_idx
  ON cafepulse.site_events (created_at DESC);

CREATE INDEX IF NOT EXISTS site_events_type_created_idx
  ON cafepulse.site_events (event_type, created_at DESC);

-- 6. Admin audit logs
CREATE TABLE IF NOT EXISTS cafepulse.audit_logs (
  id BIGSERIAL PRIMARY KEY,
  actor VARCHAR(150) NOT NULL,
  action VARCHAR(80) NOT NULL,
  entity_type VARCHAR(60) NOT NULL,
  entity_id VARCHAR(60),
  summary TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS audit_logs_created_idx
  ON cafepulse.audit_logs (created_at DESC);

-- 7. Enable RLS (default-deny for anon/authenticated; Flask backend uses server DB credentials)
ALTER TABLE cafepulse.cafe_suggestions ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.app_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.site_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.audit_logs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS deny_client_cafe_suggestions ON cafepulse.cafe_suggestions;
CREATE POLICY deny_client_cafe_suggestions ON cafepulse.cafe_suggestions
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

DROP POLICY IF EXISTS deny_client_app_settings ON cafepulse.app_settings;
CREATE POLICY deny_client_app_settings ON cafepulse.app_settings
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

DROP POLICY IF EXISTS deny_client_site_events ON cafepulse.site_events;
CREATE POLICY deny_client_site_events ON cafepulse.site_events
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

DROP POLICY IF EXISTS deny_client_audit_logs ON cafepulse.audit_logs;
CREATE POLICY deny_client_audit_logs ON cafepulse.audit_logs
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

COMMIT;
