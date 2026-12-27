import assert from 'node:assert/strict';
import test from 'node:test';
import {
  formatAmount,
  formatClock,
  formatCompactNumber,
  formatCredits,
  formatDate,
  formatDateTime,
  formatDuration,
  formatFactor,
  formatMonthDay,
  formatNumber,
  formatPercent,
  formatRelativeTime,
} from '../frontend/src/formatters.mjs';

const EPOCH_SECONDS = Date.UTC(2026, 11, 27, 13, 5, 9) / 1000;

test('formatNumber and formatAmount share zh-CN grouping and precision', () => {
  assert.equal(formatNumber(1234567.891), '1,234,567.891');
  assert.equal(formatNumber(12, { minimumFractionDigits: 2, maximumFractionDigits: 2 }), '12.00');
  assert.equal(formatNumber('0.000001'), '0.000001');
  assert.equal(formatNumber(null), '—');
  assert.equal(formatNumber('not-a-number'), '—');
  assert.equal(formatNumber('', { fallback: '0' }), '0');
  assert.equal(formatAmount(12), '12.00');
  assert.equal(formatAmount(0.123456789123), '0.12345679');
  assert.equal(formatAmount(null), '—');
  assert.equal(formatAmount(5, { minimumFractionDigits: 0, maximumFractionDigits: 2 }), '5');
});

test('compact, credits, factor and percent helpers are consistent', () => {
  assert.equal(formatCompactNumber(999), '999');
  assert.equal(formatCompactNumber(1500), '1.5K');
  assert.equal(formatCompactNumber(2500000), '2.5M');
  assert.equal(formatCompactNumber(0), '0');
  assert.equal(formatCompactNumber('bad'), '0');
  assert.equal(formatCredits(123456), '123,500');
  assert.equal(formatCredits(0.000123456), '0.000124');
  assert.equal(formatCredits(null), null);
  assert.equal(formatFactor(1.25), '1.25×');
  assert.equal(formatFactor(undefined), '—');
  assert.equal(formatPercent(12.34), '12.3%');
  assert.equal(formatPercent(null), '—');
});

test('date/time helpers normalize epoch, ISO and plain fields to Asia/Shanghai', () => {
  assert.equal(formatDateTime(EPOCH_SECONDS), '2026-12-27 21:05:09');
  assert.equal(formatDateTime(EPOCH_SECONDS, { seconds: false }), '2026-12-27 21:05');
  assert.equal(formatDateTime(EPOCH_SECONDS * 1000), '2026-12-27 21:05:09');
  assert.equal(formatDateTime('2026-12-27T13:05:09Z'), '2026-12-27 21:05:09');
  assert.equal(formatDateTime('2026-12-27 21:05:09', { seconds: false }), '2026-12-27 21:05');
  assert.equal(formatDateTime('bad'), '—');
  assert.equal(formatDate(EPOCH_SECONDS), '2026-12-27');
  assert.equal(formatDate('2026-12-27 21:05:09'), '2026-12-27');
  assert.equal(formatMonthDay('2026-12-27'), '12月27日');
  assert.equal(formatMonthDay(new Date(2026, 11, 27)), '12月27日');
  assert.equal(formatClock(EPOCH_SECONDS), '21:05:09');
  assert.equal(formatClock(EPOCH_SECONDS, { seconds: false }), '21:05');
  assert.equal(formatClock(null), '—');
});

test('duration and relative time helpers are deterministic', () => {
  assert.equal(formatDuration(0), '0 ms');
  assert.equal(formatDuration(999), '999 ms');
  assert.equal(formatDuration(1234), '1.23 s');
  assert.equal(formatDuration(12345, { precision: 1 }), '12.3 s');
  assert.equal(formatDuration(null), '—');

  const now = EPOCH_SECONDS * 1000;
  assert.equal(formatRelativeTime(EPOCH_SECONDS, { now }), '刚刚');
  assert.equal(formatRelativeTime(EPOCH_SECONDS, { now: now - 30_000 }), '即将');
  assert.equal(formatRelativeTime(EPOCH_SECONDS, { now: now + 30_000 }), '刚刚');
  assert.equal(formatRelativeTime(EPOCH_SECONDS, { now: now + 5 * 60_000 }), '5 分钟前');
  assert.equal(formatRelativeTime(EPOCH_SECONDS, { now: now - 2 * 3_600_000 }), '2 小时后');
  assert.equal(formatRelativeTime(EPOCH_SECONDS, { now: now + 3 * 86_400_000 }), '3 天前');
  assert.equal(formatRelativeTime(EPOCH_SECONDS, { now: now + 40 * 86_400_000 }), '2026-12-27');
  assert.equal(formatRelativeTime('bad', { now }), '—');
});
