import { useEffect, useState } from 'react';
import type { ApiKey } from './api';
import { nextBalanceRead, READ_AFTER_RESET_MS } from './codingAgentSetup';

/**
 * Read the list again when a budget period ends, so an open page does not keep an old balance.
 *
 * Returns the time to show the balances for. It changes at the end of the period, before the new balance
 * arrives, so the page does not show the spend of the old period as the current spend.
 */
export function useBalanceRefresh(page: { data: ApiKey[]; native_balances?: boolean } | null, refetch: () => void): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const start = Date.now();
    setNow(start);
    if (!page) return;
    const delay = nextBalanceRead(page.data, start, page.native_balances);
    if (delay == null) return;
    const periodEnd = start + delay - READ_AFTER_RESET_MS;
    // A timer can run one millisecond before the clock shows its time.
    const clock = window.setTimeout(() => setNow(Math.max(Date.now(), periodEnd)), periodEnd - start);
    const read = window.setTimeout(refetch, delay);
    return () => {
      window.clearTimeout(clock);
      window.clearTimeout(read);
    };
  }, [page, refetch]);
  return now;
}
