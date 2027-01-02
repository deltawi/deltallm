"""Apply native balances only after the endpoint has authorized its rows."""

from collections import Counter
from collections.abc import Sequence
from typing import Any
import asyncio
import logging

from fastapi import HTTPException, Request

from src.billing.accounting.accounting_protocol import AccountingScope
from src.db.accounting.accounting_budget_reads import (
    AccountingBudgetPage,
    AccountingBudgetReadRepository,
    BalanceUnavailableReason,
)

logger = logging.getLogger(__name__)

_IDENTITIES = {
    AccountingScope.API_KEY: "token",
    AccountingScope.USER: "user_id",
    AccountingScope.TEAM: "team_id",
    AccountingScope.ORGANIZATION: "organization_id",
}


async def apply_accounting_balances(
    request: Request,
    rows: Sequence[dict[str, Any]],
    scope: AccountingScope,
    *,
    allow_unavailable: bool = False,
    known: AccountingBudgetPage | None = None,
) -> None:
    """Replace the legacy counters in ``rows`` with native balances.

    One unknown balance fails the request with HTTP 503. A list that sets
    ``allow_unavailable`` keeps all rows instead. An unknown balance is then
    ``None``, never zero and never the old legacy counter. ``known`` contains the
    results, also the unknown balances, that the list already used to sort or filter
    ``rows``. They are not read again.
    """
    repository = getattr(request.app.state, "accounting_budget_reads", None)
    if repository is None or not rows:
        return
    if not isinstance(repository, AccountingBudgetReadRepository):
        raise RuntimeError("accounting budget read owner is invalid")
    identity = _IDENTITIES[scope]
    known = known or AccountingBudgetPage({}, {})
    balances = dict(known.balances)
    requested = dict.fromkeys(str(row[identity]) for row in rows)
    ids = [
        scope_id
        for scope_id in requested
        if scope_id not in known.balances and scope_id not in known.unavailable
    ]
    unavailable = {
        **known.unavailable,
        **dict.fromkeys(ids, BalanceUnavailableReason.NOT_READ),
    }
    try:
        async with asyncio.timeout(2.5):
            # Legacy organization/team listings are not paged. Each read is
            # bounded, and the complete response still has one time budget.
            for offset in range(0, len(ids), 500):
                page_ids = ids[offset : offset + 500]
                unavailable.update(dict.fromkeys(page_ids, BalanceUnavailableReason.DATABASE))
                page = await repository.read_page(scope, page_ids, partial=allow_unavailable)
                balances.update(page.balances)
                unavailable.update(page.unavailable)
                for scope_id in page.balances:
                    del unavailable[scope_id]
                if page.unavailable and not allow_unavailable:
                    break
    except TimeoutError:
        pass
    if unavailable:
        # The reason separates a slow database from a budget window that did
        # not renew. Identities stay out of the log.
        reasons = Counter(reason.value for reason in unavailable.values())
        logger.warning(
            "Budget balances unavailable: scope=%s requested=%d %s",
            scope.value,
            len(requested),
            " ".join(f"{reason}={count}" for reason, count in sorted(reasons.items())),
        )
        if not allow_unavailable:
            raise HTTPException(
                status_code=503, detail="Budget balances are temporarily unavailable"
            )
    for row in rows:
        value = balances.get(str(row[identity]))
        # Existing admin contracts expose money as JSON numbers.
        row["spend"] = float(value.spend) if value is not None else None
        if "budget_reset_at" in row:
            row["budget_reset_at"] = value.reset_at if value is not None else None
