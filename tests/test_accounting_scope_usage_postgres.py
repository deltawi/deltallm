"""Usage totals come from rollups, and one stuck budget does not hide other keys."""

import os
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from prisma import Prisma
from prisma.errors import RawQueryError

from src.api.admin.auth_scope import AuthScope
from src.api.admin.endpoints import keys as keys_endpoints
from src.billing.accounting.accounting_protocol import AccountingScope
from src.db.accounting.accounting_budget_reads import AccountingBudgetReadRepository
from tests.test_accounting_budget_period_postgres import cleanup, expire_policy
from tests.test_accounting_budget_policy_history_postgres import owners
from tests.test_accounting_protocol_postgres import accounting_db as _accounting_db
from tests.test_accounting_recovery_postgres import recovery
from tests.test_accounting_local_leases_postgres import deadline

pytestmark = pytest.mark.postgres
accounting_db = _accounting_db

_COLUMNS = {
    "api_key": "api_key",
    "user": "user_id",
    "team": "team_id",
    "organization": "organization_id",
}


async def _usage(db, scope, ids, starts, current):
    rows = await db.query_raw(
        "SELECT scope_id,spend::text AS spend FROM deltallm_accounting_scope_usage("
        "$1,$2::text[],array_replace($3::text[],'',NULL)::timestamptz[],$4::boolean[])",
        scope,
        ids,
        [start or "" for start in starts],
        current,
    )
    return {row["scope_id"]: Decimal(row["spend"]) for row in rows}


async def _seed_usage(db, tag):
    """Add facts for 70 days, their rollups, and legacy rows for some of them."""

    await db.execute_raw(
        "INSERT INTO deltallm_accounting_usage_facts_v2(event_id,accounting_sequence,"
        "protocol_generation,source_sha256,operation_id,request_id,call_type,api_key,user_id,"
        "team_id,organization_id,model,spend,spend_exact,start_time,end_time,source_occurred_at) "
        "SELECT $1||':'||i,(SELECT COALESCE(max(accounting_sequence),0) "
        "FROM deltallm_accounting_usage_facts_v2)+i,1,sha256(i::text::bytea),$1||i,$1||i,"
        "'completion','key:'||$1,'user:'||$1,'team:'||$1,'org:'||$1,'model-'||(i%3),i*0.000001,"
        "i*0.000001,at,at,at FROM (SELECT i,TIMESTAMPTZ '2026-03-11 17:20:00+00'"
        "-i*interval '3 hours 7 minutes' AS at FROM generate_series(1,540) i) source",
        tag,
    )
    await db.execute_raw(
        "INSERT INTO deltallm_accounting_usage_rollups_v2(bucket_kind,bucket_start,organization_id,"
        "team_id,user_id,api_key,model,rollup_shard,request_count,spend_exact,updated_at) "
        "SELECT kind,date_trunc(kind,start_time,'UTC'),organization_id,team_id,user_id,api_key,"
        "model,(accounting_sequence%64)::smallint,count(*),sum(spend_exact),NOW() "
        "FROM deltallm_accounting_usage_facts_v2,unnest(ARRAY['day','month']) kind "
        "WHERE api_key='key:'||$1 GROUP BY 1,2,3,4,5,6,7,8",
        tag,
    )
    # Every fifth fact is also in the legacy log. The other rows have no fact.
    await db.execute_raw(
        "INSERT INTO deltallm_spendlog_events(id,request_id,call_type,api_key,user_id,team_id,"
        "organization_id,model,spend,start_time,end_time) "
        "SELECT event_id,request_id,call_type,api_key,user_id,team_id,organization_id,model,spend,"
        "start_time AT TIME ZONE 'UTC',end_time AT TIME ZONE 'UTC' "
        "FROM deltallm_accounting_usage_facts_v2 "
        "WHERE api_key='key:'||$1 AND split_part(event_id,':',2)::integer%5=0 "
        "UNION ALL SELECT 'old:'||$1||i,'r','completion','key:'||$1,'user:'||$1,'team:'||$1,"
        "'org:'||$1,'m',3,TIMESTAMP '2026-03-01'-i*interval '9 days',TIMESTAMP '2026-03-01' "
        "FROM generate_series(0,40) i",
        tag,
    )


