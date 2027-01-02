"""Native admin balances are bounded, exact, and explicit on failure."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, Request

from src.api.admin.accounting_budget import apply_accounting_balances
from src.billing.accounting.accounting_protocol import AccountingScope
from src.billing.budgets.budget import BudgetStateUnavailable, budget_read_period
from src.db.accounting.accounting_budget_reads import (
    AccountingBudgetReadRepository,
    BalanceUnavailableReason,
)


def entity(**changes):
    return {
        "scope_id": "scope",
        "legacy_spend": "2.1",
        "budget_duration": None,
        "budget_reset_at": None,
        "metadata": None,
        "committed": None,
        "window_ends_at": None,
        "soft_budget": None,
        "max_budget": None,
        **changes,
    }


@pytest.mark.parametrize(
    "scope",
    [
        AccountingScope.API_KEY,
        AccountingScope.USER,
        AccountingScope.TEAM,
        AccountingScope.ORGANIZATION,
    ],
)
async def test_unlimited_scope_reads_one_batch_of_facts_and_retained_legacy_balance(scope):
    db = SimpleNamespace(
        query_raw=AsyncMock(side_effect=[[entity()], [{"scope_id": "scope", "spend": "0.6"}]])
    )
    values = await AccountingBudgetReadRepository(db).balances(scope, ["scope"])
    assert values["scope"].spend == Decimal("2.7")
    assert db.query_raw.await_count == 2
    assert db.query_raw.await_args_list[1].args[1:] == (
        scope.value,
        ["scope"],
        [""],
        [""],
        [True],
    )


async def test_projected_charges_are_excluded_only_when_legacy_period_is_current():
    now = datetime.now(UTC)
    db = SimpleNamespace(
        query_raw=AsyncMock(
            side_effect=[
                [
                    entity(
                        scope_id="current",
                        budget_duration="1h",
                        budget_reset_at=now + timedelta(minutes=30),
                    ),
                    entity(
                        scope_id="expired",
                        budget_duration="1h",
                        budget_reset_at=now - timedelta(minutes=30),
                    ),
                ],
                [{"scope_id": "current", "spend": "0.6"}, {"scope_id": "expired", "spend": "0.6"}],
            ]
        )
    )
    values = await AccountingBudgetReadRepository(db).balances(
        AccountingScope.ORGANIZATION, ["current", "expired"]
    )
    assert values["current"].spend == Decimal("2.7")
    assert values["expired"].spend == Decimal("0.6")
    query, scope, identities, starts, ends, current = db.query_raw.await_args_list[1].args
    assert identities == ["current", "expired"]
    assert all(start < end for start, end in zip(starts, ends, strict=True))
    assert scope == "organization" and current == [True, False]
    # test_accounting_scope_usage_postgres.py proves the exclusion in the function.
    assert "deltallm_accounting_scope_usage(" in query
    assert db.query_raw.await_count == 2


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        ([{"scope_id": "copied", "spend": "0.4"}], Decimal("2.5")),
        ([{"scope_id": "copied", "spend": "NaN"}], BalanceUnavailableReason.INVALID),
        (RuntimeError("timeout"), BalanceUnavailableReason.DATABASE),
    ],
)
async def test_scope_with_copied_charges_reads_its_facts(facts, expected):
    db = SimpleNamespace(
        query_raw=AsyncMock(
            side_effect=[
                [entity(scope_id="copied"), entity(scope_id="native")],
                [{"scope_id": "copied", "spend": None}, {"scope_id": "native", "spend": "0.6"}],
                facts,
            ]
        )
    )
    page = await AccountingBudgetReadRepository(db).read_page(
        AccountingScope.TEAM, ["copied", "native"]
    )
    # A failed read of the facts does not hide the scope that has a rollup total.
    assert page.balances["native"].spend == Decimal("2.7")
    balance = page.balances.get("copied")
    assert (balance.spend if balance else page.unavailable["copied"]) == expected
    query, identities, starts, ends, current = db.query_raw.await_args_list[2].args
    assert "f.team_id=wanted.scope_id" in query
    assert (identities, starts, ends, current) == (["copied"], [""], [""], [True])


async def test_finite_scope_reads_only_current_authority_and_reset_date():
    end = datetime(2026, 11, 1, tzinfo=UTC)
    db = SimpleNamespace(
        query_raw=AsyncMock(
            return_value=[
                entity(committed="0.6", max_budget=10, budget_duration="1mo", window_ends_at=end)
            ]
        )
    )
    value = (
        await AccountingBudgetReadRepository(db).balances(AccountingScope.ORGANIZATION, ["scope"])
    )["scope"]
    assert value.spend == Decimal("0.6") and value.reset_at == end
    db.query_raw.assert_awaited_once()


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [entity(scope_id="other")],
        [entity(committed="NaN")],
        [entity(max_budget=10)],
        [entity(legacy_spend="-1")],
    ],
)
async def test_missing_or_corrupt_authority_is_not_zero(rows):
    db = SimpleNamespace(query_raw=AsyncMock(return_value=rows))
    with pytest.raises(BudgetStateUnavailable):
        await AccountingBudgetReadRepository(db).balances(AccountingScope.ORGANIZATION, ["scope"])


@pytest.mark.parametrize("ids", [["scope"] * 2, ["x"] * 501, [""], ["x" * 257]])
async def test_bad_page_never_reads_database(ids):
    db = SimpleNamespace(query_raw=AsyncMock())
    with pytest.raises(ValueError):
        await AccountingBudgetReadRepository(db).balances(AccountingScope.ORGANIZATION, ids)
    db.query_raw.assert_not_awaited()


def test_soft_only_monthly_read_uses_existing_anchor_and_discards_old_legacy_period():
    period = budget_read_period(
        "1mo",
        datetime(2026, 2, 28, tzinfo=UTC),
        {"_budget_reset": {"monthly_anchor_day": 31}},
        now=datetime(2026, 3, 12, tzinfo=UTC),
    )
    assert period.starts_at == datetime(2026, 2, 28, tzinfo=UTC)
    assert period.ends_at == datetime(2026, 3, 31, tzinfo=UTC)
    assert period.legacy_current is False


def test_corrupt_reset_duration_fails_explicitly_instead_of_overflowing():
    with pytest.raises(BudgetStateUnavailable):
        budget_read_period(
            "999999999mo",
            datetime(2025, 1, 1, tzinfo=UTC),
            None,
            now=datetime(2026, 1, 1, tzinfo=UTC),
        )


async def test_admin_contract_keeps_numeric_spend_and_fails_explicitly_when_unavailable():
    app = FastAPI()
    db = SimpleNamespace(query_raw=AsyncMock(return_value=[entity(committed="0.6", max_budget=10)]))
    app.state.accounting_budget_reads = AccountingBudgetReadRepository(db)
    request = Request({"type": "http", "app": app})
    rows = [{"organization_id": "scope", "spend": 0.0}]
    await apply_accounting_balances(request, rows, AccountingScope.ORGANIZATION)
    assert rows == [{"organization_id": "scope", "spend": 0.6}]
    db.query_raw.return_value = []
    with pytest.raises(HTTPException) as error:
        await apply_accounting_balances(request, rows, AccountingScope.ORGANIZATION)
    assert error.value.status_code == 503
    assert rows[0]["spend"] == 0.6


async def test_one_unknown_balance_keeps_the_other_balances():
    rows = [
        entity(scope_id="capped", committed="0.6", max_budget=10),
        entity(scope_id="stuck", max_budget=10),
        entity(scope_id="corrupt", legacy_spend="-1"),
        # isdigit() accepts this text, but int() does not.
        entity(scope_id="malformed", budget_duration="\u00b2d", budget_reset_at=datetime.now(UTC)),
        entity(scope_id="unlimited"),
    ]
    db = SimpleNamespace(
        query_raw=AsyncMock(side_effect=[rows, [{"scope_id": "unlimited", "spend": "0.6"}]])
    )
    page = await AccountingBudgetReadRepository(db).read_page(
        AccountingScope.API_KEY, ["capped", "stuck", "corrupt", "malformed", "unlimited", "deleted"]
    )
    assert {key: value.spend for key, value in page.balances.items()} == {
        "capped": Decimal("0.6"),
        "unlimited": Decimal("2.7"),
    }
    assert page.unavailable == {
        "stuck": BalanceUnavailableReason.WINDOW_MISSING,
        "corrupt": BalanceUnavailableReason.INVALID,
        "malformed": BalanceUnavailableReason.INVALID,
        "deleted": BalanceUnavailableReason.INVALID,
    }


async def test_strict_read_stops_before_the_usage_when_a_balance_is_already_unknown():
    rows = [entity(scope_id="stuck", max_budget=10), entity(scope_id="unlimited")]
    db = SimpleNamespace(query_raw=AsyncMock(return_value=rows))
    repository = AccountingBudgetReadRepository(db)
    with pytest.raises(BudgetStateUnavailable):
        await repository.balances(AccountingScope.TEAM, ["stuck", "unlimited"])
    db.query_raw.assert_awaited_once()

    app = FastAPI()
    app.state.accounting_budget_reads = repository
    with pytest.raises(HTTPException):
        await apply_accounting_balances(
            Request({"type": "http", "app": app}),
            [{"team_id": "stuck", "spend": 0.0}, {"team_id": "unlimited", "spend": 0.0}],
            AccountingScope.TEAM,
        )
    assert db.query_raw.await_count == 2


@pytest.mark.parametrize("result", [TimeoutError(), [], [{"scope_id": "other", "spend": "1"}]])
async def test_failed_usage_read_never_returns_the_legacy_part_as_a_balance(result):
    db = SimpleNamespace(
        query_raw=AsyncMock(
            side_effect=[
                [entity(scope_id="capped", committed="0.6", max_budget=10), entity()],
                result,
            ]
        )
    )
    page = await AccountingBudgetReadRepository(db).read_page(
        AccountingScope.API_KEY, ["capped", "scope"]
    )
    assert list(page.balances) == ["capped"] and list(page.unavailable) == ["scope"]


async def test_list_shows_unknown_balance_as_null_and_logs_only_the_reason(caplog):
    app = FastAPI()
    db = SimpleNamespace(
        query_raw=AsyncMock(
            return_value=[
                entity(scope_id="capped", committed="0.6", max_budget=10),
                entity(scope_id="secret-hash", max_budget=10),
            ]
        )
    )
    app.state.accounting_budget_reads = AccountingBudgetReadRepository(db)
    request = Request({"type": "http", "app": app})
    rows = [
        {"token": "capped", "spend": 0.0, "budget_reset_at": "old"},
        {"token": "secret-hash", "spend": 7.0, "budget_reset_at": "old"},
    ]
    with pytest.raises(HTTPException):
        await apply_accounting_balances(request, rows, AccountingScope.API_KEY)
    assert rows[1]["spend"] == 7.0
    caplog.clear()
    await apply_accounting_balances(request, rows, AccountingScope.API_KEY, allow_unavailable=True)
    assert rows == [
        {"token": "capped", "spend": 0.6, "budget_reset_at": None},
        {"token": "secret-hash", "spend": None, "budget_reset_at": None},
    ]
    assert "scope=api_key requested=2 budget_window_missing=1" in caplog.text
    assert "secret-hash" not in caplog.text


async def test_log_does_not_blame_the_database_for_scopes_that_were_not_read(caplog):
    app = FastAPI()
    teams = [{"team_id": f"team-{index}", "spend": 0.0} for index in range(501)]
    first_page = [entity(scope_id="team-0", max_budget=10)] + [
        entity(scope_id=f"team-{index}", committed="0.6", max_budget=10) for index in range(1, 500)
    ]
    db = SimpleNamespace(query_raw=AsyncMock(return_value=first_page))
    app.state.accounting_budget_reads = AccountingBudgetReadRepository(db)
    with pytest.raises(HTTPException):
        await apply_accounting_balances(
            Request({"type": "http", "app": app}), teams, AccountingScope.TEAM
        )
    assert db.query_raw.await_count == 1
    assert "requested=501 budget_window_missing=1 not_read=1" in caplog.text


async def test_list_stays_visible_when_the_balance_read_fails():
    app = FastAPI()
    db = SimpleNamespace(query_raw=AsyncMock(side_effect=TimeoutError()))
    app.state.accounting_budget_reads = AccountingBudgetReadRepository(db)
    rows = [{"token": "key", "spend": 7.0}]
    await apply_accounting_balances(
        Request({"type": "http", "app": app}),
        rows,
        AccountingScope.API_KEY,
        allow_unavailable=True,
    )
    assert rows == [{"token": "key", "spend": None}]


async def test_legacy_admin_path_adds_no_calls():
    app = FastAPI()
    request = Request({"type": "http", "app": app})
    rows = [{"organization_id": "scope", "spend": 2.1}]
    await apply_accounting_balances(request, rows, AccountingScope.ORGANIZATION)
    assert rows[0]["spend"] == 2.1


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("database connection lost")])
async def test_database_failure_is_unavailable_not_a_zero_balance(error):
    db = SimpleNamespace(query_raw=AsyncMock(side_effect=error))
    with pytest.raises(BudgetStateUnavailable):
        await AccountingBudgetReadRepository(db).balances(AccountingScope.ORGANIZATION, ["scope"])


async def test_cancelled_balance_read_propagates_cancellation():
    db = SimpleNamespace(query_raw=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await AccountingBudgetReadRepository(db).balances(AccountingScope.ORGANIZATION, ["scope"])


def test_rollup_index_builds_do_not_block_the_reporting_worker():
    """A concurrent build cannot share its migration with another statement."""

    migrations = Path(__file__).resolve().parents[1] / "prisma" / "migrations"
    builds = sorted(migrations.glob("*_accounting_usage_rollup_*_index/migration.sql"))
    assert len(builds) == 2
    for path in builds:
        lines = path.read_text(encoding="utf-8").splitlines()
        sql = " ".join(line for line in lines if not line.startswith("--")).strip()
        assert sql.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS ")
        assert sql.count(";") == 1 and sql.endswith(";")
