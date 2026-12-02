-- CafePulse Migration 001: Google Maps Metadata, Community Reviews, Performance Indexes & RLS
-- Schema: cafepulse (Supabase PostgreSQL)
-- Safe to run multiple times (idempotent).

BEGIN;

-- 1. Extend cafepulse.cafes with Google Maps & category metadata
ALTER TABLE cafepulse.cafes
  ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'CAFE'
    CHECK (category IN ('CAFE', 'WARKOP', 'RESTO')),
  ADD COLUMN IF NOT EXISTS district VARCHAR(100),
  ADD COLUMN IF NOT EXISTS google_place_id VARCHAR(255),
  ADD COLUMN IF NOT EXISTS google_maps_url TEXT,
  ADD COLUMN IF NOT EXISTS google_rating NUMERIC(2,1),
  ADD COLUMN IF NOT EXISTS google_total_reviews INTEGER;

-- 2. Extend cafepulse.reviews for public/community reviews alongside registered users
ALTER TABLE cafepulse.reviews
  ADD COLUMN IF NOT EXISTS reviewer_name VARCHAR(100);

ALTER TABLE cafepulse.reviews
  ALTER COLUMN user_id DROP NOT NULL;

-- 3. Uniqueness & query performance indexes (PostgreSQL best practices)
CREATE UNIQUE INDEX IF NOT EXISTS cafes_google_place_id_uidx
  ON cafepulse.cafes (google_place_id)
  WHERE google_place_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS cafes_owner_id_idx
  ON cafepulse.cafes (owner_id);

CREATE INDEX IF NOT EXISTS cafes_active_crowd_idx
  ON cafepulse.cafes (is_active, crowd_density)
  WHERE is_active = true;

CREATE INDEX IF NOT EXISTS reviews_cafe_id_idx
  ON cafepulse.reviews (cafe_id);

CREATE INDEX IF NOT EXISTS reviews_user_id_idx
  ON cafepulse.reviews (user_id);

CREATE INDEX IF NOT EXISTS menu_items_cafe_id_idx
  ON cafepulse.menu_items (cafe_id);

CREATE INDEX IF NOT EXISTS preorders_user_id_idx
  ON cafepulse.preorders (user_id);

CREATE INDEX IF NOT EXISTS preorders_cafe_id_idx
  ON cafepulse.preorders (cafe_id);

CREATE INDEX IF NOT EXISTS order_items_menu_item_id_idx
  ON cafepulse.order_items (menu_item_id);

-- 4. Enable Row Level Security (RLS) on all tables & apply least-privilege policies
ALTER TABLE cafepulse.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.cafes ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.cafe_amenities ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.menu_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.preorders ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.order_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE cafepulse.reviews ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS public_read_active_cafes ON cafepulse.cafes;
CREATE POLICY public_read_active_cafes ON cafepulse.cafes
  FOR SELECT TO anon, authenticated
  USING (is_active = true);

DROP POLICY IF EXISTS public_read_amenities ON cafepulse.cafe_amenities;
CREATE POLICY public_read_amenities ON cafepulse.cafe_amenities
  FOR SELECT TO anon, authenticated
  USING (
    EXISTS (
      SELECT 1 FROM cafepulse.cafes c
      WHERE c.id = cafe_id AND c.is_active = true
    )
  );

DROP POLICY IF EXISTS public_read_reviews ON cafepulse.reviews;
CREATE POLICY public_read_reviews ON cafepulse.reviews
  FOR SELECT TO anon, authenticated
  USING (
    EXISTS (
      SELECT 1 FROM cafepulse.cafes c
      WHERE c.id = cafe_id AND c.is_active = true
    )
  );

DROP POLICY IF EXISTS public_read_menu_items ON cafepulse.menu_items;
CREATE POLICY public_read_menu_items ON cafepulse.menu_items
  FOR SELECT TO anon, authenticated
  USING (
    is_available = true
    AND EXISTS (
      SELECT 1 FROM cafepulse.cafes c
      WHERE c.id = cafe_id AND c.is_active = true
    )
  );

DROP POLICY IF EXISTS deny_client_users ON cafepulse.users;
CREATE POLICY deny_client_users ON cafepulse.users
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

DROP POLICY IF EXISTS deny_client_preorders ON cafepulse.preorders;
CREATE POLICY deny_client_preorders ON cafepulse.preorders
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

DROP POLICY IF EXISTS deny_client_order_items ON cafepulse.order_items;
CREATE POLICY deny_client_order_items ON cafepulse.order_items
  FOR ALL TO anon, authenticated
  USING (false) WITH CHECK (false);

COMMIT;
