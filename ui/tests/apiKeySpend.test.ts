import assert from 'node:assert/strict';
import test from 'node:test';
import { countUnknownSpend, currentPeriodSpend, nextBalanceRead, periodEnds, periodSpendTotal } from '../src/lib/apiKeySpend';

test('spend of an ended period shows as zero until the gateway resets it', () => {
  const now = Date.parse('2026-10-17T12:00:00Z');
  assert.equal(currentPeriodSpend({ spend: 4.5, budget_duration: '1d', budget_reset_at: '2026-10-18T00:00:00+00:00' }, now), 4.5);
  assert.equal(currentPeriodSpend({ spend: 4.5, budget_duration: '1d', budget_reset_at: '2026-10-17T00:00:00+00:00' }, now, false), 0);
  assert.equal(currentPeriodSpend({ spend: 4.5, budget_duration: null, budget_reset_at: null }, now), 4.5);
  assert.equal(currentPeriodSpend({ spend: null, budget_duration: '1d', budget_reset_at: null }, now), null);

  const known = { spend: 4.5, budget_duration: null, budget_reset_at: null };
  const unknown = { ...known, spend: null };
  assert.deepEqual(periodSpendTotal([known, known], now), { spend: 9, unknown: 0 });
  assert.deepEqual(periodSpendTotal([known, unknown], now), { spend: 4.5, unknown: 1 });
  assert.deepEqual(periodSpendTotal([unknown, unknown], now), { spend: null, unknown: 2 });
  assert.deepEqual(periodSpendTotal([], now), { spend: 0, unknown: 0 });
});

test('a native balance is unknown after its period ends', () => {
  const now = Date.parse('2026-10-18T00:00:00.001Z');
  const ended = { spend: 4.5, budget_duration: '1d', budget_reset_at: '2026-10-18T00:00:00+00:00' };
  const current = { ...ended, budget_reset_at: '2026-10-19T00:00:00+00:00' };
  assert.equal(currentPeriodSpend(current, now, true), 4.5);
  assert.equal(currentPeriodSpend(ended, now, true), null);
  assert.deepEqual(periodSpendTotal([ended], now, true), { spend: null, unknown: 1 });
  assert.equal(countUnknownSpend([ended, current], now, true), 1);
  assert.equal(countUnknownSpend([ended, current], now, false), 0);
  // An older API version does not tell which balance it returns.
  assert.equal(currentPeriodSpend(ended, now), null);
  assert.equal(nextBalanceRead([ended], now), 30_000);
});

test('a native balance ends at its own reset time, also when the duration is from an earlier read', () => {
  const now = Date.parse('2026-10-17T23:59:00Z');
  const reset = Date.parse('2026-10-18T00:00:00Z');
  const edited = { spend: 0.6, budget_duration: null, budget_reset_at: '2026-10-18T00:00:00+00:00' };
  assert.equal(currentPeriodSpend(edited, now, true), 0.6);
  assert.equal(currentPeriodSpend(edited, reset, true), null);
  assert.equal(nextBalanceRead([edited], now, true), 61_000);
  assert.deepEqual(periodEnds([edited], now, true), [reset]);
  // An old counter without a duration has no period.
  assert.equal(currentPeriodSpend(edited, reset, false), 0.6);
  assert.equal(nextBalanceRead([edited], now, false), null);
});

test('the next balance read follows the first period that ends', () => {
  const now = Date.parse('2026-10-17T23:59:00Z');
  const daily = { spend: 1, budget_duration: '1d', budget_reset_at: '2026-10-18T00:00:00+00:00' };
  const monthly = { spend: 1, budget_duration: '1mo', budget_reset_at: '2026-12-17T00:00:00+00:00' };
  const ended = { ...daily, budget_reset_at: '2026-10-17T00:00:00+00:00' };
  assert.equal(nextBalanceRead([monthly, daily], now, true), 61_000);
  // A period that ended needs a new native balance. An old counter changes only with a request.
  assert.equal(nextBalanceRead([ended, daily], now, true), 30_000);
  assert.equal(nextBalanceRead([ended, daily], now, false), 61_000);
  assert.equal(nextBalanceRead([ended], now, false), null);
  assert.equal(nextBalanceRead([monthly], now, true), 60 * 86_400_000 + 61_000);
  assert.equal(nextBalanceRead([{ spend: null, budget_duration: '1d', budget_reset_at: null }], now, true), null);
  assert.equal(nextBalanceRead([], now, true), null);
});
