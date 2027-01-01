import assert from 'node:assert/strict';
import test from 'node:test';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { JSDOM } from 'jsdom';
import { MemoryRouter } from 'react-router-dom';
import { AuthProvider } from '../src/lib/auth';
import ApiKeys from '../src/pages/ApiKeys';

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

const key = (name: string, spend: number | null, maxBudget: number | null = 10) => ({
  token: `hash-of-${name}`, key_name: name, team_id: 'team-1', team_alias: 'Search', spend, max_budget: maxBudget,
  rpm_limit: null, tpm_limit: null, rph_limit: null, rpd_limit: null, tpd_limit: null, expires: null,
});

async function withPage(listKeys: () => Response, run: () => Promise<void>) {
  const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost' });
  Object.defineProperty(dom.window.HTMLElement.prototype, 'attachEvent', { configurable: true, value() {} });
  Object.defineProperty(dom.window.HTMLElement.prototype, 'detachEvent', { configurable: true, value() {} });
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  const values = {
    window: dom.window,
    document: dom.window.document,
    HTMLElement: dom.window.HTMLElement,
    KeyboardEvent: dom.window.KeyboardEvent,
    localStorage: dom.window.localStorage,
    IS_REACT_ACT_ENVIRONMENT: true,
    requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(() => callback(0), 0),
  };
  for (const [name, value] of Object.entries(values)) Object.defineProperty(globalThis, name, { configurable: true, value });
  const previousFetch = globalThis.fetch;
  globalThis.fetch = async (input) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/auth/me') {
      return json({ authenticated: true, auth_mode: 'session', account_id: 'admin', role: 'platform_admin' });
    }
    if (url.pathname === '/ui/api/keys') return listKeys();
    return json({ data: [], pagination: { total: 0, limit: 500, offset: 0, has_more: false } });
  };
  const root = createRoot(document.getElementById('root')!);
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={['/keys']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <AuthProvider><ApiKeys /></AuthProvider>
      </MemoryRouter>,
    ));
    await settle();
    await run();
  } finally {
    await act(async () => root.unmount());
    globalThis.fetch = previousFetch;
    dom.window.close();
    for (const name of Object.keys(values)) {
      if (previous[name]) Object.defineProperty(globalThis, name, previous[name]);
      else Reflect.deleteProperty(globalThis, name);
    }
  }
}

const settle = () => act(async () => new Promise((resolve) => setTimeout(resolve, 10)));
const text = () => document.body.textContent ?? '';
const page = (data: unknown[]) => json({ data, pagination: { total: data.length, limit: 10, offset: 0, has_more: false } });

const retryButton = () => [...document.querySelectorAll('button')].find((item) => item.textContent?.trim() === 'Retry') as HTMLButtonElement;

test('a key with an unknown spend stays in the list and never shows $0', async () => {
  const keys = [key('capped', null), key('uncapped', null, null), key('zero-cap', null, 0), key('healthy', 4.5), key('healthy-uncapped', 4.5, null)];
  await withPage(() => page(keys), async () => {
    const rows = [...document.querySelectorAll('tbody tr')].map((row) => row.textContent ?? '');
    assert.equal(rows.length, 5);
    assert.ok(rows[0].includes('capped') && rows[0].includes('Unavailable / $10'));
    assert.ok(rows[1].includes('uncapped') && rows[1].includes('Unavailable / No limit'));
    assert.ok(rows[2].includes('zero-cap') && rows[2].includes('Unavailable / $0'));
    assert.ok(rows[3].includes('healthy') && rows[3].includes('$4.50'));
    assert.ok(!rows[4].includes('Unavailable'));
    // The mobile list is a second renderer of the same rows.
    assert.equal(text().match(/Unavailable/g)?.length, 6);
  });
});

test('the operator can read an unknown spend again without a page reload', async () => {
  let spend: number | null = null;
  await withPage(() => page([key('stuck', spend)]), async () => {
    assert.ok(document.querySelector('[role="status"]')?.textContent?.includes('cannot read the spend of 1 key on this page'));
    spend = 2.25;
    await act(async () => retryButton().click());
    await settle();
    assert.ok(text().includes('$2.25') && !text().includes('Unavailable'));
    assert.equal(retryButton(), undefined);
  });
});

test('a failed list shows the error and a retry, not an empty list', async () => {
  let fail = true;
  await withPage(() => (fail ? json({ detail: 'Budget balances are temporarily unavailable' }, 503) : page([key('healthy', 4.5)])), async () => {
    const alert = document.querySelector('[role="alert"]');
    assert.ok(alert?.textContent?.includes('Could not load the API keys. Budget balances are temporarily unavailable'));
    assert.ok(!text().includes('No API keys created yet'));
    fail = false;
    await act(async () => retryButton().click());
    await settle();
    assert.equal(document.querySelector('[role="alert"]'), null);
    assert.ok(text().includes('healthy'));
  });
});
