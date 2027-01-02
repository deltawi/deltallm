import assert from 'node:assert/strict';
import test, { type TestContext } from 'node:test';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { JSDOM } from 'jsdom';
import type { ApiKey } from '../src/lib/api';
import { currentPeriodSpend } from '../src/lib/apiKeySpend';
import { useBalanceRefresh } from '../src/lib/balanceRefresh';

const DAY_MS = 86_400_000;

const START = Date.parse('2027-01-01T00:00:00Z');

const key = (spend: number, resetIn: number) =>
  ({ spend, budget_duration: '1mo', budget_reset_at: new Date(START + resetIn).toISOString() }) as ApiKey;

/** Render the spend of native balances with a controlled clock. No read returns a new page. */
async function withBalances(context: TestContext, data: ApiKey[], run: (page: { pass: (time: number) => Promise<void>; shown: () => [string | null, number] }) => Promise<void>) {
  context.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: START });
  const dom = new JSDOM('<div id="root"></div>');
  const setTimer = (callback: () => void, delay: number) => {
    assert.ok(delay <= 2 ** 31 - 1, 'A browser runs this timer immediately');
    return setTimeout(callback, delay);
  };
  const values = {
    window: { setTimeout: setTimer, clearTimeout, event: undefined },
    document: dom.window.document,
    IS_REACT_ACT_ENVIRONMENT: true,
  };
  const previous = Object.getOwnPropertyDescriptors(globalThis) as Record<string, PropertyDescriptor>;
  for (const [name, value] of Object.entries(values)) Object.defineProperty(globalThis, name, { configurable: true, value });

  const page = { data, native_balances: true };
  let reads = 0;
  const refetch = () => { reads += 1; };
  function Page() {
    const now = useBalanceRefresh(page, refetch);
    return <>{data.map((row) => currentPeriodSpend(row, now, true) ?? 'unknown').join(', ')}</>;
  }
  const container = dom.window.document.getElementById('root')!;
  const root = createRoot(container);
  try {
    await act(async () => root.render(<Page />));
    await run({
      pass: (time) => act(async () => context.mock.timers.tick(time)),
      shown: () => [container.textContent, reads],
    });
  } finally {
    await act(async () => root.unmount());
    context.mock.timers.reset();
    dom.window.close();
    for (const name of Object.keys(values)) {
      if (previous[name]) Object.defineProperty(globalThis, name, previous[name]);
      else Reflect.deleteProperty(globalThis, name);
    }
  }
}

test('a page waits for a period that ends after the longest browser timer', async (context) => {
  await withBalances(context, [key(4.5, 60 * DAY_MS)], async ({ pass, shown }) => {
    for (let day = 0; day < 59; day += 1) await pass(DAY_MS);
    assert.deepEqual(shown(), ['4.5', 0]);
    await pass(DAY_MS);
    assert.deepEqual(shown(), ['unknown', 0]);
    await pass(1_000);
    assert.deepEqual(shown(), ['unknown', 1]);
  });
});

test('each period end hides its spend when the read is slow or fails, and the read repeats', async (context) => {
  await withBalances(context, [key(4.5, 1_000), key(7, 3_000)], async ({ pass, shown }) => {
    await pass(1_000);
    assert.deepEqual(shown(), ['unknown, 7', 0]);
    await pass(1_000);
    assert.deepEqual(shown(), ['unknown, 7', 1]);
    await pass(1_000);
    assert.deepEqual(shown(), ['unknown, unknown', 1]);
    await pass(28_999);
    assert.equal(shown()[1], 1);
    await pass(1);
    assert.equal(shown()[1], 2);
  });
});