async def _remove_usage(db, tag):
    for table in (
        "deltallm_accounting_usage_facts_v2",
        "deltallm_accounting_usage_rollups_v2",
        "deltallm_spendlog_events",
    ):
        await db.execute_raw(f"DELETE FROM {table} WHERE api_key='key:'||$1", tag)


@pytest.mark.parametrize("scope", list(_COLUMNS))
async def test_rollup_total_equals_the_sum_of_every_fact(accounting_db, scope):
    clients, _ = accounting_db
    db = clients[0]
    tag = uuid4().hex
    identity = f"{scope.replace('api_key', 'key').replace('organization', 'org')}:{tag}"
    starts = [
        None,
        "2026-02-03T00:00:00+00:00",  # a UTC day boundary has no partial day
        "2026-02-03T13:45:10.000001+00:00",
        "2026-02-03T01:30:00+03:00",  # the previous UTC day
        "2026-03-11T09:00:00+00:00",  # a period that started today
        "2027-01-01T00:00:00+00:00",
    ]
    try:
        await _seed_usage(db, tag)
        for start in starts:
            for current in (True, False):
                expected = await db.query_raw(
                    "SELECT COALESCE(sum(spend_exact),0)::text AS spend "
                    f"FROM deltallm_accounting_usage_facts_v2 f WHERE {_COLUMNS[scope]}=$1 "
                    "AND ($2::text IS NULL OR start_time>=$2::text::timestamptz) "
                    "AND (NOT $3 OR NOT EXISTS (SELECT 1 FROM deltallm_spendlog_events legacy "
                    "WHERE legacy.id=f.event_id))",
                    identity,
                    start,
                    current,
                )
                actual = await _usage(
                    db, scope, [identity, "no-usage:" + tag], [start, start], [current, current]
                )
                assert actual == {
                    identity: Decimal(expected[0]["spend"]),
                    "no-usage:" + tag: Decimal(0),
                }, (start, current)
    finally:
        await _remove_usage(db, tag)


async def test_page_without_a_period_does_not_break_a_later_page_with_one():
    """The prepared statement must not keep a type from the first page."""

    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL is required")
    lifetime, daily = f"lifetime-{uuid4().hex}", f"daily-{uuid4().hex}"
    # One new connection, so that both pages use the same prepared statement.
    db = Prisma(datasource={"url": f"{url}{'&' if '?' in url else '?'}connection_limit=1"})
    await db.connect()
    try:
        await db.execute_raw(
            "INSERT INTO deltallm_verificationtoken(id,token,budget_duration,budget_reset_at,"
            "updated_at) VALUES ($1,$1,NULL,NULL,NOW()),"
            "($2,$2,'1d',NOW()+INTERVAL '1 hour',NOW())",
            lifetime,
            daily,
        )
        reads = AccountingBudgetReadRepository(db)
        for page in ([lifetime], [lifetime, daily], [daily], [lifetime]):
            balances = await reads.balances(AccountingScope.API_KEY, page)
            assert {key: value.spend for key, value in balances.items()} == dict.fromkeys(page, 0)
    finally:
        await db.execute_raw(
            "DELETE FROM deltallm_verificationtoken WHERE token IN ($1,$2)", lifetime, daily
        )
        await db.disconnect()


