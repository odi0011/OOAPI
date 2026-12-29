// Pure helpers for Admin Users filtering, sorting, permission diffing, and formatting.
// Pure ESM (no DOM/React imports) so node --test can cover it directly.

import { formatNumber } from './formatters.mjs';

export const DEFAULT_VIEWER_PERMISSIONS = Object.freeze(['accounts:read', 'keys:manage']);

const CN_OFFSET_MS = 8 * 3600 * 1000;

function trimZero(text) {
  return String(text).replace(/\.?0+$/, '');
}

export function formatUserTokens(value) {
  const n = Math.max(0, Number(value) || 0);
  if (n >= 1e9) return `${trimZero((n / 1e9).toFixed(2))}B`;
  if (n >= 1e6) return `${trimZero((n / 1e6).toFixed(2))}M`;
  if (n >= 1e3) return `${trimZero((n / 1e3).toFixed(1))}K`;
  return formatNumber(n, { fallback: '0', maximumFractionDigits: 0 });
}

export function formatExactInt(value) {
  return formatNumber(Math.max(0, Math.round(Number(value) || 0)), {
    fallback: '0',
    maximumFractionDigits: 0,
  });
}

export function formatCompactOD(value) {
  const n = Number(value) || 0;
  if (!Number.isFinite(n) || n <= 0) return '0';
  if (n >= 100) return formatNumber(n, { maximumFractionDigits: 2 });
  if (n >= 1) return formatNumber(n, { maximumFractionDigits: 4 });
  return formatNumber(n, { maximumFractionDigits: 6 });
}

export function isCustomViewerPerms(user, defaultPerms = DEFAULT_VIEWER_PERMISSIONS) {
  if (!user || user.role === 'superadmin') return false;
  const actual = [...new Set(Array.isArray(user.permissions) ? user.permissions : [])].sort();
  const expected = [...new Set(Array.isArray(defaultPerms) ? defaultPerms : DEFAULT_VIEWER_PERMISSIONS)].sort();
  if (actual.length !== expected.length) return true;
  return actual.some((item, idx) => item !== expected[idx]);
}

export function parseCnDateTimeMs(value) {
  if (!value) return null;
  const text = String(value).trim();
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?$/.exec(text);
  if (!match) {
    const fallback = Date.parse(text);
    return Number.isNaN(fallback) ? null : fallback;
  }
  const [, y, m, d, hh = '00', mm = '00', ss = '00'] = match;
  return Date.UTC(Number(y), Number(m) - 1, Number(d), Number(hh), Number(mm), Number(ss)) - CN_OFFSET_MS;
}

export function cnDateStr(ms) {
  const d = new Date(ms + CN_OFFSET_MS);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, '0');
  const day = String(d.getUTCDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

export function splitDateTime(value) {
  if (!value) return { date: '—', time: '' };
  const text = String(value).trim();
  const match = /^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?/.exec(text);
  if (!match) return { date: text, time: '' };
  return { date: match[1], time: match[2] || '' };
}

export function formatRelativeActive(value, nowMs = Date.now()) {
  const ts = parseCnDateTimeMs(value);
  if (ts == null) return { label: '从未活跃', sub: '', live: false };

  const { date, time } = splitDateTime(value);
  const hhmm = time ? time.slice(0, 5) : '';
  const nowDate = cnDateStr(nowMs);
  const yestDate = cnDateStr(nowMs - 86400 * 1000);
  const sameYear = date.slice(0, 4) === nowDate.slice(0, 4);
  const shortStamp = sameYear ? `${date.slice(5)}${hhmm ? ` ${hhmm}` : ''}` : `${date}${hhmm ? ` ${hhmm}` : ''}`;

  const diffSec = Math.floor((nowMs - ts) / 1000);
  if (diffSec < 60) {
    return { label: '刚刚', sub: hhmm || shortStamp, live: true };
  }
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) {
    return { label: `${diffMin} 分钟前`, sub: hhmm || shortStamp, live: diffMin <= 15 };
  }
  if (date === nowDate) {
    const diffHour = Math.floor(diffMin / 60);
    return { label: `${diffHour} 小时前`, sub: hhmm ? `今天 ${hhmm}` : shortStamp, live: false };
  }
  if (date === yestDate) {
    return { label: hhmm ? `昨天 ${hhmm}` : '昨天', sub: date.slice(5), live: false };
  }
  const diffDay = Math.max(1, Math.floor(diffSec / 86400));
  if (diffDay < 30) {
    return { label: `${diffDay} 天前`, sub: shortStamp, live: false };
  }
  return { label: sameYear ? date.slice(5) : date, sub: hhmm, live: false };
}

