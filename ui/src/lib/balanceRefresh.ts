import { useEffect, useState } from 'react';
import type { ApiKey } from './api';
import { nextBalanceRead, periodEnds, READ_ENDED_PERIOD_MS } from './apiKeySpend';

// A browser runs a timer with a longer delay immediately.
const MAX_TIMER_MS = 2 ** 31 - 1;

/** Run a function at a time that can be more than one timer away. Returns a function that cancels it. */
function runAt(time: number, run: () => void): () => void {
  let timer = 0;
  const wait = () => {
    const delay = time - Date.now();
    timer = delay > MAX_TIMER_MS ? window.setTimeout(wait, MAX_TIMER_MS) : window.setTimeout(run, delay);
  };
  wait();
  return () => window.clearTimeout(timer);
}

/**
 * Read the list again when a budget period ends, so an open page does not keep an old balance. The read
 * repeats until a new page arrives, because a read can fail. Give it a background read, so that an open
 * page does not keep an idle session signed in.
 *
 * Returns the time to show the balances for. It changes at the end of each period, before the new balance
 * arrives, so the page does not show the spend of the old period as the current spend.
 */
export function useBalanceRefresh(page: { data: ApiKey[]; native_balances?: boolean } | null, refetchInBackground: () => void): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const start = Date.now();
    setNow(start);
    if (!page) return;
    // A timer can run one millisecond before the clock shows its time.
    const cancelClocks = periodEnds(page.data, start).map((end) => runAt(end, () => setNow(Math.max(Date.now(), end))));
    let cancelRead = () => {};
    const readAt = (time: number) => {
      cancelRead = runAt(time, () => {
        refetchInBackground();
        readAt(Date.now() + READ_ENDED_PERIOD_MS);
      });
    };
    const delay = nextBalanceRead(page.data, start, page.native_balances);
    if (delay != null) readAt(start + delay);
    return () => {
      cancelClocks.forEach((cancel) => cancel());
      cancelRead();
    };
  }, [page, refetchInBackground]);
  return now;
}