async def test_lifetime_total_reads_rollups_and_not_each_fact(accounting_db):
    clients, _ = accounting_db
    db = clients[0]
    tag = uuid4().hex
    try:
        await _seed_usage(db, tag)
        await db.execute_raw(
            "DELETE FROM deltallm_accounting_usage_facts_v2 WHERE api_key='key:'||$1", tag
        )
        total = await _usage(db, "api_key", [f"key:{tag}"], [None], [False])
        assert total == {f"key:{tag}": Decimal(540 * 541 // 2) / 1_000_000}
        settings = await db.query_raw(
            "SELECT proconfig::text AS config FROM pg_proc "
            "WHERE proname='deltallm_accounting_scope_usage'"
        )
        assert "jit=off" in settings[0]["config"] and "enable_seqscan=off" in settings[0]["config"]
    finally:
        await _remove_usage(db, tag)


@pytest.mark.parametrize(
    ("scope", "ids", "starts", "current"),
    [
        ("team_model", ["a"], [None], [True]),
        ("api_key", [], [], []),
        ("api_key", ["a"], [None, None], [True]),
        ("api_key", ["a"] * 501, [None] * 501, [True] * 501),
    ],
)
async def test_invalid_usage_page_is_rejected(accounting_db, scope, ids, starts, current):
    clients, _ = accounting_db
    with pytest.raises(RawQueryError, match="accounting_scope_usage_page"):
        await _usage(clients[0], scope, ids, starts, current)


async def test_key_with_a_stuck_budget_window_does_not_hide_the_key_list(
    accounting_db, monkeypatch
):
    clients, generation = accounting_db
    db = clients[0]
    item = await owners(db, generation, None)
    stuck, team = item.attribution.api_key, item.attribution.team_id
    healthy = "healthy-" + uuid4().hex
    state = SimpleNamespace(
        prisma_manager=SimpleNamespace(client=db),
        accounting_budget_reads=AccountingBudgetReadRepository(db),
    )
    monkeypatch.setattr(
        keys_endpoints, "get_auth_scope", lambda *args, **kwargs: AuthScope(is_platform_admin=True)
    )

    async def spend():
        result = await keys_endpoints.list_keys(
            SimpleNamespace(app=SimpleNamespace(state=state)),
            search=None,
            team_id=team,
            my_keys=False,
            coding_agent=None,
            organization_id=None,
            owner=None,
            owner_account_id=None,
            status=None,
            last_used=None,
            sort_by="created_at",
            sort_direction="desc",
            limit=10,
            offset=0,
            authorization=None,
            x_master_key=None,
        )
        return {row["token"]: row["spend"] for row in result["data"]}

    try:
        await db.execute_raw(
            "INSERT INTO deltallm_verificationtoken(id,token,team_id,max_budget,updated_at) "
            "VALUES ($1,$1,$2,5,NOW())",
            healthy,
            team,
        )
        await db.execute_raw(
            "UPDATE deltallm_verificationtoken SET max_budget=10,budget_duration='1h',"
            "budget_reset_at=NOW()+INTERVAL '30 minutes' WHERE token=$1",
            stuck,
        )
        assert await spend() == {stuck: 0.0, healthy: 0.0}
        await expire_policy(db, generation, "api_key", stuck, roll=False)
        # A reservation that never settles stops the renewal of its window.
        await db.execute_raw(
            "UPDATE deltallm_accounting_budget_windows SET reserved_exact=0.1 "
            "WHERE generation=$1 AND scope_id=$2",
            generation,
            stuck,
        )
        worker, _ = recovery(db, generation)
        assert await worker.run_once(expires_at=deadline()) == 0
        assert await spend() == {stuck: None, healthy: 0.0}
        await db.execute_raw(
            "UPDATE deltallm_accounting_budget_windows SET reserved_exact=0 "
            "WHERE generation=$1 AND scope_id=$2",
            generation,
            stuck,
        )
        assert await worker.run_once(expires_at=deadline()) == 1
        assert await spend() == {stuck: 0.0, healthy: 0.0}
    finally:
        await db.execute_raw("DELETE FROM deltallm_verificationtoken WHERE token=$1", healthy)
        await cleanup(db, item)