export function filterAndSortUsers(
  users,
  filters = {},
  { defaultViewerPerms = DEFAULT_VIEWER_PERMISSIONS, today = '', nowMs = Date.now() } = {},
) {
  const list = Array.isArray(users) ? users : [];
  const todayStr = today || cnDateStr(nowMs);
  const q = String(filters.q || '').trim().toLowerCase();
  const qNum = q.startsWith('#') ? q.slice(1) : q;
  const role = filters.role || 'all';
  const perm = filters.perm || '';
  const status = filters.status || '';
  const audit = filters.audit || '';
  const activity = filters.activity || '';
  const dateStart = filters.dateStart || '';
  const dateEnd = filters.dateEnd || '';
  const sort = filters.sort || 'id_asc';

  const filtered = list.filter((u) => {
    if (q) {
      const uname = String(u.username || '').toLowerCase();
      const email = String(u.email || '').toLowerCase();
      const idStr = String(u.id ?? '');
      const matched = uname.includes(q) || email.includes(q) || idStr === qNum || `#${idStr}` === q;
      if (!matched) return false;
    }
    if (role === 'superadmin' && u.role !== 'superadmin') return false;
    if (role === 'viewer' && u.role !== 'viewer') return false;
    if (role === 'custom' && !isCustomViewerPerms(u, defaultViewerPerms)) return false;

    if (perm) {
      const hasPerm = u.role === 'superadmin' || (Array.isArray(u.permissions) && u.permissions.includes(perm));
      if (!hasPerm) return false;
    }
    if (status === 'enabled' && !u.enabled) return false;
    if (status === 'disabled' && u.enabled) return false;

    if (audit) {
      const val = u.content_audit || 'off';
      if (val !== audit) return false;
    }

    if (activity) {
      const activeDay = String(u.last_active_at || '').slice(0, 10);
      if (activity === 'active_today' && activeDay !== todayStr) return false;
      if (activity === 'used_today' && !(Number(u.today_requests) > 0)) return false;
      if (activity === 'active_7d') {
        const ts = parseCnDateTimeMs(u.last_active_at);
        if (ts == null || nowMs - ts > 7 * 86400 * 1000) return false;
      }
      if (activity === 'has_balance' && !(Number(u.balance_od) > 0)) return false;
      if (activity === 'zero_balance' && Number(u.balance_od) > 0) return false;
      if (activity === 'has_usage' && !(Number(u.total_requests) > 0)) return false;
      if (activity === 'never_used' && Number(u.total_requests) > 0) return false;
    }

    if (dateStart || dateEnd) {
      const createdDay = String(u.created_at || '').slice(0, 10);
      if (!createdDay) return false;
      if (dateStart && createdDay < dateStart) return false;
      if (dateEnd && createdDay > dateEnd) return false;
    }
    return true;
  });

  const cmpStrDesc = (a, b) => {
    const sa = String(a || '');
    const sb = String(b || '');
    if (sa === sb) return 0;
    return sb > sa ? 1 : -1;
  };

  return [...filtered].sort((a, b) => {
    if (sort === 'last_active_desc') {
      return cmpStrDesc(a.last_active_at, b.last_active_at) || (a.id - b.id);
    }
    if (sort === 'today_tokens_desc') {
      return ((Number(b.today_tokens) || 0) - (Number(a.today_tokens) || 0))
        || ((Number(b.today_requests) || 0) - (Number(a.today_requests) || 0))
        || (a.id - b.id);
    }
    if (sort === 'total_tokens_desc') {
      return ((Number(b.total_tokens) || 0) - (Number(a.total_tokens) || 0))
        || ((Number(b.total_requests) || 0) - (Number(a.total_requests) || 0))
        || (a.id - b.id);
    }
    if (sort === 'balance_desc') {
      return ((Number(b.balance_od) || 0) - (Number(a.balance_od) || 0)) || (a.id - b.id);
    }
    if (sort === 'created_desc') {
      return cmpStrDesc(a.created_at, b.created_at) || (b.id - a.id);
    }
    return (Number(a.id) || 0) - (Number(b.id) || 0);
  });
}

export function summarizeUsers(users, todayStr = '') {
  const list = Array.isArray(users) ? users : [];
  const day = todayStr || cnDateStr(Date.now());
  let activeToday = 0;
  let usedToday = 0;
  let todayTokens = 0;
  let todayRequests = 0;
  let totalTokens = 0;
  for (const u of list) {
    if (String(u.last_active_at || '').slice(0, 10) === day) activeToday += 1;
    const tr = Number(u.today_requests) || 0;
    if (tr > 0) usedToday += 1;
    todayRequests += tr;
    todayTokens += Number(u.today_tokens) || 0;
    totalTokens += Number(u.total_tokens) || 0;
  }
  return {
    count: list.length,
    activeToday,
    usedToday,
    todayRequests,
    todayTokens,
    totalTokens,
  };
}
