-- Migration 007: Dynamic per-channel and per-server Tier-3 endpoint URLs (additive, nullable)
-- Safe to re-run; preserves positional INSERT compatibility and existing rows.

ALTER TABLE model_selection
    ADD COLUMN IF NOT EXISTS endpoint_url TEXT;

ALTER TABLE guild_configs
    ADD COLUMN IF NOT EXISTS default_endpoint_url TEXT;
