-- Read the usage total of a busy key, user, team or organization from rollups.
-- Before this change, each balance read added up every usage fact of the scope.
-- The cost increased with each request, until the read passed its time limit.
--
-- One statement reads all parts from one snapshot:
-- 1. Rollups hold all months of a lifetime, or the UTC days of a period. The
--    first day starts at or after the period start. The last day contains the
--    period end.
-- 2. Add the facts of the first, partial day.
-- 3. Subtract the facts from the period end to the end of that last day. In a
--    current period this part is almost empty.
-- 4. A current legacy balance already contains the charges that the
--    compatibility projector copied. Subtract those facts. Only a generation
--    that both projectors processed can have such facts. Compare only event
--    IDs: without a start time, the two projectors use different times. Start
--    from the smaller set: the facts of the period, or the legacy rows of the
--    scope. A native charge adds no legacy row. Thus later native traffic, or a
--    long legacy history, does not make this part slow on its own. To find the
--    smaller set, count both sets to the same limit, and increase the limit
--    until one count is complete. The larger set thus adds only a small part to
--    the work. If no count is complete, start from the facts. That read skips
--    the facts of later generations without a lookup.
--
-- ORDER BY with enable_sort=off makes the planner read the index that starts
-- with the scope column. Statistics alone can make it select the global time
-- index, and then one busy tenant makes the read of all other scopes slow. A
-- lookup by event ID uses ORDER BY in the same way to get the primary key.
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
    copied_generations BIGINT[];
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
    SELECT array_agg(DISTINCT c.generation) INTO copied_generations
    FROM deltallm_accounting_projection_checkpoints c
    WHERE c.projection_name='legacy-spend-audit-v1' AND c.protocol_name='primary'
      AND EXISTS (
          SELECT 1 FROM deltallm_accounting_projection_checkpoints native
          WHERE native.projection_name='accounting-read-model-v2'
            AND native.protocol_name=c.protocol_name AND native.generation=c.generation
      );
    RETURN QUERY EXECUTE format($query$
        SELECT wanted.scope_id,native.spend-COALESCE(copied.spend,0)
        FROM (
            SELECT item.*,
                CASE WHEN item.starts_at IS NULL THEN 'month' ELSE 'day' END AS bucket_kind,
                COALESCE(date_trunc('day',item.starts_at+interval '1 day'
                    -interval '1 microsecond'),'-infinity') AS first_bucket,
                COALESCE(date_trunc('day',item.ends_at+interval '1 day'
                    -interval '1 microsecond'),'infinity') AS bucket_limit
            FROM unnest($1,$2,$3,$4) item(scope_id,starts_at,ends_at,legacy_current)
        ) wanted
        CROSS JOIN LATERAL (
            SELECT sum(r.spend_exact) AS spend FROM (
                SELECT r.spend_exact FROM deltallm_accounting_usage_rollups_v2 r
                WHERE r.%1$I=ANY(ARRAY[wanted.scope_id]) AND r.bucket_kind=wanted.bucket_kind
                  AND r.bucket_start>=wanted.first_bucket
                  AND r.bucket_start<wanted.bucket_limit
                ORDER BY r.%1$I
            ) r
        ) complete
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM (
                SELECT f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                WHERE wanted.starts_at<wanted.first_bucket
                  AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                  AND f.start_time>=wanted.starts_at AND f.start_time<wanted.first_bucket
                ORDER BY f.%1$I
            ) f
        ) first_day
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM (
                SELECT f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                WHERE wanted.ends_at<wanted.bucket_limit
                  AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                  AND f.start_time>=wanted.ends_at AND f.start_time<wanted.bucket_limit
                ORDER BY f.%1$I
            ) f
        ) after_end
        CROSS JOIN LATERAL (
            SELECT total.spend,
                wanted.legacy_current AND $5 IS NOT NULL AND total.spend<>0 AS can_have_copies
            FROM (SELECT COALESCE(complete.spend,0)+COALESCE(first_day.spend,0)
                -COALESCE(after_end.spend,0) AS spend) total
        ) native
        LEFT JOIN LATERAL (
            -- No row means that no count is complete. The facts are then the start.
            SELECT legacy.count<facts.count AS from_legacy
            FROM (VALUES (500),(2000),(8000),(32000),(128000),(512000)) step(size)
            CROSS JOIN LATERAL (
                SELECT count(*) AS count FROM (
                    SELECT 1 FROM deltallm_accounting_usage_facts_v2 f
                    WHERE native.can_have_copies AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                      AND f.start_time>=COALESCE(wanted.starts_at,'-infinity')
                      AND f.start_time<COALESCE(wanted.ends_at,'infinity')
                    ORDER BY f.%1$I LIMIT step.size
                ) f
            ) facts
            CROSS JOIN LATERAL (
                SELECT count(*) AS count FROM (
                    SELECT 1 FROM deltallm_spendlog_events l
                    WHERE facts.count>0 AND l.%1$I=ANY(ARRAY[wanted.scope_id])
                    ORDER BY l.%1$I LIMIT LEAST(step.size,facts.count+1)
                ) l
            ) legacy
            WHERE legacy.count<step.size OR facts.count<step.size
            LIMIT 1
        ) smaller ON TRUE
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM (
                SELECT f.spend_exact,f.protocol_generation FROM (
                    SELECT f.event_id,f.spend_exact,f.protocol_generation
                    FROM deltallm_accounting_usage_facts_v2 f
                    WHERE native.can_have_copies AND smaller.from_legacy IS NOT TRUE
                      AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                      AND f.start_time>=COALESCE(wanted.starts_at,'-infinity')
                      AND f.start_time<COALESCE(wanted.ends_at,'infinity')
                    ORDER BY f.%1$I
                ) f
                CROSS JOIN LATERAL (
                    SELECT 1 FROM deltallm_spendlog_events l
                    WHERE l.id=ANY(ARRAY[f.event_id]) ORDER BY l.id
                ) l
                UNION ALL
                SELECT f.spend_exact,f.protocol_generation FROM (
                    SELECT l.id FROM deltallm_spendlog_events l
                    WHERE smaller.from_legacy AND l.%1$I=ANY(ARRAY[wanted.scope_id])
                    ORDER BY l.%1$I
                ) l
                CROSS JOIN LATERAL (
                    SELECT f.* FROM deltallm_accounting_usage_facts_v2 f
                    WHERE f.event_id=ANY(ARRAY[l.id]) ORDER BY f.event_id
                ) f
                WHERE f.%1$I=wanted.scope_id
                  AND f.start_time>=COALESCE(wanted.starts_at,'-infinity')
                  AND f.start_time<COALESCE(wanted.ends_at,'infinity')
            ) f
            WHERE f.protocol_generation=ANY($5)
        ) copied
    $query$,scope_column)
    USING p_scope_ids,p_period_starts,p_period_ends,p_legacy_current,copied_generations;
END;
$$;
