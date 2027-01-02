"""Usage totals come from rollups, and one stuck budget does not hide other keys."""

import os
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from prisma import Prisma
from prisma.errors import RawQueryError

from src.api.admin.auth_scope import AuthScope
from src.api.admin.endpoints import keys as keys_endpoints
from src.billing.accounting.accounting_protocol import AccountingScope
from src.billing.accounting.reporting.accounting_projection import AccountingProjectionWorker
from src.billing.accounting.reporting.accounting_read_model_claims import READ_MODEL_PROJECTION
from src.billing.budgets.budget import BudgetStateUnavailable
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


# No test protocol uses this generation.
_GENERATION = 900_001


async def _usage(db, scope, ids, periods, current):
    rows = await db.query_raw(
        "SELECT scope_id,spend::text AS spend FROM deltallm_accounting_scope_usage("
        "$1,$2::text[],array_replace($3::text[],'',NULL)::timestamptz[],"
        "array_replace($4::text[],'',NULL)::timestamptz[],$5::boolean[])",
        scope,
        ids,
        [start or "" for start, _ in periods],
        [end or "" for _, end in periods],
        current,
    )
    return {row["scope_id"]: Decimal(row["spend"]) for row in rows}


async def _checkpoint(db, projection, generation=_GENERATION, updated_at=None):
    await db.execute_raw(
        "INSERT INTO deltallm_accounting_projection_checkpoints("
        "projection_name,protocol_name,generation,accounting_partition,updated_at) "
        "VALUES ($1,'primary',$2,0,COALESCE($3::text::timestamptz,NOW()))",
        projection,
        generation,
        updated_at,
    )


