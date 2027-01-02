import assert from 'node:assert/strict';
import test from 'node:test';
import ApiKeys from '../src/pages/ApiKeys';
import { button, click, controlClock, held, keyPage, pageText, unavailable, withKeyListPage } from './keyListPage';

const key = (name: string, spend: number | null, maxBudget: number | null = 10) => ({
  token: `hash-of-${name}`, key_name: name, team_id: 'team-1', team_alias: 'Search', spend, max_budget: maxBudget,
  rpm_limit: null, tpm_limit: null, rph_limit: null, rpd_limit: null, tpd_limit: null, expires: null,
});

const withPage = (listKeys: (query: URLSearchParams, background: boolean) => Response | Promise<Response>, run: () => Promise<void>) => withKeyListPage(<ApiKeys />, listKeys, run);

test('a key with an unknown spend stays in the list and never shows $0', async () => {
  const keys = [key('capped', null), key('uncapped', null, null), key('zero-cap', null, 0), key('healthy', 4.5), key('healthy-uncapped', 4.5, null)];
  await withPage(() => keyPage(keys), async () => {
    const rows = [...document.querySelectorAll('tbody tr')].map((row) => row.textContent ?? '');
    assert.equal(rows.length, 5);
    assert.ok(rows[0].includes('capped') && rows[0].includes('Unavailable / $10'));
    assert.ok(rows[1].includes('uncapped') && rows[1].includes('Unavailable / No limit'));
    assert.ok(rows[2].includes('zero-cap') && rows[2].includes('Unavailable / $0'));
    assert.ok(rows[3].includes('healthy') && rows[3].includes('$4.50'));
    assert.ok(!rows[4].includes('Unavailable'));
    // The mobile list is a second renderer of the same rows.
    assert.equal(pageText().match(/Unavailable/g)?.length, 6);
  });
});

test('the table and the mobile list draw the same budget bar', async () => {
  const keys = [key('zero-cap', 0, 0), key('zero-cap-used', 4.5, 0), key('half', 5), key('high', 8), key('over', 12)];
  await withPage(() => keyPage(keys), async () => {
    const bars = (selector: string) => [...document.querySelectorAll<HTMLElement>(selector)]
      .filter((bar) => bar.style.width).map((bar) => [bar.style.width, bar.className.match(/bg-\w+/)?.[0]]);
    const expected = [['100%', 'bg-red'], ['100%', 'bg-red'], ['50%', 'bg-blue'], ['80%', 'bg-yellow'], ['100%', 'bg-red']];
    assert.deepEqual(bars('tbody div'), expected);
    assert.deepEqual(bars('[class="md:hidden"] div'), expected);
  });
});

test('the operator can read an unknown spend again without a page reload', async () => {
  let spend: number | null = null;
  await withPage(() => keyPage([key('stuck', spend)]), async () => {
    assert.ok(document.querySelector('[role="status"]')?.textContent?.includes('cannot read the spend of 1 key on this page'));
    spend = 2.25;
    await click('Retry');
    assert.ok(pageText().includes('$2.25') && !pageText().includes('Unavailable'));
    assert.equal(button('Retry'), undefined);
  });
});

