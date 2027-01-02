import assert from 'node:assert/strict';
import test from 'node:test';
import CodingAgentsAdmin from '../src/components/coding-agents/CodingAgentsAdmin';
import ConnectCodingAgent from '../src/components/coding-agents/ConnectCodingAgent';
import ApiKeys from '../src/pages/ApiKeys';
import { button, click, controlClock, held, json, keyPage, pageText, unavailable, withKeyListPage } from './keyListPage';

const DAY_MS = 86_400_000;

const key = (name: string, spend: number | null, maxBudget: number | null, resetIn = DAY_MS) => ({
  token: `hash-of-${name}`, key_name: name, team_id: 'team-1', team_alias: 'Search', spend, max_budget: maxBudget, expires: null,
  budget_duration: '1d', budget_reset_at: new Date(Date.now() + resetIn).toISOString(), coding_agent: { agent: 'codex' },
});

const pages = [<CodingAgentsAdmin />, <ConnectCodingAgent />];

const rows = () => [...document.querySelectorAll('tbody tr')].map((row) => row.textContent ?? '');

test('a zero budget is a limit, not "no limit"', async () => {
  const keys = [key('zero-known', 1.5, 0), key('zero-unknown', null, 0), key('uncapped', 1.5, null), key('uncapped-unknown', null, null)];
  await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys), async () => {
    const [zeroKnown, zeroUnknown, uncapped, uncappedUnknown] = rows();
    assert.ok(zeroKnown.includes('$1.50/ $0') && !zeroKnown.includes('no limit'));
    assert.ok(zeroUnknown.includes('Unavailable / $0'));
    assert.ok(uncapped.includes('$1.50 / no limit'));
    assert.ok(uncappedUnknown.includes('Unavailable / no limit'));
    assert.ok(pageText().includes('Today at least $3.00 · 2 without a spend value'));
  });
  await withKeyListPage(<ConnectCodingAgent />, () => keyPage(keys), async () => {
    assert.ok(pageText().includes('Today $1.50 / $0') && pageText().includes('Today unavailable / $0'));
  });
});

test('the total has a limit only when each key has a budget', async () => {
  const total = async (keys: unknown[], expected: RegExp) => {
    await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys), async () => assert.match(pageText(), expected));
  };
  await total([key('zero', 1, 0), key('capped', 2, 10)], /Today \$3\.00 of \$10\.00/);
  await total([key('zero', 1, 0)], /Today \$1\.00 of \$0\.00/);
  await total([key('uncapped', 1, null), key('zero', 1, 0), key('capped', 2, 10)], /Today \$4\.00(?! of)/);
});

test('the page names the keys that it contains when there are more pages', async () => {
  const keys = [
    key('first', 1, 10),
    key('second', 2, 10),
    { ...key('expired', 4, 10), expires: new Date(Date.now() - DAY_MS).toISOString() },
    { ...key('other', 8, 10), coding_agent: { agent: 'opencode' } },
  ];
  const filter = async (agent: string) => { await click('+ Agent'); await click(agent); };
  await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys, { has_more: true }), async () => {
    assert.ok(pageText().includes('Today $11.00 of $30.00 · 3 active in the first 4 keys'));
    await filter('Codex');
    assert.ok(pageText().includes('Today $3.00 of $20.00 · 2 active in the first 4 keys'));
  });
  await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys, { has_more: true }), async () => {
    await filter('Other');
    assert.ok(pageText().includes('No coding agent matches these filters in the first 4 keys.'));
  });
  await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys), async () => {
    assert.ok(pageText().includes('Today $11.00 of $30.00') && !pageText().includes('the first'));
    await filter('Other');
    assert.ok(pageText().includes('No coding agent matches these filters.'));
  });
});

