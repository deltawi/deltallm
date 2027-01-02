import assert from 'node:assert/strict';
import test, { type TestContext } from 'node:test';
import { act, useEffect } from 'react';
import { createRoot } from 'react-dom/client';
import { JSDOM } from 'jsdom';
import type { ApiKey } from '../src/lib/api';
import { currentPeriodSpend } from '../src/lib/apiKeySpend';
import { useBalanceRefresh } from '../src/lib/balanceRefresh';
import { useApiList } from '../src/lib/hooks';

const DAY_MS = 86_400_000;

const START = Date.parse('2027-01-01T00:00:00Z');

const key = (spend: number, resetIn: number) =>
  ({ spend, budget_duration: '1mo', budget_reset_at: new Date(START + resetIn).toISOString() }) as ApiKey;

interface Read {
  signal: AbortSignal;
  background: boolean;
  answer: (keys: ApiKey[]) => Promise<void>;
  fail: () => Promise<void>;
}

interface Page {
  reads: Read[];
  /** The spend of each key. */
  shown: () => string | null;
  pass: (time: number) => Promise<void>;
  /** Check that the page waits this time, and no less, before the next read. */
  readAfter: (time: number) => Promise<Read>;
  setVisible: (visible: boolean) => Promise<void>;
  retry: () => Promise<void>;
}

/** Show native balances with a controlled clock. The test answers each read after the first. */
async function withBalances(context: TestContext, keys: ApiKey[], run: (page: Page) => Promise<void>) {
  context.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: START });
  const dom = new JSDOM('<div id="root"></div>', { pretendToBeVisual: true });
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

  const query = {};
  const reads: Read[] = [];
  const read = (_: object, signal: AbortSignal, background: boolean) =>
    new Promise<{ data: ApiKey[]; native_balances: boolean }>((resolve, reject) => {
      reads.push({
        signal,
        background,
        answer: (data) => act(async () => resolve({ data, native_balances: true })),
        fail: () => act(async () => reject(new Error('unavailable'))),
      });
    });
  let refetch = () => {};
  function Balances() {
    const list = useApiList(query, read);
    useEffect(() => { refetch = list.refetch; }, [list.refetch]);
    const now = useBalanceRefresh(list);
    return <>{list.data?.data.map((row) => currentPeriodSpend(row, now, true) ?? 'unknown').join(', ')}</>;
  }
  const pass = (time: number) => act(async () => context.mock.timers.tick(time));
  const container = dom.window.document.getElementById('root')!;
  const root = createRoot(container);
  try {
    await act(async () => root.render(<Balances />));
    await reads[0].answer(keys);
    await run({
      reads,
      shown: () => container.textContent,
      pass,
      readAfter: async (time) => {
        const count = reads.length;
        await pass(time - 1);
        assert.equal(reads.length, count);
        await pass(1);
        assert.equal(reads.length, count + 1);
        return reads[count];
      },
      retry: () => act(async () => refetch()),
      setVisible: (visible) => act(async () => {
        Object.defineProperty(dom.window.document, 'visibilityState', { configurable: true, value: visible ? 'visible' : 'hidden' });
        dom.window.document.dispatchEvent(new dom.window.Event('visibilitychange'));
      }),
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
  await withBalances(context, [key(4.5, 60 * DAY_MS)], async ({ reads, shown, pass, readAfter }) => {
    for (let day = 0; day < 59; day += 1) await pass(DAY_MS);
    assert.deepEqual([shown(), reads.length], ['4.5', 1]);
    await pass(DAY_MS);
    assert.deepEqual([shown(), reads.length], ['unknown', 1]);
    const read = await readAfter(1_000);
    assert.equal(read.background, true);
    await read.answer([key(0.25, 90 * DAY_MS)]);
    assert.equal(shown(), '0.25');
  });
});

test('each period end hides its spend, also while a read is slow', async (context) => {
  await withBalances(context, [key(4.5, 1_000), key(7, 3_000)], async ({ reads, shown, pass, readAfter }) => {
    await pass(1_000);
    assert.equal(shown(), 'unknown, 7');
    const read = await readAfter(1_000);
    await pass(1_000);
    assert.equal(shown(), 'unknown, unknown');
    // The timer does not start a second read, because that stops the first one.
    await pass(600_000);
    assert.deepEqual([reads.length, read.signal.aborted], [2, false]);
    await read.answer([key(0.5, DAY_MS), key(0.75, DAY_MS)]);
    assert.equal(shown(), '0.5, 0.75');
  });
});

test('a failed read repeats with a longer delay each time, until a new page arrives', async (context) => {
  await withBalances(context, [key(4.5, 1_000)], async ({ readAfter }) => {
    let read = await readAfter(2_000);
    for (const delay of [30_000, 60_000, 120_000, 240_000, 300_000, 300_000]) {
      await read.fail();
      read = await readAfter(delay);
    }
    // This answer still contains the ended period.
    await read.answer([key(4.5, 1_000)]);
    read = await readAfter(30_000);
    await read.fail();
    await readAfter(30_000);
  });
});

test('a failed retry before the period ends does not change the automatic reads', async (context) => {
  await withBalances(context, [key(4.5, DAY_MS)], async ({ reads, readAfter, retry }) => {
    for (const count of [2, 3]) {
      await retry();
      assert.deepEqual([reads.length, reads[count - 1].background], [count, false]);
      await reads[count - 1].fail();
    }
    await (await readAfter(DAY_MS + 1_000)).fail();
    await readAfter(30_000);
  });
});

test('a hidden tab does not read the list, and a late read starts when the tab is visible', async (context) => {
  await withBalances(context, [key(4.5, 1_000)], async ({ reads, shown, pass, readAfter, setVisible }) => {
    await setVisible(false);
    await pass(DAY_MS);
    assert.deepEqual([shown(), reads.length], ['unknown', 1]);
    await setVisible(true);
    await pass(0);
    assert.equal(reads.length, 2);
    await reads[1].fail();
    await pass(10_000);
    await setVisible(false);
    await setVisible(true);
    // The tab change does not make the delay after a failure shorter.
    await readAfter(20_000);
  });
});
