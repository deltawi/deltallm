-- Read the usage total of a busy key, user, team or organization from rollups.
-- Before this change, each balance read added up every usage fact of the scope.
-- The cost increased with each request, until the read passed its time limit.
--
-- One statement reads one snapshot:
-- 1. Rollups hold all months of a lifetime, or the UTC days of a period. The
--    first day starts at or after the period start. The last day contains the
--    period end.
-- 2. Add the facts of the first, partial day.
-- 3. Subtract the facts from the period end to the end of that last day. In a
--    current period this part is almost empty.
--
-- A current legacy balance already contains the charges that the compatibility
-- projector copied to the legacy log. Only a generation that both projectors
-- processed can have such charges, and the guide does not permit that operation.
-- Rollups do not show which charges have a copy. Thus the spend is null for a
-- scope that can have copies, and the caller must read its facts.
--
-- ORDER BY with enable_sort=off makes the planner read the index that starts
-- with the scope column. Statistics alone can make it select the global time
-- index, and then one busy tenant makes the read of all other scopes slow.
-- "= ANY(ARRAY[...])" keeps the order column. With "=", each index has that order.
CREATE FUNCTION deltallm_accounting_scope_usage(
    p_scope_type TEXT,p_scope_ids TEXT[],p_period_starts TIMESTAMPTZ[],
    p_period_ends TIMESTAMPTZ[],p_legacy_current BOOLEAN[]
) RETURNS TABLE(scope_id TEXT,spend NUMERIC)
LANGUAGE plpgsql STABLE
SET jit=off SET enable_seqscan=off SET enable_sort=off SET timezone='UTC' AS $$
DECLARE
    scope_column TEXT := CASE p_scope_type
        WHEN 'api_key' THEN 'api_key' WHEN 'user' THEN 'user_id'
        WHEN 'team' THEN 'team_id' WHEN 'organization' THEN 'organization_id' END;
    copies_possible BOOLEAN;
BEGIN
    IF scope_column IS NULL OR COALESCE(cardinality(p_scope_ids),0) NOT BETWEEN 1 AND 500
       OR cardinality(p_period_starts) IS DISTINCT FROM cardinality(p_scope_ids)
       OR cardinality(p_period_ends) IS DISTINCT FROM cardinality(p_scope_ids)
       OR cardinality(p_legacy_current) IS DISTINCT FROM cardinality(p_scope_ids)
       OR EXISTS (
           SELECT 1 FROM unnest(p_period_starts,p_period_ends) period(starts_at,ends_at)
           WHERE (starts_at IS NULL)<>(ends_at IS NULL) OR starts_at>=ends_at
       ) THEN
        RAISE EXCEPTION 'accounting_scope_usage_page' USING ERRCODE='P0001';
    END IF;
    copies_possible := EXISTS (
        SELECT 1 FROM deltallm_accounting_projection_checkpoints c
        JOIN deltallm_accounting_projection_checkpoints native
          ON native.protocol_name=c.protocol_name AND native.generation=c.generation
        WHERE c.projection_name='legacy-spend-audit-v1' AND c.protocol_name='primary'
          AND native.projection_name='accounting-read-model-v2'
    );
    RETURN QUERY EXECUTE format($query$
        SELECT wanted.scope_id,CASE WHEN NOT wanted.has_copies
            THEN complete.spend+first_day.spend-after_end.spend END
        FROM (
            SELECT item.*,legacy.found AS has_copies,
                CASE WHEN item.starts_at IS NULL THEN 'month' ELSE 'day' END AS bucket_kind,
                COALESCE(date_trunc('day',item.starts_at+interval '1 day'
                    -interval '1 microsecond'),'-infinity') AS first_bucket,
                COALESCE(date_trunc('day',item.ends_at+interval '1 day'
                    -interval '1 microsecond'),'infinity') AS bucket_limit
            FROM unnest($1,$2,$3,$4) item(scope_id,starts_at,ends_at,legacy_current)
            CROSS JOIN LATERAL (
                SELECT count(*)>0 AS found FROM (
                    SELECT 1 FROM deltallm_spendlog_events l
                    WHERE $5 AND item.legacy_current AND l.%1$I=ANY(ARRAY[item.scope_id])
                    ORDER BY l.%1$I LIMIT 1
                ) l
            ) legacy
        ) wanted
        CROSS JOIN LATERAL (
            SELECT COALESCE(sum(r.spend_exact),0) AS spend FROM (
                SELECT r.spend_exact FROM deltallm_accounting_usage_rollups_v2 r
                WHERE NOT wanted.has_copies
                  AND r.%1$I=ANY(ARRAY[wanted.scope_id]) AND r.bucket_kind=wanted.bucket_kind
                  AND r.bucket_start>=wanted.first_bucket
                  AND r.bucket_start<wanted.bucket_limit
                ORDER BY r.%1$I
            ) r
        ) complete
        CROSS JOIN LATERAL (
            SELECT COALESCE(sum(f.spend_exact),0) AS spend FROM (
                SELECT f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                WHERE NOT wanted.has_copies AND wanted.starts_at<wanted.first_bucket
                  AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                  AND f.start_time>=wanted.starts_at
                  AND f.start_time<LEAST(wanted.first_bucket,wanted.ends_at)
                ORDER BY f.%1$I
            ) f
        ) first_day
        CROSS JOIN LATERAL (
            SELECT COALESCE(sum(f.spend_exact),0) AS spend FROM (
                SELECT f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                WHERE NOT wanted.has_copies AND wanted.ends_at<wanted.bucket_limit
                  AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                  AND f.start_time>=GREATEST(wanted.ends_at,wanted.first_bucket)
                  AND f.start_time<wanted.bucket_limit
                ORDER BY f.%1$I
            ) f
        ) after_end
    $query$,scope_column)
    USING p_scope_ids,p_period_starts,p_period_ends,p_legacy_current,copies_possible;
END;
$$;