test('the operator can read an unknown spend again when the key has no reset time', async () => {
  for (const element of pages) {
    let spend: number | null = null;
    const list = () => keyPage([{ ...key('stuck', spend, 10), budget_reset_at: null }]);
    await withKeyListPage(element, list, async () => {
      assert.ok(document.querySelector('[role="status"]')?.textContent?.includes('cannot read the spend of 1 key on this page'));
      spend = 2.25;
      await click('Retry');
      assert.ok(pageText().includes('$2.25') && !/unavailable/i.test(pageText()));
      assert.equal(button('Retry'), undefined);
    });
  }
});

test('a native balance of an ended period is unknown, and an old counter is zero', async () => {
  const keys = [key('ended', 4.5, 10, -1)];
  for (const element of pages) {
    let answer = keys;
    await withKeyListPage(element, () => keyPage(answer), async () => {
      assert.match(pageText(), /unavailable/i);
      assert.ok(!pageText().includes('$0.00') && !pageText().includes('$4.50'));
      assert.ok(document.querySelector('[role="status"]')?.textContent?.includes('cannot read the spend of 1 key on this page'));
      answer = [key('ended', 0.75, 10)];
      await click('Retry');
      assert.ok(pageText().includes('$0.75') && !/unavailable/i.test(pageText()));
      assert.equal(button('Retry'), undefined);
    });
    await withKeyListPage(element, () => keyPage(keys, { native_balances: false }), async () => {
      assert.ok(pageText().includes('$0.00') && !/unavailable/i.test(pageText()));
      assert.equal(button('Retry'), undefined);
    });
  }
});

test('an open page reads the new balance when the period ends', async (context) => {
  const pass = controlClock(context);
  for (const element of pages) {
    const ends = Date.now() + 60_000;
    const waiting = held();
    const list = () => (Date.now() < ends ? keyPage([key('daily', 4.5, 10, ends - Date.now())]) : waiting.response);
    await withKeyListPage(element, list, async () => {
      await pass(59_999);
      assert.ok(pageText().includes('$4.50'));
      // The old spend goes away at the end of the period, not when the new balance arrives.
      await pass(1);
      assert.ok(/unavailable/i.test(pageText()) && !pageText().includes('$4.50'));
      await pass(1_000);
      await waiting.release(keyPage([key('daily', 0.25, 10)]));
      assert.ok(pageText().includes('$0.25') && !/unavailable/i.test(pageText()));
    });
  }
});

test('a timer read does not count as user activity, and a retry does', async (context) => {
  const pass = controlClock(context);
  for (const element of [...pages, <ApiKeys />]) {
    const ends = Date.now() + 60_000;
    const reads: boolean[] = [];
    // After the period, the balance stays unknown, so the page offers a retry.
    const list = (_: URLSearchParams, background: boolean) => {
      reads.push(background);
      return keyPage([Date.now() < ends ? key('daily', 4.5, 10, ends - Date.now()) : { ...key('daily', null, 10), budget_reset_at: null }]);
    };
    await withKeyListPage(element, list, async () => {
      assert.ok(!reads.includes(true));
      await pass(61_000);
      assert.deepEqual(reads.slice(reads.indexOf(true)), [true]);
      await click('Retry');
      assert.deepEqual(reads.slice(reads.indexOf(true)), [true, false]);
    });
  }
});

test('a response of an older API version never shows an ended balance, and the page reads it again', async (context) => {
  const pass = controlClock(context);
  for (const element of [...pages, <ApiKeys />]) {
    let answer = () => keyPage([key('daily', 4.5, 10, -1)], { native_balances: null });
    await withKeyListPage(element, () => answer(), async () => {
      assert.ok(/unavailable/i.test(pageText()) && !pageText().includes('$0.00') && !pageText().includes('$4.50'));
      answer = () => keyPage([key('daily', 0.25, 10)]);
      await pass(30_000);
      assert.ok(pageText().includes('$0.25') && !/unavailable/i.test(pageText()));
    });
  }
});

