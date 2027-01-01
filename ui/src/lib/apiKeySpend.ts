import type { ApiKey } from './api';

/** Shown when the gateway returns a null spend. An unknown balance is never shown as $0. */
export const SPEND_UNAVAILABLE_HELP = 'The gateway cannot read the spend of this key now. The other keys are not affected.';

/** Used part of a budget, from 0 to 100. A budget of zero permits no spend, so it is always used up. */
export function budgetUsedPercent(spend: number, maxBudget: number): number {
  return maxBudget > 0 ? Math.min(100, (spend / maxBudget) * 100) : 100;
}

export function countUnknownSpend(rows: { spend: number | null }[]): number {
  return rows.filter((row) => row.spend == null).length;
}

type PeriodBalance = Pick<ApiKey, 'spend' | 'budget_duration' | 'budget_reset_at'>;

const resetTime = (key: PeriodBalance) => (key.budget_duration && key.budget_reset_at ? Date.parse(key.budget_reset_at) : Number.NaN);

/** Sum of the known spend. It is null when every key has an unknown spend, and partial when `unknown` is not 0. */
export function periodSpendTotal(rows: PeriodBalance[], now = Date.now(), nativeBalances = false): { spend: number | null; unknown: number } {
  const known = rows.map((row) => currentPeriodSpend(row, now, nativeBalances)).filter((spend) => spend != null);
  const unknown = rows.length - known.length;
  return { spend: unknown > 0 && known.length === 0 ? null : known.reduce((sum, spend) => sum + spend, 0), unknown };
}

/**
 * Spend in the current budget period, or null when it is unknown.
 *
 * An older counter keeps the spend of an ended period until the next request resets it. The spend is then
 * zero. A native balance is only for the period that it was read in. After that period, the spend is unknown.
 */
export function currentPeriodSpend(key: PeriodBalance, now = Date.now(), nativeBalances = false): number | null {
  if (key.spend == null) return null;
  if (resetTime(key) <= now) return nativeBalances ? null : 0;
  return Number(key.spend) || 0;
}

export const READ_AFTER_RESET_MS = 1_000;
const READ_ENDED_PERIOD_MS = 30_000;

/** Delay until the balances must be read again because a budget period ends, or null for no read. */
export function nextBalanceRead(rows: PeriodBalance[], now = Date.now(), nativeBalances = false): number | null {
  const resets = rows.map(resetTime).filter((reset) => Number.isFinite(reset));
  const delays = resets.filter((reset) => reset > now).map((reset) => reset - now + READ_AFTER_RESET_MS);
  // The period ended before the response arrived, or the browser clock is ahead.
  if (nativeBalances && delays.length < resets.length) delays.push(READ_ENDED_PERIOD_MS);
  return delays.length > 0 ? Math.min(...delays) : null;
}
