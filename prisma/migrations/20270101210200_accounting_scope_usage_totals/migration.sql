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
--    compatibility projector copied. Subtract those facts by their event ID.
--    The projector cannot write without a checkpoint for its generation. Thus
--    a database that always used native accounting does no work here.
--
-- Each row comparison starts with the scope column. Only the index of that
-- scope can serve it, so a scope never reads the rows of another tenant.
-- Statistics alone can make the planner select the global time index.
CREATE FUNCTION deltallm_accounting_scope_usage(
    p_scope_type TEXT,p_scope_ids TEXT[],p_period_starts TIMESTAMPTZ[],
    p_period_ends TIMESTAMPTZ[],p_legacy_current BOOLEAN[]
) RETURNS TABLE(scope_id TEXT,spend NUMERIC)
LANGUAGE plpgsql STABLE
SET jit=off SET enable_seqscan=off SET timezone='UTC' AS $$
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
    SELECT COALESCE(array_agg(DISTINCT c.generation),'{}') INTO copied_generations
    FROM deltallm_accounting_projection_checkpoints c
    WHERE c.projection_name='legacy-spend-audit-v1' AND c.protocol_name='primary';
    RETURN QUERY EXECUTE format($query$
        SELECT wanted.scope_id,COALESCE(complete.spend,0)+COALESCE(first_day.spend,0)
            -COALESCE(after_end.spend,0)-COALESCE(copied.spend,0)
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
            SELECT sum(r.spend_exact) AS spend FROM deltallm_accounting_usage_rollups_v2 r
            WHERE (r.%1$I,r.bucket_kind,r.bucket_start)
                    >=(wanted.scope_id,wanted.bucket_kind,wanted.first_bucket)
              AND (r.%1$I,r.bucket_kind,r.bucket_start)
                    <(wanted.scope_id,wanted.bucket_kind,wanted.bucket_limit)
        ) complete
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM deltallm_accounting_usage_facts_v2 f
            WHERE (f.%1$I,f.start_time)>=(wanted.scope_id,wanted.starts_at)
              AND (f.%1$I,f.start_time)<(wanted.scope_id,wanted.first_bucket)
        ) first_day
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM deltallm_accounting_usage_facts_v2 f
            WHERE (f.%1$I,f.start_time)>=(wanted.scope_id,wanted.ends_at)
              AND (f.%1$I,f.start_time)<(wanted.scope_id,wanted.bucket_limit)
        ) after_end
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM deltallm_accounting_usage_facts_v2 f
            CROSS JOIN LATERAL (
                SELECT 1 FROM deltallm_spendlog_events legacy
                WHERE legacy.id=f.event_id OFFSET 0
            ) legacy
            WHERE wanted.legacy_current AND cardinality($5)>0
              AND f.protocol_generation=ANY($5)
              AND (f.%1$I,f.start_time)
                    >=(wanted.scope_id,COALESCE(wanted.starts_at,'-infinity'))
              AND (f.%1$I,f.start_time)
                    <(wanted.scope_id,COALESCE(wanted.ends_at,'infinity'))
        ) copied
    $query$,scope_column)
    USING p_scope_ids,p_period_starts,p_period_ends,p_legacy_current,copied_generations;
END;
$$;