async def _seed_usage(db, tag, *, facts=540, minutes=187, copied=True):
    """Add facts for 70 days, their rollups, and older legacy rows without a fact.

    ``copied`` also adds some of the facts to the legacy log, more legacy rows without
    a fact at the same times, and the checkpoints of the two projectors.
    """

    await db.execute_raw(
        "INSERT INTO deltallm_accounting_usage_facts_v2(event_id,accounting_sequence,"
        "protocol_generation,source_sha256,operation_id,request_id,call_type,api_key,user_id,"
        "team_id,organization_id,model,spend,spend_exact,start_time,end_time,source_occurred_at) "
        "SELECT $1||':'||i,(SELECT COALESCE(max(accounting_sequence),0) "
        "FROM deltallm_accounting_usage_facts_v2)+i,$2::bigint,sha256(i::text::bytea),$1||i,$1||i,"
        "'completion','key:'||$1,'user:'||$1,'team:'||$1,'org:'||$1,'model-'||(i%3),i*0.000001,"
        "i*0.000001,at,at,at FROM (SELECT i,TIMESTAMPTZ '2026-03-11 17:20:00+00'"
        "-i*$4::integer*interval '1 minute' AS at FROM generate_series(1,$3::integer) i) source",
        tag,
        _GENERATION,
        facts,
        minutes,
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
    # Every 25th fact is also in the legacy log. Without a start time, each projector
    # uses a different time. Thus the two times can differ by days.
    await db.execute_raw(
        "INSERT INTO deltallm_spendlog_events(id,request_id,call_type,api_key,user_id,team_id,"
        "organization_id,model,spend,start_time,end_time) "
        "SELECT event_id,request_id,call_type,api_key,user_id,team_id,organization_id,model,spend,"
        "(start_time AT TIME ZONE 'UTC')+(accounting_sequence%3-1)*interval '2 days',"
        "end_time AT TIME ZONE 'UTC' FROM deltallm_accounting_usage_facts_v2 "
        "WHERE $2 AND api_key='key:'||$1 AND split_part(event_id,':',2)::integer%25=0 "
        "UNION ALL SELECT 'old:'||$1||i,'r','completion','key:'||$1,'user:'||$1,'team:'||$1,"
        "'org:'||$1,'m',3,TIMESTAMP '2026-03-01'-i*interval '9 days',TIMESTAMP '2026-03-01' "
        "FROM generate_series(CASE WHEN $2 THEN 0 ELSE 8 END,40) i",
        tag,
        copied,
    )
    if copied:
        # The time of a charge comes from its caller. It can be later than the copy.
        for projection in (AccountingProjectionWorker.PROJECTION_NAME, READ_MODEL_PROJECTION):
            await _checkpoint(db, projection, updated_at="2025-12-20T00:00:00+00:00")


async def _remove_usage(db, tag):
    await db.execute_raw(
        "DELETE FROM deltallm_accounting_projection_checkpoints WHERE generation IN ($1,$1-1)",
        _GENERATION,
    )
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
    periods = [
        (None, None),
        ("2026-01-20T12:00:00+00:00", "2026-03-11T08:00:00+00:00"),  # most facts
        ("2026-02-03T00:00:00+00:00", "2026-02-10T00:00:00+00:00"),  # no partial day
        ("2026-02-03T13:45:10.000001+00:00", "2026-02-20T13:45:10.000001+00:00"),
        ("2026-02-03T01:30:00+03:00", "2026-03-03T01:30:00+03:00"),  # the previous UTC day
        ("2026-02-03T09:00:00+00:00", "2026-02-03T21:00:00+00:00"),  # inside one day
        ("2026-02-03T14:00:00+00:00", "2026-02-04T00:00:00+00:00"),  # ends at midnight
        ("2026-02-03T22:00:00+00:00", "2026-02-04T08:00:00+00:00"),  # no complete day
        ("2026-02-25T16:44:00+00:00", "2026-02-26T17:40:00+00:00"),  # a fact at each limit
        ("2026-03-11T09:00:00+00:00", "2026-03-12T09:00:00+00:00"),  # contains the last fact
        ("2027-01-01T00:00:00+00:00", "2027-02-01T00:00:00+00:00"),  # no facts
    ]
    try:
        await _seed_usage(db, tag)
        for start, end in periods:
            for current in (True, False):
                expected = await db.query_raw(
                    "SELECT COALESCE(sum(spend_exact),0)::text AS spend "
                    f"FROM deltallm_accounting_usage_facts_v2 f WHERE {_COLUMNS[scope]}=$1 "
                    "AND ($2::text IS NULL OR start_time>=$2::text::timestamptz) "
                    "AND ($3::text IS NULL OR start_time<$3::text::timestamptz) "
                    "AND (NOT $4 OR NOT EXISTS (SELECT 1 FROM deltallm_spendlog_events legacy "
                    "WHERE legacy.id=f.event_id))",
                    identity,
                    start,
                    end,
                    current,
                )
                actual = await _usage(
                    db, scope, [identity, "no-usage:" + tag], [(start, end)] * 2, [current] * 2
                )
                assert actual == {
                    identity: Decimal(expected[0]["spend"]),
                    "no-usage:" + tag: Decimal(0),
                }, (start, end, current)
    finally:
        await _remove_usage(db, tag)


async def _rows_read(db, read):
    """Count index entries and table rows that one transaction reads."""

    counter = (
        "SELECT sum(pg_stat_get_xact_tuples_returned(i.indexrelid)"
        "+pg_stat_get_xact_tuples_fetched(i.indexrelid))::bigint AS entries,"
        "sum(DISTINCT pg_stat_get_xact_tuples_returned(i.indrelid))::bigint AS scanned "
        "FROM pg_index i WHERE i.indrelid IN ('deltallm_accounting_usage_facts_v2'::regclass,"
        "'deltallm_accounting_usage_rollups_v2'::regclass,'deltallm_spendlog_events'::regclass)"
    )
    async with db.tx() as tx:
        before = (await tx.query_raw(counter))[0]
        result = await read(tx)
        after = (await tx.query_raw(counter))[0]
    return result, sum(int(after[key]) - int(before[key]) for key in before)


async def test_busy_tenant_does_not_increase_the_read_of_other_scopes(accounting_db):
    clients, _ = accounting_db
    db = clients[0]
    tag = uuid4().hex
    unused = [f"unused-{index}:{tag}" for index in range(100)]
    # The period has a partial day at each end, and the busy tenant has facts in both.
    period = ("2026-02-03T13:00:00+00:00", "2026-02-20T13:00:00+00:00")
    try:
        await _seed_usage(db, tag)
        for table in ("deltallm_accounting_usage_facts_v2", "deltallm_accounting_usage_rollups_v2"):
            # One organization owns all rows. The planner then sees no benefit in
            # the organization column, and can prefer an index without it.
            await db.execute_raw(f"ANALYZE {table}")
        for scope in _COLUMNS:
            for limits in (period, (None, None)):
                totals, read = await _rows_read(
                    db, lambda tx: _usage(tx, scope, unused, [limits] * 100, [True] * 100)
                )
                assert set(totals.values()) == {Decimal(0)}
                assert read == 0, (scope, limits, read)
    finally:
        await _remove_usage(db, tag)


_COMPATIBILITY = AccountingProjectionWorker.PROJECTION_NAME
_INSIDE_ONE_DAY = ("2026-03-11T10:00:00+00:00", "2026-03-11T18:00:00+00:00")


@pytest.mark.parametrize(
    "checkpoints",
    [
        pytest.param([], id="native-only"),
        # The facts are from a later generation than the copies.
        pytest.param([_COMPATIBILITY], id="old-generation"),
    ],
)
async def test_native_generation_reads_no_copied_charges(accounting_db, checkpoints):
    clients, _ = accounting_db
    db = clients[0]
    tag = uuid4().hex
    try:
        await _seed_usage(db, tag, copied=False)
        for projection in checkpoints:
            await _checkpoint(db, projection, _GENERATION - 1)
        totals, read = await _rows_read(
            db, lambda tx: _usage(tx, "api_key", [f"key:{tag}"], [(None, None)], [True])
        )
        assert totals == {f"key:{tag}": Decimal(540 * 541 // 2) / 1_000_000}
        rollups = await db.query_raw(
            "SELECT count(*)::integer AS count FROM deltallm_accounting_usage_rollups_v2 "
            "WHERE api_key='key:'||$1 AND bucket_kind='month'",
            tag,
        )
        # One index entry and one table row for each month rollup, and no facts.
        assert read == 2 * rollups[0]["count"]
    finally:
        await _remove_usage(db, tag)


@pytest.mark.parametrize("scope", list(_COLUMNS))
@pytest.mark.parametrize(
    ("facts", "period", "copied_generation", "lookups", "legacy_entries", "fact_entries"),
    [
        # Few legacy rows. The count and the lookups read each of them one time.
        pytest.param(540, None, _GENERATION, 33, 33 + 33, 0, id="later-native-traffic"),
        # More legacy rows than one quarter of the facts. The count stops after one row
        # more than that, and the read uses each fact one time.
        pytest.param(40, None, _GENERATION, 40, 11, 40, id="equal-sets"),
        pytest.param(40, None, _GENERATION - 1, 0, 11, 40, id="equal-sets-later-facts"),
        pytest.param(3, None, _GENERATION, 3, 1, 3, id="long-legacy-history"),
        pytest.param(0, None, _GENERATION, 0, 1, 0, id="no-facts"),
        # No rollup is for a part of one day.
        pytest.param(300, _INSIDE_ONE_DAY, _GENERATION, 300, 1, 300, id="busy-hours"),
        pytest.param(300, _INSIDE_ONE_DAY, _GENERATION - 1, 0, 1, 300, id="busy-hours-later-facts"),
    ],
)
async def test_copied_charges_do_not_read_a_long_history_or_a_fact_two_times(
    accounting_db, scope, facts, period, copied_generation, lookups, legacy_entries, fact_entries
):
    clients, _ = accounting_db
    db = clients[0]
    tag = uuid4().hex
    prefix = scope.replace("api_key", "key").replace("organization", "org")
    tags = [f"{tag}-{index}" for index in range(2)]
    identities = [f"{prefix}:{item}" for item in tags]
    counter = (
        "SELECT sum(pg_stat_get_xact_numscans(indexrelid)) FILTER (WHERE indisprimary)::integer "
        "AS lookups,sum(pg_stat_get_xact_tuples_returned(indexrelid)) FILTER (WHERE indrelid="
        "'deltallm_spendlog_events'::regclass)::integer AS legacy_entries,"
        "sum(pg_stat_get_xact_tuples_returned(indexrelid)) FILTER (WHERE indrelid="
        "'deltallm_accounting_usage_facts_v2'::regclass)::integer AS fact_entries FROM pg_index "
        "WHERE indrelid IN ('deltallm_accounting_usage_facts_v2'::regclass,"
        "'deltallm_spendlog_events'::regclass)"
    )
    try:
        # Each scope has 33 legacy rows, and none of them is a copy.
        for item in tags:
            await _seed_usage(db, item, facts=facts, minutes=1 if period else 187, copied=False)
        for projection in (_COMPATIBILITY, READ_MODEL_PROJECTION):
            await _checkpoint(db, projection, copied_generation)
        async with db.tx() as tx:
            before = (await tx.query_raw(counter))[0]
            totals = await _usage(tx, scope, identities, [period or (None, None)] * 2, [True] * 2)
            after = (await tx.query_raw(counter))[0]
        assert totals == dict.fromkeys(identities, Decimal(facts * (facts + 1) // 2) / 1_000_000)
        assert {key: after[key] - before[key] for key in before} == {
            "lookups": 2 * lookups,
            "legacy_entries": 2 * legacy_entries,
            "fact_entries": 2 * fact_entries,
        }
    finally:
        for item in tags:
            await _remove_usage(db, item)


async def _fact_index_blocks(db, read):
    """Count index pages of the facts, also for entries that the scan rejects."""

    counter = (
        "SELECT sum(pg_stat_get_xact_blocks_fetched(i.indexrelid))::bigint AS blocks "
        "FROM pg_index i WHERE i.indrelid='deltallm_accounting_usage_facts_v2'::regclass"
    )
    async with db.tx() as tx:
        before = (await tx.query_raw(counter))[0]
        await read(tx)
        after = (await tx.query_raw(counter))[0]
    return int(after["blocks"]) - int(before["blocks"])


@pytest.mark.parametrize("scope", list(_COLUMNS))
async def test_read_uses_only_the_facts_of_the_partial_days(accounting_db, scope):
    clients, _ = accounting_db
    db = clients[0]
    tag = uuid4().hex
    identity = f"{scope.replace('api_key', 'key').replace('organization', 'org')}:{tag}"
    try:
        # The facts of this scope use more than 100 pages of each scope index.
        await _seed_usage(db, tag, facts=20_000, minutes=5, copied=False)
        await db.execute_raw("ANALYZE deltallm_accounting_usage_facts_v2")
        for limits in (
            (None, None),
            ("2026-01-05T00:00:00+00:00", "2026-03-05T00:00:00+00:00"),  # no partial day
            ("2026-01-05T23:00:00+00:00", "2026-03-05T23:00:00+00:00"),  # one hour at each end
        ):
            blocks = await _fact_index_blocks(
                db, lambda tx: _usage(tx, scope, [identity], [limits], [True])
            )
            # The planner can read the first page of each index.
            assert blocks <= 25, (limits, blocks)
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


_OPEN = (None, None)


@pytest.mark.parametrize(
    ("scope", "ids", "periods", "current"),
    [
        ("team_model", ["a"], [_OPEN], [True]),
        ("api_key", [], [], []),
        ("api_key", ["a"], [_OPEN, _OPEN], [True]),
        ("api_key", ["a"], [_OPEN], [True, True]),
        ("api_key", ["a"] * 501, [_OPEN] * 501, [True] * 501),
        ("api_key", ["a"], [("2026-01-01T00:00:00+00:00", None)], [True]),
        ("api_key", ["a"], [("2026-01-02T00:00:00+00:00", "2026-01-02T00:00:00+00:00")], [True]),
    ],
)
async def test_invalid_usage_page_is_rejected(accounting_db, scope, ids, periods, current):
    clients, _ = accounting_db
    with pytest.raises(RawQueryError, match="accounting_scope_usage_page"):
        await _usage(clients[0], scope, ids, periods, current)


async def _list_keys(
    db, monkeypatch, team, *, status=None, sort_by="created_at", sort_direction="desc"
):
    state = SimpleNamespace(
        prisma_manager=SimpleNamespace(client=db),
        accounting_budget_reads=AccountingBudgetReadRepository(db),
    )
    monkeypatch.setattr(
        keys_endpoints, "get_auth_scope", lambda *args, **kwargs: AuthScope(is_platform_admin=True)
    )
    result = await keys_endpoints.list_keys(
        SimpleNamespace(app=SimpleNamespace(state=state)),
        search=None,
        team_id=team,
        my_keys=False,
        coding_agent=None,
        organization_id=None,
        owner=None,
        owner_account_id=None,
        status=status,
        last_used=None,
        sort_by=sort_by,
        sort_direction=sort_direction,
        limit=10,
        offset=0,
        authorization=None,
        x_master_key=None,
    )
    return result["data"]


async def test_key_with_a_stuck_budget_window_does_not_hide_the_key_list(
    accounting_db, monkeypatch
):
    clients, generation = accounting_db
    db = clients[0]
    item = await owners(db, generation, None)
    stuck, team = item.attribution.api_key, item.attribution.team_id
    healthy, zero = "healthy-" + uuid4().hex, "zero-" + uuid4().hex

    async def spend(**params):
        rows = await _list_keys(db, monkeypatch, team, **params)
        return {row["token"]: row["spend"] for row in rows}

    try:
        await db.execute_raw(
            "INSERT INTO deltallm_verificationtoken(id,token,team_id,max_budget,updated_at) "
            "VALUES ($1,$1,$3,5,NOW()),($2,$2,$3,0,NOW())",
            healthy,
            zero,
            team,
        )
        await db.execute_raw(
            "UPDATE deltallm_verificationtoken SET max_budget=10,budget_duration='1h',"
            "budget_reset_at=NOW()+INTERVAL '30 minutes' WHERE token=$1",
            stuck,
        )
        assert await spend() == {stuck: 0.0, healthy: 0.0, zero: 0.0}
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
        # The old counter of the key row is at its cap. It is not the balance.
        await db.execute_raw(
            "UPDATE deltallm_verificationtoken SET spend=10,spend_exact=10 WHERE token=$1", stuck
        )
        assert await spend() == {stuck: None, healthy: 0.0, zero: 0.0}
        # The zero budget is known and used up. The unknown balance sorts last.
        assert await spend(status="budget_exhausted") == {zero: 0.0}
        for direction, known in (("asc", [healthy, zero]), ("desc", [zero, healthy])):
            listed = await spend(sort_by="budget_used", sort_direction=direction)
            assert list(listed) == [*known, stuck]
        await db.execute_raw(
            "UPDATE deltallm_accounting_budget_windows SET reserved_exact=0 "
            "WHERE generation=$1 AND scope_id=$2",
            generation,
            stuck,
        )
        assert await worker.run_once(expires_at=deadline()) == 1
        assert await spend() == {stuck: 0.0, healthy: 0.0, zero: 0.0}
    finally:
        await db.execute_raw(
            "DELETE FROM deltallm_verificationtoken WHERE token IN ($1,$2)", healthy, zero
        )
        await cleanup(db, item)


@pytest.mark.parametrize("unknown", ["budget_window_missing", "invalid_balance"])
async def test_key_list_keeps_an_unknown_balance_that_it_sorts(
    accounting_db, monkeypatch, caplog, unknown
):
    clients, generation = accounting_db
    db = clients[0]
    item = await owners(db, generation, None)
    stuck, team = item.attribution.api_key, item.attribution.team_id
    healthy = "healthy-" + uuid4().hex
    apply_balances = keys_endpoints.apply_accounting_balances

    async def set_window(values):
        await db.execute_raw(
            f"UPDATE deltallm_accounting_budget_windows SET {values} "
            "WHERE generation=$1 AND scope_id=$2",
            generation,
            stuck,
        )

    async def apply_after_the_correction(*args, **kwargs):
        await set_window(
            "window_ends_at=NOW()+INTERVAL '30 minutes',limit_exact=10,committed_exact=10"
        )
        await apply_balances(*args, **kwargs)

    monkeypatch.setattr(keys_endpoints, "apply_accounting_balances", apply_after_the_correction)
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
        for params, known in (
            ({"sort_by": "budget_used", "sort_direction": "asc"}, [(healthy, 0.0), (stuck, None)]),
            ({"sort_by": "budget_used", "sort_direction": "desc"}, [(healthy, 0.0), (stuck, None)]),
            ({"status": "budget_exhausted"}, []),
        ):
            # Each list finds the unknown balance. A correction before the balance
            # read must not put a known balance in the position of an unknown one.
            await set_window(
                "window_starts_at=NOW()-INTERVAL '90 minutes',"
                "window_ends_at=NOW()-INTERVAL '30 minutes'"
                if unknown == "budget_window_missing"
                else "limit_exact='NaN',committed_exact='NaN'"
            )
            caplog.clear()
            rows = await _list_keys(db, monkeypatch, team, **params)
            assert [(row["token"], row["spend"]) for row in rows] == known
            assert (f"requested=2 {unknown}=1" in caplog.text) is bool(known)
    finally:
        await db.execute_raw("DELETE FROM deltallm_verificationtoken WHERE token=$1", healthy)
        await cleanup(db, item)


async def test_key_with_an_invalid_budget_limit_has_an_unknown_balance(
    accounting_db, monkeypatch, caplog
):
    clients, generation = accounting_db
    db = clients[0]
    item = await owners(db, generation, None)
    healthy, team = item.attribution.api_key, item.attribution.team_id
    broken = "broken-" + uuid4().hex
    try:
        await db.execute_raw(
            "UPDATE deltallm_verificationtoken SET max_budget=10 WHERE token=$1", healthy
        )
        await db.execute_raw(
            "INSERT INTO deltallm_verificationtoken(id,token,team_id,max_budget,updated_at) "
            "VALUES ($1,$1,$2,'NaN',NOW())",
            broken,
            team,
        )
        for params in (
            {"sort_by": "created_at", "sort_direction": "asc"},
            {"sort_by": "budget_used", "sort_direction": "asc"},
            {"sort_by": "budget_used", "sort_direction": "desc"},
        ):
            caplog.clear()
            rows = await _list_keys(db, monkeypatch, team, **params)
            assert [(row["token"], row["spend"]) for row in rows] == [
                (healthy, 0.0),
                (broken, None),
            ]
            assert "requested=2 invalid_balance=1" in caplog.text
        assert await _list_keys(db, monkeypatch, team, status="budget_exhausted") == []
    finally:
        await db.execute_raw("DELETE FROM deltallm_verificationtoken WHERE token=$1", broken)
        await cleanup(db, item)


@pytest.mark.parametrize("params", [{"sort_by": "budget_used"}, {"status": "budget_exhausted"}])
@pytest.mark.parametrize("change", ["window_ends", "duration_removed", "read_fails"])
async def test_key_list_shows_the_balance_that_it_sorts_or_filters(
    accounting_db, monkeypatch, params, change
):
    clients, generation = accounting_db
    db = clients[0]
    item = await owners(db, generation, None)
    used_up, team = item.attribution.api_key, item.attribution.team_id
    healthy, uncapped = "healthy-" + uuid4().hex, "uncapped-" + uuid4().hex
    apply_balances = keys_endpoints.apply_accounting_balances

    async def apply_after_the_change(*args, **kwargs):
        if change == "window_ends":
            await expire_policy(db, generation, "api_key", used_up, roll=False)
        elif change == "duration_removed":
            await db.execute_raw(
                "UPDATE deltallm_verificationtoken SET budget_duration=NULL,budget_reset_at=NULL "
                "WHERE token=$1",
                used_up,
            )
        else:
            monkeypatch.setattr(
                AccountingBudgetReadRepository,
                "_entities",
                AsyncMock(side_effect=BudgetStateUnavailable()),
            )
        await apply_balances(*args, **kwargs)

    monkeypatch.setattr(keys_endpoints, "apply_accounting_balances", apply_after_the_change)
    try:
        await db.execute_raw(
            "INSERT INTO deltallm_verificationtoken(id,token,team_id,max_budget,updated_at) "
            "VALUES ($1,$1,$3,5,NOW()),($2,$2,$3,NULL,NOW())",
            healthy,
            uncapped,
            team,
        )
        await db.execute_raw(
            "UPDATE deltallm_verificationtoken SET max_budget=10,budget_duration='1h',"
            "budget_reset_at=NOW()+INTERVAL '30 minutes' WHERE token=$1",
            used_up,
        )
        selected = await db.query_raw(
            "UPDATE deltallm_accounting_budget_windows SET committed_exact=10 "
            "WHERE generation=$1 AND scope_id=$2 RETURNING window_ends_at",
            generation,
            used_up,
        )
        ends_at = datetime.fromisoformat(selected[0]["window_ends_at"])

        rows = await _list_keys(db, monkeypatch, team, **params)
        known = [(used_up, 10.0)]
        if "sort_by" in params:
            # A key without a budget has no window. Its balance comes from its usage.
            known += [(healthy, 0.0), (uncapped, None if change == "read_fails" else 0.0)]
        assert [(row["token"], row["spend"]) for row in rows] == known
        assert rows[0]["budget_duration"] == "1h"
        assert datetime.fromisoformat(rows[0]["budget_reset_at"]) == ends_at
        assert all(not key.startswith("window_") for row in rows for key in row)
    finally:
        await db.execute_raw(
            "DELETE FROM deltallm_verificationtoken WHERE token IN ($1,$2)", healthy, uncapped
        )
        await cleanup(db, item)
