import { useEffect } from 'react';
import type { ApiKey } from './api';
import { nextBalanceRead } from './codingAgentSetup';

/** Read the list again when a budget period ends, so an open page does not keep an old balance. */
export function useBalanceRefresh(page: { data: ApiKey[]; native_balances?: boolean } | null, refetch: () => void) {
  useEffect(() => {
    if (!page) return;
    const delay = nextBalanceRead(page.data, Date.now(), page.native_balances);
    if (delay == null) return;
    const timer = window.setTimeout(refetch, delay);
    return () => window.clearTimeout(timer);
  }, [page, refetch]);
}