test('a failed automatic read keeps the last keys and says so', async (context) => {
  const pass = controlClock(context);
  for (const element of [...pages, <ApiKeys />]) {
    let answer: () => Response | Promise<Response> = () => keyPage([key('ends-soon', 4.5, 10, 60_000), key('healthy', 7, 10)]);
    await withKeyListPage(element, () => answer(), async () => {
      const controls = document.querySelectorAll('button').length;
      answer = unavailable;
      await pass(61_000);
      assert.match(pageText(), /Could not refresh the API keys\. The list shows the last values\. Budget balances are temporarily unavailable/);
      assert.ok(pageText().includes('$7.00') && !pageText().includes('$4.50') && /unavailable \/ \$10/i.test(pageText()));
      // The page keeps each control of the keys, and adds one Retry.
      assert.equal(document.querySelectorAll('button').length, controls + 1);
      // The next automatic read is slow. The page still shows the last values, so it still says so.
      const waiting = held();
      answer = () => waiting.response;
      await pass(30_000);
      assert.ok(pageText().includes('The list shows the last values.') && pageText().includes('$7.00'));
      await waiting.release(keyPage([key('ends-soon', 0.25, 10), key('healthy', 7, 10)]));
      assert.ok(pageText().includes('$0.25') && !/Could not refresh|unavailable/i.test(pageText()));
    });
  }
});

test('a key with a changed budget duration does not keep the spend of its ended period', async (context) => {
  const pass = controlClock(context);
  for (const element of [...pages, <ApiKeys />]) {
    const edited = { ...key('edited', 4.5, 10, 60_000), budget_duration: null };
    let answer: () => Response | Promise<Response> = () => keyPage([edited, key('healthy', 7, 10)]);
    await withKeyListPage(element, () => answer(), async () => {
      assert.ok(pageText().includes('$4.50'));
      const waiting = held();
      answer = () => waiting.response;
      await pass(61_000);
      assert.ok(!pageText().includes('$4.50') && /unavailable \/ \$10/i.test(pageText()));
      await waiting.release(keyPage([key('edited', 0.25, 10), key('healthy', 7, 10)]));
      assert.ok(pageText().includes('$0.25'));
    });
  }
});

test('a denied read hides the keys and their actions, also during the next read', async (context) => {
  const pass = controlClock(context);
  for (const element of [...pages, <ApiKeys />]) {
    let answer: () => Response | Promise<Response> = () => keyPage([key('ends-soon', 4.5, 10, 60_000), key('healthy', 7, 10)]);
    await withKeyListPage(element, () => answer(), async () => {
      answer = () => json({ detail: 'Access denied' }, 403);
      await pass(61_000);
      assert.ok(pageText().includes('Could not load the API keys. Access denied') && !pageText().includes('$7.00'));
      const waiting = held();
      answer = () => waiting.response;
      await click('Retry');
      assert.ok(!pageText().includes('$7.00') && button('Revoke') === undefined);
      // A temporary failure after that does not give access to the old keys again.
      await waiting.release(unavailable());
      assert.ok(pageText().includes('Could not load the API keys.') && !pageText().includes('$7.00') && button('Revoke') === undefined);
      answer = () => keyPage([key('healthy', 7, 10)]);
      await click('Retry');
      assert.ok(pageText().includes('$7.00') && !pageText().includes('Could not'));
    });
  }
});

test('a failed read shows the error and a retry, not an empty page', async () => {
  for (const element of pages) {
    let fail = true;
    await withKeyListPage(element, () => (fail ? unavailable() : keyPage([key('daily', 4.5, 10)])), async () => {
      assert.ok(pageText().includes('Budget balances are temporarily unavailable'));
      assert.ok(!pageText().includes('No coding agents yet') && !pageText().includes('You have no agent keys yet.'));
      fail = false;
      await click('Retry');
      assert.ok(pageText().includes('$4.50'));
    });
  }
});
