import type { TestContext } from 'node:test';
import { act, type ReactElement } from 'react';
import { createRoot } from 'react-dom/client';
import { JSDOM } from 'jsdom';
import { MemoryRouter } from 'react-router-dom';
import { AuthProvider } from '../src/lib/auth';

export const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

export const unavailable = () => json({ detail: 'Budget balances are temporarily unavailable' }, 503);

/** An older API version does not send `native_balances`. Use null for its response. */
export const keyPage = (data: unknown[], extra: { has_more?: boolean; native_balances?: boolean | null } = {}) => {
  const { has_more = false, native_balances = true } = extra;
  const page = { data, pagination: { total: data.length + (has_more ? 1 : 0), limit: 200, offset: 0, has_more } };
  return json(native_balances == null ? page : { ...page, native_balances });
};

// A controlled clock does not change this timer.
const realTimeout = setTimeout;

export const settle = () => act(async () => new Promise((resolve) => realTimeout(resolve, 10)));

/** Stop the clock of the page. Returns a function that moves it, so a slow test runner does not change the result. */
export const controlClock = (context: TestContext) => {
  context.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: Date.parse('2027-01-01T12:00:00Z') });
  return async (time: number) => {
    await act(async () => context.mock.timers.tick(time));
    await settle();
  };
};

export const pageText = () => document.body.textContent ?? '';

export const button = (label: string) => [...document.querySelectorAll('button')].find((item) => item.textContent?.trim() === label) as HTMLButtonElement;

export const click = async (label: string) => {
  await act(async () => button(label).click());
  await settle();
};

/** A response that the test holds until it calls `release`. */
export const held = () => {
  let release!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { release = resolve; });
  return { response, release: async (value: Response) => { await act(async () => release(value)); await settle(); } };
};

/** Render a page that reads `/ui/api/keys`. Each other read returns an empty list. */
export async function withKeyListPage(element: ReactElement, listKeys: (query: URLSearchParams, background: boolean) => Response | Promise<Response>, run: () => Promise<void>) {
  const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost', pretendToBeVisual: true });
  // The page uses the timers of its window. A controlled clock only replaces the global timers.
  dom.window.setTimeout = ((callback: () => void, delay?: number) => setTimeout(callback, delay)) as unknown as typeof dom.window.setTimeout;
  dom.window.clearTimeout = ((timer?: number) => clearTimeout(timer)) as typeof dom.window.clearTimeout;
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
  globalThis.fetch = async (input, init) => {
    const url = new URL(String(input), 'http://localhost');
    if (url.pathname === '/auth/me') {
      return json({ authenticated: true, auth_mode: 'session', account_id: 'admin', role: 'platform_admin' });
    }
    if (url.pathname === '/ui/api/keys') {
      return listKeys(url.searchParams, new Headers(init?.headers).get('X-DeltaLLM-Background') === '1');
    }
    return json({ data: [], pagination: { total: 0, limit: 500, offset: 0, has_more: false } });
  };
  const root = createRoot(document.getElementById('root')!);
  try {
    await act(async () => root.render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <AuthProvider>{element}</AuthProvider>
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
