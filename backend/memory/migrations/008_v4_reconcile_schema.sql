-- Idempotent reconciliation migration aligning upgraded v3/v4 databases with schema.sql.
-- Safe to run repeatedly on minimal migration test schemas (guards optional v3 tables).

-- 1. Consistent timestamps on core config and telemetry tables
ALTER TABLE guild_configs    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE channel_profiles ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE model_selection  ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE request_logs     ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- 2. Reconcile scheduled_reminders in-flight lock + stale-lease timestamp
DO $$
BEGIN
    IF to_regclass('public.scheduled_reminders') IS NOT NULL THEN
        ALTER TABLE scheduled_reminders ADD COLUMN IF NOT EXISTS delivering BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE scheduled_reminders ADD COLUMN IF NOT EXISTS delivering_at TIMESTAMPTZ;
        CREATE INDEX IF NOT EXISTS idx_scheduled_reminders_pending
            ON scheduled_reminders(delivered, delivering, remind_at);
    END IF;
END;
$$;

-- 3. Atomic memory access counter (restricted to service_role)
DO $$
BEGIN
    IF to_regclass('public.user_memories') IS NOT NULL THEN
        CREATE OR REPLACE FUNCTION increment_memory_access(p_memory_id UUID)
        RETURNS void
        LANGUAGE sql
        SET search_path = public
        AS $fn$
            UPDATE user_memories
               SET access_count     = access_count + 1,
                   last_accessed_at = NOW()
             WHERE memory_id = p_memory_id;
        $fn$;
        REVOKE ALL ON FUNCTION increment_memory_access(UUID) FROM PUBLIC, anon, authenticated;
        GRANT EXECUTE ON FUNCTION increment_memory_access(UUID) TO service_role;
    END IF;
END;
$$;

-- 4. Explicit pending_actions service-role RLS policy + cleanup index
DO $$
BEGIN
    IF to_regclass('public.pending_actions') IS NOT NULL THEN
        ALTER TABLE pending_actions ENABLE ROW LEVEL SECURITY;
        IF NOT EXISTS (
            SELECT 1 FROM pg_policies
             WHERE schemaname = 'public'
               AND tablename = 'pending_actions'
               AND policyname = 'pending_actions_service_role_all'
        ) THEN
            CREATE POLICY pending_actions_service_role_all
                ON pending_actions
                FOR ALL
                TO service_role
                USING (true)
                WITH CHECK (true);
        END IF;
        CREATE INDEX IF NOT EXISTS idx_pending_actions_status_expires
            ON pending_actions(status, expires_at);
    END IF;
END;
$$;

-- 5. Missing composite performance indexes
DO $$
BEGIN
    IF to_regclass('public.user_stats') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS idx_user_stats_guild_xp ON user_stats(guild_id, xp DESC);
    END IF;
    IF to_regclass('public.request_logs') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS idx_request_logs_created_at ON request_logs(created_at DESC);
    END IF;
    IF to_regclass('public.moderation_log') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS idx_moderation_log_guild_created ON moderation_log(guild_id, created_at DESC);
    END IF;
END;
$$;
