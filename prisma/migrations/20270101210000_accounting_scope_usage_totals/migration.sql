-- Read the usage total of a busy key, user, team or organization from rollups.
-- Before this change, each balance read added up every usage fact of the scope.
-- The cost increased with each request, until the read passed its time limit.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '5min';

-- Organizations, teams and owners already have this index. The build blocks
-- rollup writes, not inference. The reporting worker retries its page.
-- Rollup updates do not change these columns, so they can stay heap-only.
CREATE INDEX "deltallm_usage_rollups_v2_key_bucket_idx"
  ON "deltallm_accounting_usage_rollups_v2" ("api_key", "bucket_kind", "bucket_start");
CREATE INDEX "deltallm_usage_rollups_v2_user_bucket_idx"
  ON "deltallm_accounting_usage_rollups_v2" ("user_id", "bucket_kind", "bucket_start");

-- A total has three parts, and one statement reads them from one snapshot:
-- 1. Rollups hold all months of a lifetime, or all complete UTC days of a period.
-- 2. Facts hold only the first, partial day of a period.
-- 3. A current legacy balance already contains some projected charges. Subtract
--    them. The scan starts at the first fact of the scope, because an older
--    legacy row cannot have a fact. Each remaining row does one key probe.
-- The planner cannot estimate the bounds of each scope. Without these settings
-- it can select a full scan or compile the plan, which takes longer than the read.
CREATE FUNCTION deltallm_accounting_scope_usage(
    p_scope_type TEXT,p_scope_ids TEXT[],p_period_starts TIMESTAMPTZ[],p_legacy_current BOOLEAN[]
) RETURNS TABLE(scope_id TEXT,spend NUMERIC)
LANGUAGE plpgsql STABLE
SET jit=off SET enable_seqscan=off SET timezone='UTC' AS $$
DECLARE
    scope_column TEXT := CASE p_scope_type
        WHEN 'api_key' THEN 'api_key' WHEN 'user' THEN 'user_id'
        WHEN 'team' THEN 'team_id' WHEN 'organization' THEN 'organization_id' END;
BEGIN
    IF scope_column IS NULL OR COALESCE(cardinality(p_scope_ids),0) NOT BETWEEN 1 AND 500
       OR cardinality(p_period_starts) IS DISTINCT FROM cardinality(p_scope_ids)
       OR cardinality(p_legacy_current) IS DISTINCT FROM cardinality(p_scope_ids) THEN
        RAISE EXCEPTION 'accounting_scope_usage_page' USING ERRCODE='P0001';
    END IF;
    RETURN QUERY EXECUTE format($query$
        SELECT wanted.scope_id,COALESCE(complete.spend,0)+COALESCE(partial.spend,0)
            -COALESCE(retained.spend,0)
        FROM (
            SELECT item.scope_id,item.period_start,item.legacy_current,
                CASE WHEN item.period_start IS NULL THEN 'month' ELSE 'day' END AS bucket_kind,
                CASE WHEN item.period_start IS NULL THEN '-infinity'::timestamptz
                     WHEN item.period_start=date_trunc('day',item.period_start)
                     THEN item.period_start
                     ELSE date_trunc('day',item.period_start)+interval '1 day' END AS first_bucket
            FROM unnest($1,$2,$3) item(scope_id,period_start,legacy_current)
        ) wanted
        CROSS JOIN LATERAL (
            SELECT sum(r.spend_exact) AS spend FROM deltallm_accounting_usage_rollups_v2 r
            WHERE r.%1$I=wanted.scope_id AND r.bucket_kind=wanted.bucket_kind
              AND r.bucket_start>=wanted.first_bucket
        ) complete
        CROSS JOIN LATERAL (
            SELECT sum(f.spend_exact) AS spend FROM deltallm_accounting_usage_facts_v2 f
            WHERE f.%1$I=wanted.scope_id AND f.start_time>=wanted.period_start
              AND f.start_time<wanted.first_bucket
        ) partial
        CROSS JOIN LATERAL (
            SELECT sum(fact.spend_exact) AS spend
            FROM deltallm_spendlog_events legacy
            CROSS JOIN LATERAL (
                SELECT f.spend_exact FROM deltallm_accounting_usage_facts_v2 f
                WHERE f.event_id=legacy.id AND f.%1$I=wanted.scope_id
                  AND (wanted.period_start IS NULL OR f.start_time>=wanted.period_start)
                OFFSET 0
            ) fact
            WHERE wanted.legacy_current AND legacy.%1$I=wanted.scope_id
              -- Legacy times are UTC values without a time zone. One day covers
              -- an old event that was projected without its start time.
              AND legacy.start_time>=(
                  SELECT (min(f.start_time) AT TIME ZONE 'UTC')-interval '1 day'
                  FROM deltallm_accounting_usage_facts_v2 f WHERE f.%1$I=wanted.scope_id
              )
              AND COALESCE(legacy.spend_exact,legacy.spend::numeric)<>0
        ) retained
    $query$,scope_column) USING p_scope_ids,p_period_starts,p_legacy_current;
END;
$$;

COMMIT;