test('both lists show a native balance only for its budget period', async (context) => {
  const pass = controlClock(context);
  const daily = (spend: number, reset: number) => ({ ...key('daily', spend), budget_duration: '1d', budget_reset_at: new Date(reset).toISOString() });
  const shown = (text: string) => [document.querySelector('tbody'), document.querySelector('[class="md:hidden"]')].map((list) => list?.textContent?.includes(text));
  const both = [true, true];
  const none = [false, false];
  // The period ended before the response arrived.
  let answer = daily(4.5, Date.now() - 1);
  await withPage(() => keyPage([answer]), async () => {
    assert.deepEqual([shown('Unavailable'), shown('$4.50')], [both, none]);
    assert.ok(document.querySelector('[role="status"]')?.textContent?.includes('cannot read the spend of 1 key on this page'));
    answer = daily(0.75, Date.now() + 86_400_000);
    await click('Retry');
    assert.deepEqual([shown('Unavailable'), shown('$0.75'), button('Retry')], [none, both, undefined]);
  });
  await withPage(() => keyPage([daily(4.5, Date.now() - 1)], { native_balances: false }), async () => {
    assert.deepEqual([shown('Unavailable'), shown('$4.50'), button('Retry')], [none, both, undefined]);
  });
  // The period ends while the page is open.
  const ends = Date.now() + 60_000;
  const waiting = held();
  await withPage(() => (Date.now() < ends ? keyPage([daily(4.5, ends)]) : waiting.response), async () => {
    await pass(59_999);
    assert.deepEqual(shown('$4.50'), both);
    await pass(1);
    assert.deepEqual([shown('Unavailable'), shown('$4.50')], [both, none]);
    await pass(1_000);
    await waiting.release(keyPage([daily(0.25, Date.now() + 86_400_000)]));
    assert.deepEqual([shown('Unavailable'), shown('$0.25')], [none, both]);
  });
});

test('a failed list shows the error and a retry, not an empty list', async () => {
  let fail = true;
  await withPage(() => (fail ? unavailable() : keyPage([key('healthy', 4.5)])), async () => {
    const alert = document.querySelector('[role="alert"]');
    assert.ok(alert?.textContent?.includes('Could not load the API keys. Budget balances are temporarily unavailable'));
    assert.ok(!pageText().includes('No API keys created yet'));
    fail = false;
    await click('Retry');
    assert.equal(document.querySelector('[role="alert"]'), null);
    assert.ok(pageText().includes('healthy'));
  });
});

test('a failed list never shows the keys of other filters', async () => {
  let fail = false;
  let waiting: ReturnType<typeof held> | null = null;
  const names = (query: URLSearchParams) => keyPage([key(query.get('my_keys') === 'true' ? 'my-key' : 'team-key', 4.5)]);
  const list = (query: URLSearchParams) => (waiting ? waiting.response : fail ? unavailable() : names(query));
  await withPage(list, async () => {
    await click('My Keys');
    assert.ok(pageText().includes('my-key'));
    fail = true;
    await click('All Keys');
    assert.ok(pageText().includes('Could not load the API keys.') && !pageText().includes('my-key'));
    assert.equal(document.querySelectorAll('tbody button').length, 0);

    // The table and the mobile list also hide those keys while the page reads the list again.
    waiting = held();
    await click('Retry');
    assert.ok(!pageText().includes('Could not load the API keys.') && !pageText().includes('my-key'));
    await waiting.release(names(new URLSearchParams()));
    assert.ok(pageText().includes('team-key') && !pageText().includes('my-key'));

    waiting = held();
    await click('My Keys');
    assert.ok(!pageText().includes('team-key') && !pageText().includes('No API keys'));
  });
});

test('a filter change after a timer read counts as user activity', async (context) => {
  const pass = controlClock(context);
  const ends = Date.now() + 60_000;
  const reads: boolean[] = [];
  const daily = () => ({ ...key('daily', 4.5), budget_duration: '1d', budget_reset_at: new Date(Date.now() < ends ? ends : ends + 86_400_000).toISOString() });
  await withPage((_, background) => { reads.push(background); return keyPage([daily()]); }, async () => {
    assert.ok(!reads.includes(true));
    await pass(61_000);
    assert.deepEqual(reads.slice(reads.indexOf(true)), [true]);
    await click('All Keys');
    assert.deepEqual(reads.slice(reads.indexOf(true)), [true, false]);
  });
});

test('a failed refresh of the same list keeps the last values and says so', async () => {
  let fail = false;
  await withPage(() => (fail ? unavailable() : keyPage([key('stuck', null), key('healthy', 4.5)])), async () => {
    fail = true;
    await click('Retry');
    assert.ok(pageText().includes('Could not refresh the API keys. The list shows the last values.'));
    assert.ok(pageText().includes('healthy') && pageText().includes('$4.50'));
  });
});
