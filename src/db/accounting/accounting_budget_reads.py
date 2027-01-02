"""Control-plane balances use native authority without legacy counter writes."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from src.billing.budgets.budget import (
    BudgetReadPeriod,
    BudgetStateUnavailable,
    budget_read_period,
)
from src.billing.accounting.accounting_protocol import AccountingScope
from src.db.accounting.accounting_calls import (
    AccountingDatabaseCalls,
    AccountingProtocolUnavailable,
    AccountingQueryClient,
)

# The table and identity of each scope, and its column in the usage facts.
_SOURCES = {
    AccountingScope.API_KEY: ("deltallm_verificationtoken", "token", "api_key"),
    AccountingScope.USER: ("deltallm_usertable", "user_id", "user_id"),
    AccountingScope.TEAM: ("deltallm_teamtable", "team_id", "team_id"),
    AccountingScope.ORGANIZATION: (
        "deltallm_organizationtable",
        "organization_id",
        "organization_id",
    ),
}


class BalanceUnavailableReason(StrEnum):
    """Fixed log values. They contain no scope identity or database text."""

    DATABASE = "database_unavailable"
    WINDOW_MISSING = "budget_window_missing"
    INVALID = "invalid_balance"
    # The request stopped before it read this scope.
    NOT_READ = "not_read"


@dataclass(frozen=True, slots=True)
class AccountingBudgetBalance:
    scope_id: str
    spend: Decimal
    reset_at: datetime | None


def budget_window_balance(
    scope_id: str,
    *,
    max_budget: object,
    committed: object,
    ends_at: object,
    budget_duration: object,
) -> AccountingBudgetBalance | BalanceUnavailableReason | None:
    """Read the balance of a current budget window, or the reason that it is unknown.

    The result is ``None`` for a scope without a finite budget. Its balance is not
    in a window. Read ``max_budget`` as text, because the database client returns a
    NaN number as a null, and that is the value of no limit.
    """

    try:
        finite = _finite_limit(max_budget)
        if committed is not None:
            reset = _time(ends_at)
            return AccountingBudgetBalance(
                scope_id,
                _money(committed),
                # A lifetime window is not a recurring reset date.
                reset if budget_duration is not None else None,
            )
        # A finite policy without a current authority is unknown, not an
        # unlimited or zero balance.
        return BalanceUnavailableReason.WINDOW_MISSING if finite else None
    except BudgetStateUnavailable:
        return BalanceUnavailableReason.INVALID


@dataclass(frozen=True, slots=True)
class AccountingBudgetPage:
    """A scope that was read is in exactly one of these mappings."""

    balances: Mapping[str, AccountingBudgetBalance]
    unavailable: Mapping[str, BalanceUnavailableReason]


class AccountingBudgetReadRepository:
    """Read at most 500 authorized entities in two or three bounded control-pool calls.

    Finite budgets use committed window balances. Unlimited and soft-only
    scopes use projected usage plus the retained legacy period balance.
    Projection delay is reporting delay, not permission to spend.
    """

    def __init__(self, db: AccountingQueryClient) -> None:
        self._calls = AccountingDatabaseCalls(db, statement_budget_seconds=2)

    async def balances(
        self, scope: AccountingScope, scope_ids: Sequence[str]
    ) -> Mapping[str, AccountingBudgetBalance]:
        """Return all balances, or fail if one balance is not available."""

        page = await self.read_page(scope, scope_ids, partial=False)
        if page.unavailable:
            raise BudgetStateUnavailable()
        return page.balances

    async def read_page(
        self, scope: AccountingScope, scope_ids: Sequence[str], *, partial: bool = True
    ) -> AccountingBudgetPage:
        """Read each balance, and give the reason for each unknown balance.

        A caller that cannot use a page with an unknown balance sets ``partial`` to
        false. The read then stops before it adds up the usage.
        """

        if not scope_ids:
            return AccountingBudgetPage({}, {})
        if scope not in _SOURCES or len(scope_ids) > 500 or len(set(scope_ids)) != len(scope_ids):
            raise ValueError("invalid accounting budget read page")
        if any(type(value) is not str or not 1 <= len(value) <= 256 for value in scope_ids):
            raise ValueError("invalid accounting budget scope identity")
        expires_at = asyncio.get_running_loop().time() + 2
        try:
            rows = await self._entities(scope, scope_ids, expires_at=expires_at)
        except BudgetStateUnavailable:
            return AccountingBudgetPage(
                {}, dict.fromkeys(scope_ids, BalanceUnavailableReason.DATABASE)
            )
        balances: dict[str, AccountingBudgetBalance] = {}
        unavailable = dict.fromkeys(scope_ids, BalanceUnavailableReason.INVALID)
        pending: dict[str, BudgetReadPeriod] = {}
        now = datetime.now(UTC)
        for scope_id, row in rows.items():
            window = budget_window_balance(
                scope_id,
                max_budget=row["max_budget"],
                committed=row["committed"],
                ends_at=row["window_ends_at"],
                budget_duration=row["budget_duration"],
            )
            if isinstance(window, BalanceUnavailableReason):
                unavailable[scope_id] = window
                continue
            if window is not None:
                balances[scope_id] = window
            else:
                try:
                    period = budget_read_period(
                        row["budget_duration"],
                        _time(row["budget_reset_at"]),
                        row["metadata"],
                        now=now,
                    )
                    base = _money(row["legacy_spend"]) if period.legacy_current else Decimal(0)
                except BudgetStateUnavailable:
                    continue
                balances[scope_id] = AccountingBudgetBalance(scope_id, base, period.ends_at)
                pending[scope_id] = period
            del unavailable[scope_id]
        if pending and unavailable and not partial:
            for scope_id in pending:
                del balances[scope_id]
                unavailable[scope_id] = BalanceUnavailableReason.NOT_READ
        elif pending:
            totals = await self._totals(scope, pending, expires_at=expires_at)
            for scope_id, total in totals.items():
                # A base without its projected usage is not a balance.
                base = balances.pop(scope_id)
                if isinstance(total, BalanceUnavailableReason):
                    unavailable[scope_id] = total
                else:
                    balances[scope_id] = replace(base, spend=base.spend + total)
        return AccountingBudgetPage(balances, unavailable)

    async def _entities(
        self, scope: AccountingScope, scope_ids: Sequence[str], *, expires_at: float
    ) -> dict[str, Mapping[str, object]]:
        table, identity, _ = _SOURCES[scope]
        soft_column = "e.soft_budget" if scope is AccountingScope.ORGANIZATION else "NULL"
        rows = await self._query(
            f"""
            SELECT e.{identity} AS scope_id,
                COALESCE(e.spend_exact,e.spend::numeric)::text AS legacy_spend,
                e.budget_duration,e.budget_reset_at,e.metadata,
                w.committed_exact::text AS committed,w.window_ends_at,
                {soft_column} AS soft_budget,e.max_budget::text AS max_budget
            FROM {table} e
            LEFT JOIN LATERAL (
                SELECT w.committed_exact,w.window_ends_at
                FROM deltallm_accounting_protocols p
                JOIN deltallm_accounting_budget_windows w
                  ON w.protocol_name=p.protocol_name AND w.generation=p.generation
                WHERE p.protocol_name='primary' AND p.state='active'
                  AND w.scope_type=$2 AND w.scope_id=e.{identity}
                  AND w.window_starts_at<=CURRENT_TIMESTAMP AND w.window_ends_at>CURRENT_TIMESTAMP
                ORDER BY w.window_id LIMIT 1
            ) w ON TRUE
            WHERE e.{identity}=ANY($1::text[])
            """,
            list(scope_ids),
            scope.value,
            expires_at=expires_at,
        )
        return _by_scope(rows, scope_ids)

    async def _totals(
        self,
        scope: AccountingScope,
        pending: Mapping[str, BudgetReadPeriod],
        *,
        expires_at: float,
    ) -> dict[str, Decimal | BalanceUnavailableReason]:
        """Read the projected usage of each scope, or the reason that it is unknown."""

        totals: dict[str, Decimal | BalanceUnavailableReason] = dict.fromkeys(
            pending, BalanceUnavailableReason.DATABASE
        )
        # A failed read of the facts does not remove the totals from the rollups.
        with suppress(BudgetStateUnavailable):
            rollups = await self._rollup_totals(scope, pending, expires_at=expires_at)
            totals |= {key: total for key, total in rollups.items() if total is not None}
            copied = {key: pending[key] for key, total in rollups.items() if total is None}
            if copied:
                totals |= await self._fact_totals(scope, copied, expires_at=expires_at)
        return totals

    async def _rollup_totals(
        self,
        scope: AccountingScope,
        pending: Mapping[str, BudgetReadPeriod],
        *,
        expires_at: float,
    ) -> dict[str, Decimal | BalanceUnavailableReason | None]:
        """Read usage from rollups. A scope that can have copied charges gets ``None``."""

        rows = await self._query(
            "SELECT scope_id,spend::text AS spend FROM deltallm_accounting_scope_usage("
            "$1,$2::text[],array_replace($3::text[],'',NULL)::timestamptz[],"
            "array_replace($4::text[],'',NULL)::timestamptz[],$5::boolean[])",
            scope.value,
            list(pending),
            [_open_or_iso(period.starts_at) for period in pending.values()],
            [_open_or_iso(period.ends_at) for period in pending.values()],
            [period.legacy_current for period in pending.values()],
            expires_at=expires_at,
        )
        return {
            scope_id: None if row["spend"] is None else _total(row)
            for scope_id, row in _by_scope(rows, pending).items()
        }

    async def _fact_totals(
        self,
        scope: AccountingScope,
        copied: Mapping[str, BudgetReadPeriod],
        *,
        expires_at: float,
    ) -> dict[str, Decimal | BalanceUnavailableReason]:
        """Add up each usage fact that the legacy balance does not contain.

        Only a generation that both projectors processed needs this read, and the
        accounting guide does not permit that operation. The cost increases with
        each request of the scope.
        """

        rows = await self._query(
            # The OR prevents a join with the full legacy log. Each fact then uses one
            # lookup by its event ID.
            f"""
            SELECT wanted.scope_id,COALESCE(sum(f.spend_exact),0)::text AS spend
            FROM unnest($1::text[],array_replace($2::text[],'',NULL)::timestamptz[],
                array_replace($3::text[],'',NULL)::timestamptz[],$4::boolean[])
                wanted(scope_id,starts_at,ends_at,legacy_current)
            LEFT JOIN deltallm_accounting_usage_facts_v2 f
              ON f.{_SOURCES[scope][2]}=wanted.scope_id
             AND f.start_time>=COALESCE(wanted.starts_at,'-infinity')
             AND f.start_time<COALESCE(wanted.ends_at,'infinity')
             AND (NOT wanted.legacy_current OR NOT EXISTS (
                 SELECT 1 FROM deltallm_spendlog_events legacy WHERE legacy.id=f.event_id
             ))
            GROUP BY wanted.scope_id
            """,
            list(copied),
            [_open_or_iso(period.starts_at) for period in copied.values()],
            [_open_or_iso(period.ends_at) for period in copied.values()],
            [period.legacy_current for period in copied.values()],
            expires_at=expires_at,
        )
        return {scope_id: _total(row) for scope_id, row in _by_scope(rows, copied).items()}

    async def _query(
        self, query: str, *parameters: object, expires_at: float
    ) -> Sequence[Mapping[str, object]]:
        try:
            return await self._calls.call("budget_read", query, *parameters, expires_at=expires_at)
        except AccountingProtocolUnavailable:
            raise BudgetStateUnavailable() from None


def _by_scope(
    rows: Sequence[Mapping[str, object]], expected: Collection[str]
) -> dict[str, Mapping[str, object]]:
    """Reject a result with a duplicate or unrequested scope. A scope can be missing."""

    result = {str(row.get("scope_id")): row for row in rows}
    if len(result) != len(rows) or not result.keys() <= set(expected):
        raise BudgetStateUnavailable()
    return result


def _total(row: Mapping[str, object]) -> Decimal | BalanceUnavailableReason:
    try:
        return _money(row["spend"])
    except BudgetStateUnavailable:
        return BalanceUnavailableReason.INVALID


def _open_or_iso(value: datetime | None) -> str:
    """Send an open limit as an empty string, not as a null.

    Prisma types a list of only nulls as integers, and keeps that type for the
    prepared statement. A later page with a date then fails on the same connection.
    """

    return value.isoformat() if value is not None else ""


def _money(value: object) -> Decimal:
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError("invalid budget balance")
        return amount
    except (InvalidOperation, ValueError):
        raise BudgetStateUnavailable() from None


def _finite_limit(value: object) -> bool:
    if value is None:
        return False
    try:
        limit = Decimal(str(value))
        if limit.is_nan():
            raise ValueError("invalid budget limit")
        return 0 <= limit < Decimal("1e20")
    except (InvalidOperation, ValueError):
        raise BudgetStateUnavailable() from None


def _time(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise BudgetStateUnavailable() from None
    if not isinstance(value, datetime):
        raise BudgetStateUnavailable()
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
