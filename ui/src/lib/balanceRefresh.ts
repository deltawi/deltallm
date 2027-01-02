import { useEffect, useRef, useState } from 'react';
import type { ApiKey } from './api';
import { nextBalanceRead, periodEnds, READ_ENDED_PERIOD_MS } from './apiKeySpend';

// A browser runs a timer with a longer delay immediately.
const MAX_TIMER_MS = 2 ** 31 - 1;
const MAX_READ_DELAY_MS = 300_000;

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

interface KeyList {
  data: { data: ApiKey[]; native_balances?: boolean } | null;
  error: unknown;
  loading: boolean;
  /** An open page must not keep an idle session signed in, so a timer starts a background read. */
  refetchInBackground: () => void;
}

/**
 * Read the list again when a budget period ends, so an open page does not keep an old balance. After a
 * failed read, the page tries again with a longer delay each time. There is no automatic read while the
 * list loads or while the browser tab is hidden.
 *
 * Returns the time to show the balances for. It changes at the end of each period, before the new balance
 * arrives, so the page does not show the spend of the old period as the current spend.
 */
export function useBalanceRefresh({ data: page, error, loading, refetchInBackground }: KeyList): number {
  const [now, setNow] = useState(() => Date.now());
  const nextRead = useRef<{ at: number | null; failures: number }>({ at: null, failures: 0 });

  useEffect(() => {
    const start = Date.now();
    setNow(start);
    if (!page) return;
    const delay = nextBalanceRead(page.data, start, page.native_balances);
    nextRead.current = { at: delay == null ? null : start + delay, failures: 0 };
    // A timer can run one millisecond before the clock shows its time.
    const cancelClocks = periodEnds(page.data, start, page.native_balances).map((end) => runAt(end, () => setNow(Math.max(Date.now(), end))));
    return () => cancelClocks.forEach((cancel) => cancel());
  }, [page]);

  useEffect(() => {
    const { at, failures } = nextRead.current;
    if (!page || loading || at == null) return;
    const retryAt = Date.now() + Math.min(READ_ENDED_PERIOD_MS * 2 ** failures, MAX_READ_DELAY_MS);
    const time = error ? Math.max(at, retryAt) : at;
    // A failed Retry long before the period ends does not change the next read.
    if (time !== at) nextRead.current = { at: time, failures: failures + 1 };
    let cancel = () => {};
    const schedule = () => {
      cancel();
      // A read that is late starts immediately when the tab is visible again.
      if (document.visibilityState === 'visible') cancel = runAt(time, refetchInBackground);
    };
    schedule();
    document.addEventListener('visibilitychange', schedule);
    return () => {
      cancel();
      document.removeEventListener('visibilitychange', schedule);
    };
  }, [page, error, loading, refetchInBackground]);

  return now;
}
