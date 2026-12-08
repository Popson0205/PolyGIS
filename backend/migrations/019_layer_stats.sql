-- Feature count and extent of a large (imported) layer, computed once when it is loaded.
-- Counting and measuring every feature on every project open does not scale to millions of rows.
ALTER TABLE layers ADD COLUMN IF NOT EXISTS stats jsonb;
