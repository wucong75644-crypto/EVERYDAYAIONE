-- Monthly bounds must match the existing Asia/Shanghai timestamptz partitions.
-- The release executor wraps this file in the migration ledger transaction.
SET LOCAL ROLE everydayai;

-- Use a distinct RPC for automatic coverage. Older maintain_* implementations
-- also DROP historical partitions and must never be scheduled by the worker.
CREATE OR REPLACE FUNCTION public.ensure_tool_audit_partitions()
RETURNS void LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public
SET timezone = 'Asia/Shanghai'
SET datestyle = 'ISO, YMD'
SET lock_timeout = '3s'
AS $$
DECLARE
    parent_oid CONSTANT regclass := 'public.tool_audit_log'::regclass;
    parent_owner oid;
    month_start timestamptz := date_trunc('month', statement_timestamp());
    lo timestamptz;
    hi timestamptz;
    child_name text;
    child_oid regclass;
    expected_bound text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('everydayai:tool_audit_log:partitions', 0));
    SELECT relowner INTO STRICT parent_owner FROM pg_class WHERE oid = parent_oid;
    IF parent_owner <> current_user::regrole::oid THEN
        RAISE EXCEPTION 'TOOL_AUDIT_PARENT_OWNER_INVALID';
    END IF;

    -- The default is a safety net during prolonged worker downtime. Never
    -- accept an unrelated relation just because it has the expected name.
    IF to_regclass('public.tool_audit_log_default') IS NULL THEN
        CREATE TABLE public.tool_audit_log_default PARTITION OF public.tool_audit_log DEFAULT;
        REVOKE ALL ON public.tool_audit_log_default FROM PUBLIC;
        ALTER TABLE public.tool_audit_log_default ENABLE ROW LEVEL SECURITY;
        ALTER TABLE public.tool_audit_log_default FORCE ROW LEVEL SECURITY;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_partitioned_table p JOIN pg_class c ON c.oid = p.partdefid
        WHERE p.partrelid = parent_oid AND c.oid = 'public.tool_audit_log_default'::regclass
          AND c.relowner = parent_owner AND c.relkind = 'r'
          AND c.relrowsecurity AND c.relforcerowsecurity
    ) THEN
        RAISE EXCEPTION 'TOOL_AUDIT_DEFAULT_INVALID';
    END IF;

    -- Cover the preceding month for late receipts, today and two months ahead.
    FOR offset_month IN -1..2 LOOP
        lo := month_start + make_interval(months => offset_month);
        hi := lo + interval '1 month';
        child_name := 'tool_audit_log_' || to_char(lo, 'YYYY_MM');
        child_oid := to_regclass(format('public.%I', child_name));
        expected_bound := format('FOR VALUES FROM (%L) TO (%L)', lo, hi);
        IF child_oid IS NOT NULL THEN
            IF NOT EXISTS (
                SELECT FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = parent_oid AND c.oid = child_oid
                  AND c.relowner = parent_owner AND c.relkind = 'r'
                  AND pg_get_expr(c.relpartbound, c.oid) = expected_bound
            ) THEN
                RAISE EXCEPTION 'TOOL_AUDIT_PARTITION_INVALID: %', child_name;
            END IF;
            CONTINUE;
        END IF;

        -- Block new routes only during repair. Move matching fallback rows
        -- atomically with ATTACH; on failure the original records stay intact.
        LOCK TABLE ONLY public.tool_audit_log IN ACCESS EXCLUSIVE MODE;
        LOCK TABLE public.tool_audit_log_default IN ACCESS EXCLUSIVE MODE;
        EXECUTE format('CREATE TABLE public.%I (LIKE public.tool_audit_log INCLUDING DEFAULTS INCLUDING CONSTRAINTS)', child_name);
        EXECUTE format('REVOKE ALL ON public.%I FROM PUBLIC', child_name);
        -- Direct reads of children must not bypass the parent's RLS. This
        -- range-limited policy exists only under the exclusive lock, in this
        -- transaction. Neither success nor rollback leaves it installed.
        EXECUTE format(
            'CREATE POLICY audit_partition_move ON public.tool_audit_log_default
             TO everydayai USING (created_at >= %L AND created_at < %L) WITH CHECK (false)', lo, hi
        );
        EXECUTE format(
            'WITH moved AS (
                DELETE FROM public.tool_audit_log_default
                WHERE created_at >= $1 AND created_at < $2 RETURNING *
             ) INSERT INTO public.%I SELECT * FROM moved', child_name
        ) USING lo, hi;
        DROP POLICY audit_partition_move ON public.tool_audit_log_default;
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', child_name);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', child_name);
        EXECUTE format('ALTER TABLE public.tool_audit_log ATTACH PARTITION public.%I %s', child_name, expected_bound);
    END LOOP;
END
$$;
REVOKE ALL ON FUNCTION public.ensure_tool_audit_partitions() FROM PUBLIC;

-- Preserve the historical no-argument entry point without turning a repair
-- into an implicit purge of retained data.
CREATE OR REPLACE FUNCTION public.maintain_tool_audit_partitions()
RETURNS void LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog, public
AS $$ SELECT public.ensure_tool_audit_partitions() $$;
REVOKE ALL ON FUNCTION public.maintain_tool_audit_partitions() FROM PUBLIC;

SELECT public.ensure_tool_audit_partitions();
RESET ROLE;
