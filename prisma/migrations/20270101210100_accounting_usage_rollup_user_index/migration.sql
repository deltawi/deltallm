-- A concurrent build does not block the reporting worker. It must be the only
-- statement in its migration. docs/deployment/accounting-v2.md has the recovery steps.
CREATE INDEX CONCURRENTLY IF NOT EXISTS "deltallm_usage_rollups_v2_user_bucket_idx"
  ON "deltallm_accounting_usage_rollups_v2" ("user_id", "bucket_kind", "bucket_start");
