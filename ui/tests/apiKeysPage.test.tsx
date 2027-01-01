import assert from 'node:assert/strict';
import test from 'node:test';
import ApiKeys from '../src/pages/ApiKeys';
import { button, click, keyPage, pageText, unavailable, withKeyListPage } from './keyListPage';

const key = (name: string, spend: number | null, maxBudget: number | null = 10) => ({
  token: `hash-of-${name}`, key_name: name, team_id: 'team-1', team_alias: 'Search', spend, max_budget: maxBudget,
  rpm_limit: null, tpm_limit: null, rph_limit: null, rpd_limit: null, tpd_limit: null, expires: null,
});

const withPage = (listKeys: (query: URLSearchParams) => Response, run: () => Promise<void>) => withKeyListPage(<ApiKeys />, listKeys, run);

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
  const list = (query: URLSearchParams) => (fail ? unavailable() : keyPage([key(query.get('my_keys') === 'true' ? 'my-key' : 'team-key', 4.5)]));
  await withPage(list, async () => {
    await click('My Keys');
    assert.ok(pageText().includes('my-key'));
    fail = true;
    await click('All Keys');
    assert.ok(pageText().includes('Could not load the API keys.') && !pageText().includes('my-key'));
    assert.equal(document.querySelectorAll('tbody button').length, 0);

    fail = false;
    await click('Retry');
    assert.ok(pageText().includes('team-key') && !pageText().includes('my-key'));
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
