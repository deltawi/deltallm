import assert from 'node:assert/strict';
import test from 'node:test';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { JSDOM } from 'jsdom';
import type { ApiKey } from '../src/lib/api';
import { currentPeriodSpend } from '../src/lib/apiKeySpend';
import { useBalanceRefresh } from '../src/lib/balanceRefresh';

const DAY_MS = 86_400_000;

test('a page waits for a period that ends after the longest browser timer', async (context) => {
  const start = Date.parse('2027-01-01T00:00:00Z');
  context.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: start });
  const dom = new JSDOM('<div id="root"></div>');
  const setTimer = (run: () => void, delay: number) => {
    assert.ok(delay <= 2 ** 31 - 1, 'A browser runs this timer immediately');
    return setTimeout(run, delay);
  };
  const values = {
    window: { setTimeout: setTimer, clearTimeout, event: undefined },
    document: dom.window.document,
    IS_REACT_ACT_ENVIRONMENT: true,
  };
  const previous = Object.getOwnPropertyDescriptors(globalThis) as Record<string, PropertyDescriptor>;
  for (const [name, value] of Object.entries(values)) Object.defineProperty(globalThis, name, { configurable: true, value });

  const key = { spend: 4.5, budget_duration: '1mo', budget_reset_at: new Date(start + 60 * DAY_MS).toISOString() } as ApiKey;
  const page = { data: [key], native_balances: true };
  let reads = 0;
  const refetch = () => { reads += 1; };
  function Page() {
    return <>{currentPeriodSpend(key, useBalanceRefresh(page, refetch), true) ?? 'unknown'}</>;
  }
  const container = dom.window.document.getElementById('root')!;
  const root = createRoot(container);
  const pass = (time: number) => act(async () => context.mock.timers.tick(time));
  try {
    await act(async () => root.render(<Page />));
    for (let day = 0; day < 59; day += 1) await pass(DAY_MS);
    assert.deepEqual([container.textContent, reads], ['4.5', 0]);
    await pass(DAY_MS);
    assert.deepEqual([container.textContent, reads], ['unknown', 0]);
    await pass(1_000);
    assert.equal(reads, 1);
  } finally {
    await act(async () => root.unmount());
    context.mock.timers.reset();
    dom.window.close();
    for (const name of Object.keys(values)) {
      if (previous[name]) Object.defineProperty(globalThis, name, previous[name]);
      else Reflect.deleteProperty(globalThis, name);
    }
  }
});
