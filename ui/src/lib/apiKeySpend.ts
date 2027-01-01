/** Shown when the gateway returns a null spend. An unknown balance is never shown as $0. */
export const SPEND_UNAVAILABLE_HELP = 'The gateway cannot read the spend of this key now. The other keys are not affected.';

/** Used part of a budget, from 0 to 100. A budget of zero permits no spend, so it is always used up. */
export function budgetUsedPercent(spend: number, maxBudget: number): number {
  return maxBudget > 0 ? Math.min(100, (spend / maxBudget) * 100) : 100;
}

export function countUnknownSpend(rows: { spend: number | null }[]): number {
  return rows.filter((row) => row.spend == null).length;
}
