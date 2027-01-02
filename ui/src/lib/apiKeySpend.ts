import type { ApiKey } from './api';

/** Shown when the gateway returns a null spend. An unknown balance is never shown as $0. */
export const SPEND_UNAVAILABLE_HELP = 'The gateway cannot read the spend of this key now. The other keys are not affected.';

/** Used part of a budget, from 0 to 100. A budget of zero permits no spend, so it is always used up. */
export function budgetUsedPercent(spend: number, maxBudget: number): number {
  return maxBudget > 0 ? Math.min(100, (spend / maxBudget) * 100) : 100;
}

type PeriodBalance = Pick<ApiKey, 'spend' | 'budget_duration' | 'budget_reset_at'>;

/**
 * End of the period of the spend, or NaN for no end.
 *
 * The reset time of a native balance comes from the read of its spend. The duration comes from an earlier
 * read, so an edit between the two reads can make them different.
 */
const resetTime = (key: PeriodBalance, nativeBalances?: boolean) => (
  key.budget_reset_at && (nativeBalances || key.budget_duration) ? Date.parse(key.budget_reset_at) : Number.NaN
);

/** Number of keys that a page shows without a spend. This includes a native balance of an ended period. */
export function countUnknownSpend(rows: PeriodBalance[], now = Date.now(), nativeBalances?: boolean): number {
  return rows.filter((row) => currentPeriodSpend(row, now, nativeBalances) == null).length;
}

/** Sum of the known spend. It is null when every key has an unknown spend, and partial when `unknown` is not 0. */
export function periodSpendTotal(rows: PeriodBalance[], now = Date.now(), nativeBalances?: boolean): { spend: number | null; unknown: number } {
  const known = rows.map((row) => currentPeriodSpend(row, now, nativeBalances)).filter((spend) => spend != null);
  const unknown = countUnknownSpend(rows, now, nativeBalances);
  return { spend: unknown > 0 && known.length === 0 ? null : known.reduce((sum, spend) => sum + spend, 0), unknown };
}

/**
 * Spend in the current budget period, or null when it is unknown.
 *
 * An older counter keeps the spend of an ended period until the next request resets it. The spend is then
 * zero. A native balance is only for the period that it was read in. After that period, the spend is unknown.
 * An older API version does not tell which of the two it returns. The spend is then unknown too.
 */
export function currentPeriodSpend(key: PeriodBalance, now = Date.now(), nativeBalances?: boolean): number | null {
  if (key.spend == null) return null;
  if (resetTime(key, nativeBalances) <= now) return nativeBalances === false ? 0 : null;
  return Number(key.spend) || 0;
}

const READ_AFTER_RESET_MS = 1_000;
/** First delay before the page reads the list again after a failure, or for a period that already ended. */
export const READ_ENDED_PERIOD_MS = 30_000;

/** Times after now at which a budget period ends. */
export function periodEnds(rows: PeriodBalance[], now = Date.now(), nativeBalances?: boolean): number[] {
  return [...new Set(rows.map((row) => resetTime(row, nativeBalances)))].filter((reset) => reset > now);
}

/** Delay until the balances must be read again because a budget period ends, or null for no read. */
export function nextBalanceRead(rows: PeriodBalance[], now = Date.now(), nativeBalances?: boolean): number | null {
  const delays = periodEnds(rows, now, nativeBalances).map((reset) => reset - now + READ_AFTER_RESET_MS);
  // The period ended before the response arrived, or the browser clock is ahead.
  if (nativeBalances !== false && rows.some((row) => resetTime(row, nativeBalances) <= now)) delays.push(READ_ENDED_PERIOD_MS);
  return delays.length > 0 ? Math.min(...delays) : null;
}
