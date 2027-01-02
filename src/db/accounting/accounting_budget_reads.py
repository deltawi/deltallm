"""Control-plane balances use native authority without legacy counter writes."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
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

_SOURCES = {
    AccountingScope.API_KEY: ("deltallm_verificationtoken", "token"),
    AccountingScope.USER: ("deltallm_usertable", "user_id"),
    AccountingScope.TEAM: ("deltallm_teamtable", "team_id"),
    AccountingScope.ORGANIZATION: ("deltallm_organizationtable", "organization_id"),
}


class BalanceUnavailableReason(StrEnum):
    """Fixed log values. They contain no scope identity or database text."""

    DATABASE = "database_unavailable"
    WINDOW_MISSING = "budget_window_missing"
    INVALID = "invalid_balance"
    # The request stopped before it read this scope.
    NOT_READ = "not_read"


@dataclass(frozen=True, slots=True)
class AccountingBudgetWindow:
    """Database values of a current budget window. Both are None when there is none."""

    committed: object
    ends_at: object


@dataclass(frozen=True, slots=True)
class AccountingBudgetBalance:
    scope_id: str
    spend: Decimal
    reset_at: datetime | None


@dataclass(frozen=True, slots=True)
class AccountingBudgetPage:
    """Each requested scope is in exactly one of these mappings."""

    balances: Mapping[str, AccountingBudgetBalance]
    unavailable: Mapping[str, BalanceUnavailableReason]


class AccountingBudgetReadRepository:
    """Read at most 500 authorized entities in two bounded control-pool calls.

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

        page = await self.read_page(scope, scope_ids)
        if page.unavailable:
            raise BudgetStateUnavailable()
        return page.balances

    async def read_page(
        self,
        scope: AccountingScope,
        scope_ids: Sequence[str],
        *,
        windows: Mapping[str, AccountingBudgetWindow] | None = None,
    ) -> AccountingBudgetPage:
        """Keep each readable balance when another scope has no known balance.

        ``windows`` replaces the current budget windows. A caller that selected its
        rows with these windows then gets balances that agree with that selection.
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
            window = (
                AccountingBudgetWindow(row["committed"], row["window_ends_at"])
                if windows is None
                else windows[scope_id]
            )
            try:
                if window.committed is not None:
                    reset = _time(window.ends_at)
                    balances[scope_id] = AccountingBudgetBalance(
                        scope_id,
                        _money(window.committed),
                        # A lifetime window is not a recurring reset date.
                        reset if row["budget_duration"] is not None else None,
                    )
                elif _finite_limit(row["max_budget"]):
                    # A finite policy without a current authority is unknown,
                    # not an unlimited or zero balance.
                    unavailable[scope_id] = BalanceUnavailableReason.WINDOW_MISSING
                    continue
                else:
                    period = budget_read_period(
                        row["budget_duration"],
                        _time(row["budget_reset_at"]),
                        row["metadata"],
                        now=now,
                    )
                    base = _money(row["legacy_spend"]) if period.legacy_current else Decimal(0)
                    balances[scope_id] = AccountingBudgetBalance(scope_id, base, period.ends_at)
                    pending[scope_id] = period
            except BudgetStateUnavailable:
                continue
            del unavailable[scope_id]
        if pending:
            failure: BalanceUnavailableReason | None = None
            totals: dict[str, Decimal] = {}
            try:
                totals = await self._totals(scope, pending, expires_at=expires_at)
            except BudgetStateUnavailable:
                failure = BalanceUnavailableReason.DATABASE
            for scope_id in pending:
                # A base without its projected usage is not a balance.
                base = balances.pop(scope_id)
                if scope_id in totals:
                    balances[scope_id] = replace(base, spend=base.spend + totals[scope_id])
                else:
                    unavailable[scope_id] = failure or BalanceUnavailableReason.INVALID
        return AccountingBudgetPage(balances, unavailable)

    async def _entities(
        self, scope: AccountingScope, scope_ids: Sequence[str], *, expires_at: float
    ) -> dict[str, Mapping[str, object]]:
        table, identity = _SOURCES[scope]
        soft_column = "e.soft_budget" if scope is AccountingScope.ORGANIZATION else "NULL"
        rows = await self._query(
            f"""
            SELECT e.{identity} AS scope_id,
                COALESCE(e.spend_exact,e.spend::numeric)::text AS legacy_spend,
                e.budget_duration,e.budget_reset_at,e.metadata,
                w.committed_exact::text AS committed,w.window_ends_at,
                {soft_column} AS soft_budget,e.max_budget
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
    ) -> dict[str, Decimal]:
        rows = await self._query(
            # The function reads rollups, so the cost does not increase with each request.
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
        totals: dict[str, Decimal] = {}
        for scope_id, row in _by_scope(rows, pending).items():
            try:
                totals[scope_id] = _money(row["spend"])
            except BudgetStateUnavailable:
                continue
        return totals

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
