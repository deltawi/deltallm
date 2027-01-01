import assert from 'node:assert/strict';
import test from 'node:test';
import CodingAgentsAdmin from '../src/components/coding-agents/CodingAgentsAdmin';
import ConnectCodingAgent from '../src/components/coding-agents/ConnectCodingAgent';
import { click, keyPage, pageText, settle, unavailable, withKeyListPage } from './keyListPage';

const DAY_MS = 86_400_000;

const key = (name: string, spend: number | null, maxBudget: number | null, resetIn = DAY_MS) => ({
  token: `hash-of-${name}`, key_name: name, team_id: 'team-1', team_alias: 'Search', spend, max_budget: maxBudget, expires: null,
  budget_duration: '1d', budget_reset_at: new Date(Date.now() + resetIn).toISOString(), coding_agent: { agent: 'codex' },
});

const rows = () => [...document.querySelectorAll('tbody tr')].map((row) => row.textContent ?? '');

test('a zero budget is a limit, not "no limit"', async () => {
  const keys = [key('zero-known', 1.5, 0), key('zero-unknown', null, 0), key('uncapped', 1.5, null), key('uncapped-unknown', null, null)];
  await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys), async () => {
    const [zeroKnown, zeroUnknown, uncapped, uncappedUnknown] = rows();
    assert.ok(zeroKnown.includes('$1.50/ $0') && !zeroKnown.includes('no limit'));
    assert.ok(zeroUnknown.includes('Unavailable / $0'));
    assert.ok(uncapped.includes('$1.50 / no limit'));
    assert.ok(uncappedUnknown.includes('Unavailable / no limit'));
    assert.ok(pageText().includes('Today at least $3.00 of $0.00'));
  });
  await withKeyListPage(<ConnectCodingAgent />, () => keyPage(keys), async () => {
    assert.ok(pageText().includes('Today $1.50 / $0') && pageText().includes('Today unavailable / $0'));
  });
});

test('the total names the keys that it contains when there are more pages', async () => {
  const keys = [key('first', 1, 10), key('second', 2, 10)];
  await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys, { has_more: true }), async () => {
    assert.ok(pageText().includes('First 2 keys today $3.00 of $20.00'));
  });
  await withKeyListPage(<CodingAgentsAdmin />, () => keyPage(keys), async () => {
    assert.ok(pageText().includes('Today $3.00 of $20.00') && !pageText().includes('First'));
  });
});

test('a native balance of an ended period is unknown, and an old counter is zero', async () => {
  const keys = [key('ended', 4.5, 10, -1)];
  for (const element of [<CodingAgentsAdmin />, <ConnectCodingAgent />]) {
    await withKeyListPage(element, () => keyPage(keys), async () => {
      assert.match(pageText(), /unavailable/i);
      assert.ok(!pageText().includes('$0.00') && !pageText().includes('$4.50'));
    });
    await withKeyListPage(element, () => keyPage(keys, { native_balances: false }), async () => {
      assert.ok(pageText().includes('$0.00') && !/unavailable/i.test(pageText()));
    });
  }
});

test('an open page reads the new balance when the period ends', async () => {
  for (const element of [<CodingAgentsAdmin />, <ConnectCodingAgent />]) {
    const ends = Date.now() + 300;
    const list = () => keyPage([Date.now() < ends ? key('daily', 4.5, 10, ends - Date.now()) : key('daily', 0.25, 10)]);
    await withKeyListPage(element, list, async () => {
      assert.ok(pageText().includes('$4.50'));
      for (let wait = 0; wait < 200 && !pageText().includes('$0.25'); wait += 1) await settle();
      assert.ok(pageText().includes('$0.25') && !pageText().includes('$4.50'));
    });
  }
});

test('a failed read shows the error and a retry, not an empty page', async () => {
  for (const element of [<CodingAgentsAdmin />, <ConnectCodingAgent />]) {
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
