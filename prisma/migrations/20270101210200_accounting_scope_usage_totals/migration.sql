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
--    IDs: without a start time, the two projectors use different times. The
--    rollups give the number of facts, and the count of the legacy rows stops
--    when it is larger than that number. Select the method by these numbers:
--    - Very few legacy rows: one lookup for each of them. A native charge adds
--      no legacy row, so later native traffic does not make this read slow.
--    - Not more legacy rows than facts: one hash join.
--    - More legacy rows than facts: one lookup for each fact. This does not read
--      the legacy rows, so a long legacy history does not make this read slow.
--    Lookups in the order of the event IDs use each index page one time. That
--    is faster than lookups in the order of the charges.
--
-- ORDER BY with enable_sort=off makes the planner read the index that starts
-- with the scope column. Statistics alone can make it select the global time
-- index, and then one busy tenant makes the read of all other scopes slow. A
-- lookup by event ID uses ORDER BY in the same way to get the primary key.
-- "= ANY(ARRAY[...])" keeps the order column. With "=", each index has that order.
-- With enable_nestloop=off, only a LATERAL join uses a nested loop.
CREATE FUNCTION deltallm_accounting_scope_usage(
    p_scope_type TEXT,p_scope_ids TEXT[],p_period_starts TIMESTAMPTZ[],
    p_period_ends TIMESTAMPTZ[],p_legacy_current BOOLEAN[]
) RETURNS TABLE(scope_id TEXT,spend NUMERIC)
LANGUAGE plpgsql STABLE
SET jit=off SET enable_seqscan=off SET enable_sort=off SET enable_nestloop=off SET timezone='UTC' AS $$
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
            SELECT sum(r.spend_exact) AS spend,sum(r.request_count)::bigint AS facts FROM (
                SELECT r.spend_exact,r.request_count FROM deltallm_accounting_usage_rollups_v2 r
                WHERE r.%1$I=ANY(ARRAY[wanted.scope_id]) AND r.bucket_kind=wanted.bucket_kind
                  AND r.bucket_start>=wanted.first_bucket
                  AND r.bucket_start<wanted.bucket_limit
                ORDER BY r.%1$I
            ) r
        ) complete
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend,count(*) AS facts FROM (
                SELECT f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                WHERE wanted.starts_at<wanted.first_bucket
                  AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                  AND f.start_time>=wanted.starts_at AND f.start_time<wanted.first_bucket
                ORDER BY f.%1$I
            ) f
        ) first_day
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend,count(*) AS facts FROM (
                SELECT f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                WHERE wanted.ends_at<wanted.bucket_limit
                  AND f.%1$I=ANY(ARRAY[wanted.scope_id])
                  AND f.start_time>=wanted.ends_at AND f.start_time<wanted.bucket_limit
                ORDER BY f.%1$I
            ) f
        ) after_end
        CROSS JOIN LATERAL (
            SELECT total.spend,total.facts,
                wanted.legacy_current AND $5 IS NOT NULL AND total.spend<>0 AS can_have_copies
            FROM (SELECT COALESCE(complete.spend,0)+COALESCE(first_day.spend,0)
                    -COALESCE(after_end.spend,0) AS spend,
                COALESCE(complete.facts,0)+first_day.facts-after_end.facts AS facts) total
        ) native
        CROSS JOIN LATERAL (
            SELECT CASE WHEN count(*)<=native.facts/8 THEN 'legacy lookups'
                WHEN count(*)<=native.facts THEN 'hash' ELSE 'fact lookups' END AS method
            FROM (
                SELECT 1 FROM deltallm_spendlog_events l
                WHERE native.can_have_copies AND l.%1$I=ANY(ARRAY[wanted.scope_id])
                ORDER BY l.%1$I LIMIT native.facts+1
            ) l
        ) match
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM (
                SELECT f.spend_exact FROM (
                    SELECT l.id FROM (
                        SELECT l.id FROM deltallm_spendlog_events l
                        WHERE native.can_have_copies AND match.method='legacy lookups'
                          AND l.%1$I=ANY(ARRAY[wanted.scope_id])
                        ORDER BY l.%1$I
                    ) l ORDER BY l.id COLLATE "C"
                ) l
                CROSS JOIN LATERAL (
                    SELECT f.* FROM deltallm_accounting_usage_facts_v2 f
                    WHERE f.event_id=ANY(ARRAY[l.id]) ORDER BY f.event_id
                ) f
                WHERE f.%1$I=wanted.scope_id AND f.protocol_generation=ANY($5)
                  AND f.start_time>=COALESCE(wanted.starts_at,'-infinity')
                  AND f.start_time<COALESCE(wanted.ends_at,'infinity')
                UNION ALL
                SELECT f.spend_exact FROM (
                    SELECT f.event_id,f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                    WHERE native.can_have_copies AND match.method='hash'
                      AND f.%1$I=ANY(ARRAY[wanted.scope_id]) AND f.protocol_generation=ANY($5)
                      AND f.start_time>=COALESCE(wanted.starts_at,'-infinity')
                      AND f.start_time<COALESCE(wanted.ends_at,'infinity')
                    ORDER BY f.%1$I
                ) f
                JOIN (
                    SELECT l.id FROM deltallm_spendlog_events l
                    WHERE native.can_have_copies AND match.method='hash'
                      AND l.%1$I=ANY(ARRAY[wanted.scope_id])
                    ORDER BY l.%1$I
                ) l ON l.id=f.event_id
                UNION ALL
                SELECT f.spend_exact FROM (
                    SELECT f.event_id,f.spend_exact FROM (
                        SELECT f.event_id,f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                        WHERE native.can_have_copies AND match.method='fact lookups'
                          AND f.%1$I=ANY(ARRAY[wanted.scope_id]) AND f.protocol_generation=ANY($5)
                          AND f.start_time>=COALESCE(wanted.starts_at,'-infinity')
                          AND f.start_time<COALESCE(wanted.ends_at,'infinity')
                        ORDER BY f.%1$I
                    ) f ORDER BY f.event_id COLLATE "C"
                ) f
                CROSS JOIN LATERAL (
                    SELECT 1 FROM deltallm_spendlog_events l
                    WHERE l.id=ANY(ARRAY[f.event_id]) ORDER BY l.id
                ) l
            ) f
        ) copied
    $query$,scope_column)
    USING p_scope_ids,p_period_starts,p_period_ends,p_legacy_current,copied_generations;
END;
$$;
