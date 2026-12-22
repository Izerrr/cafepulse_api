-- CafePulse Migration 003: WFC Differentiating Attributes & 1-Tap Crowd Pulse Reports
-- Schema: cafepulse (Supabase PostgreSQL)
-- Safe to run multiple times (idempotent).

BEGIN;

-- 1. Extend cafepulse.cafe_amenities with Wi-Fi toggle, live music, smoking & parking
ALTER TABLE cafepulse.cafe_amenities
  ADD COLUMN IF NOT EXISTS has_wifi BOOLEAN NOT NULL DEFAULT true,
  ADD COLUMN IF NOT EXISTS has_live_music BOOLEAN NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS live_music_schedule VARCHAR(120),
  ADD COLUMN IF NOT EXISTS smoking_area VARCHAR(25)
    CHECK (smoking_area IS NULL OR smoking_area IN ('NONE', 'OUTDOOR', 'INDOOR_SEPARATED', 'INDOOR_ALL')),
  ADD COLUMN IF NOT EXISTS parking_info VARCHAR(25)
    CHECK (parking_info IS NULL OR parking_info IN ('MOTOR_ONLY', 'CAR_LIMITED', 'CAR_SPACIOUS'));

-- 2. Lightweight 1-tap crowd pulse check-ins ("Rame Beneran Gak?")
CREATE TABLE IF NOT EXISTS cafepulse.crowd_reports (
  id BIGSERIAL PRIMARY KEY,
  cafe_id INTEGER NOT NULL REFERENCES cafepulse.cafes(id) ON DELETE CASCADE,
  status VARCHAR(15) NOT NULL CHECK (status IN ('LOW', 'MODERATE', 'FULL')),
  ip_hash VARCHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS crowd_reports_cafe_created_idx
  ON cafepulse.crowd_reports (cafe_id, created_at DESC);

CREATE INDEX IF NOT EXISTS crowd_reports_ip_cafe_created_idx
  ON cafepulse.crowd_reports (ip_hash, cafe_id, created_at DESC);

-- 3. Enable RLS (default-deny for anon/authenticated; Flask backend writes/reads)
ALTER TABLE cafepulse.crowd_reports ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS deny_client_crowd_reports ON cafepulse.crowd_reports;
CREATE POLICY deny_client_crowd_reports ON cafepulse.crowd_reports
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

COMMIT;
