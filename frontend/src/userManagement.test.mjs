import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_VIEWER_PERMISSIONS,
  filterAndSortUsers,
  formatRelativeActive,
  formatUserTokens,
  isCustomViewerPerms,
  parseCnDateTimeMs,
  splitDateTime,
  summarizeUsers,
} from './userManagement.mjs';

const sampleUsers = [
  {
    id: 1,
    username: 'od01',
    email: '',
    role: 'superadmin',
    permissions: ['accounts:read', 'accounts:create', 'keys:manage', 'users:manage'],
    enabled: true,
    content_audit: 'active',
    balance_od: 9989.52,
    created_at: '2026-12-15 20:26:29',
    last_active_at: '2026-12-29 14:40:00',
    today_requests: 5,
    today_tokens: 215000,
    today_cost_od: 0.065,
    total_requests: 120,
    total_tokens: 15000000,
    total_cost_od: 1.5,
  },
  {
    id: 5,
    username: 'HY05860',
    email: '1584800755@qq.com',
    role: 'viewer',
    permissions: ['accounts:read', 'keys:manage'],
    enabled: true,
    content_audit: 'pending',
    balance_od: 40.96,
    created_at: '2026-12-24 13:03:43',
    last_active_at: '2026-12-29 14:35:00',
    today_requests: 269,
    today_tokens: 53916744,
    today_cost_od: 1.0477,
    total_requests: 1043,
    total_tokens: 132208998,
    total_cost_od: 2.4568,
  },
  {
    id: 7,
    username: 'custom_ops',
    email: 'ops@example.com',
    role: 'viewer',
    permissions: ['accounts:read', 'accounts:create', 'keys:manage'],
    enabled: false,
    content_audit: 'off',
    balance_od: 0,
    created_at: '2026-12-28 09:00:00',
    last_active_at: '',
    today_requests: 0,
    today_tokens: 0,
    today_cost_od: 0,
    total_requests: 0,
    total_tokens: 0,
    total_cost_od: 0,
  },
];

test('isCustomViewerPerms detects non-default viewer permissions and ignores superadmin', () => {
  assert.equal(isCustomViewerPerms(sampleUsers[0], DEFAULT_VIEWER_PERMISSIONS), false);
  assert.equal(isCustomViewerPerms(sampleUsers[1], DEFAULT_VIEWER_PERMISSIONS), false);
  assert.equal(isCustomViewerPerms(sampleUsers[2], DEFAULT_VIEWER_PERMISSIONS), true);
  assert.equal(
    isCustomViewerPerms({ role: 'viewer', permissions: ['keys:manage', 'accounts:read'] }, DEFAULT_VIEWER_PERMISSIONS),
    false,
  );
  assert.equal(
    isCustomViewerPerms({ role: 'viewer', permissions: ['accounts:read'] }, DEFAULT_VIEWER_PERMISSIONS),
    true,
  );
});

test('formatRelativeActive formats Beijing timestamps accurately', () => {
  const now = parseCnDateTimeMs('2026-12-29 14:45:00');
  assert.equal(formatRelativeActive('', now).label, '从未活跃');
  assert.deepEqual(
    { label: formatRelativeActive('2026-12-29 14:44:30', now).label, live: formatRelativeActive('2026-12-29 14:44:30', now).live },
    { label: '刚刚', live: true },
  );
  const mins = formatRelativeActive('2026-12-29 14:35:00', now);
  assert.equal(mins.label, '10 分钟前');
  assert.equal(mins.live, true);
  const hours = formatRelativeActive('2026-12-29 10:15:00', now);
  assert.equal(hours.label, '4 小时前');
  assert.equal(hours.live, false);
  const yest = formatRelativeActive('2026-12-28 16:12:00', now);
  assert.equal(yest.label, '昨天 16:12');
  const days = formatRelativeActive('2026-12-24 12:00:00', now);
  assert.equal(days.label, '5 天前');
});

test('formatUserTokens and splitDateTime produce stable compact strings', () => {
  assert.equal(formatUserTokens(0), '0');
  assert.equal(formatUserTokens(950), '950');
  assert.equal(formatUserTokens(12500), '12.5K');
  assert.equal(formatUserTokens(53916744), '53.92M');
  assert.equal(formatUserTokens(1500000000), '1.5B');
  assert.deepEqual(splitDateTime('2026-12-24 13:03:43'), { date: '2026-12-24', time: '13:03:43' });
});

test('filterAndSortUsers supports search, role/custom, perm, status, audit, activity, dates, and sorting', () => {
  const now = parseCnDateTimeMs('2026-12-29 14:45:00');
  const opts = { today: '2026-12-29', nowMs: now };

  assert.deepEqual(filterAndSortUsers(sampleUsers, { q: '#5' }, opts).map((u) => u.id), [5]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { q: 'qq.com' }, opts).map((u) => u.id), [5]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { role: 'custom' }, opts).map((u) => u.id), [7]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { perm: 'accounts:create' }, opts).map((u) => u.id), [1, 7]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { status: 'disabled' }, opts).map((u) => u.id), [7]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { audit: 'pending' }, opts).map((u) => u.id), [5]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { activity: 'used_today' }, opts).map((u) => u.id), [1, 5]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { activity: 'zero_balance' }, opts).map((u) => u.id), [7]);
  assert.deepEqual(filterAndSortUsers(sampleUsers, { activity: 'never_used' }, opts).map((u) => u.id), [7]);
  assert.deepEqual(
    filterAndSortUsers(sampleUsers, { dateStart: '2026-12-24', dateEnd: '2026-12-28' }, opts).map((u) => u.id),
    [5, 7],
  );
  assert.deepEqual(
    filterAndSortUsers(sampleUsers, { sort: 'total_tokens_desc' }, opts).map((u) => u.id),
    [5, 1, 7],
  );
  assert.deepEqual(
    filterAndSortUsers(sampleUsers, { sort: 'created_desc' }, opts).map((u) => u.id),
    [7, 5, 1],
  );
});

test('summarizeUsers aggregates active and token totals', () => {
  const summary = summarizeUsers(sampleUsers, '2026-12-29');
  assert.equal(summary.count, 3);
  assert.equal(summary.activeToday, 2);
  assert.equal(summary.usedToday, 2);
  assert.equal(summary.todayRequests, 274);
  assert.equal(summary.todayTokens, 54131744);
  assert.equal(summary.totalTokens, 147208998);
});
