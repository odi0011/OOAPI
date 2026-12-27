// Shared display formatters for the panel. Pure ESM so node tests can cover them.
// Numeric output always uses zh-CN grouping/decimals; timestamps use Asia/Shanghai
// to match the backend's local-time fields (`now_cn`).

export const DISPLAY_LOCALE = 'zh-CN';
export const DISPLAY_TIME_ZONE = 'Asia/Shanghai';
const FALLBACK = '—';
const compactFormatters = new Map();
const dateTimeFormatters = new Map();

function toDate(value) {
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
  if (value == null || value === '') return null;
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return null;
    const ms = Math.abs(value) < 1e12 ? value * 1000 : value;
    const date = new Date(ms);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  if (typeof value === 'string') {
    const text = value.trim();
    if (!text) return null;
    if (/^\d{9,13}$/.test(text)) return toDate(Number(text));
    const date = new Date(text);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  return null;
}

function partsInZone(date, timeZone = DISPLAY_TIME_ZONE) {
  let formatter = dateTimeFormatters.get(timeZone);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat('en-GB', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23',
    });
    dateTimeFormatters.set(timeZone, formatter);
  }
  const parts = {};
  for (const part of formatter.formatToParts(date)) {
    if (part.type !== 'literal') parts[part.type] = part.value;
  }
  return {
    year: parts.year,
    month: parts.month,
    day: parts.day,
    hour: parts.hour,
    minute: parts.minute,
    second: parts.second,
  };
}

function parsePlainDateTime(value) {
  if (typeof value !== 'string') return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?$/.exec(value.trim());
  if (!match) return null;
  const [, year, month, day, hour = '00', minute = '00', second = '00'] = match;
  return { year, month, day, hour, minute, second };
}

export function formatNumber(value, {
  fallback = FALLBACK,
  minimumFractionDigits = 0,
  maximumFractionDigits = 8,
  useGrouping = true,
  locale = DISPLAY_LOCALE,
} = {}) {
  if (value === null || value === undefined || value === '') return fallback;
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  const max = Math.max(minimumFractionDigits, maximumFractionDigits);
  return number.toLocaleString(locale, {
    minimumFractionDigits,
    maximumFractionDigits: max,
    useGrouping,
  });
}

export function formatAmount(value, {
  fallback = FALLBACK,
  minimumFractionDigits = 2,
  maximumFractionDigits = 8,
} = {}) {
  if (value === null || value === undefined || value === '') return fallback;
  return formatNumber(value, {
    fallback,
    minimumFractionDigits,
    maximumFractionDigits,
  });
}

export function formatCompactNumber(value, {
  fallback = '0',
  maximumFractionDigits = 1,
} = {}) {
  const number = Number(value ?? 0);
  if (!Number.isFinite(number)) return fallback;
  let formatter = compactFormatters.get(maximumFractionDigits);
  if (!formatter) {
    formatter = new Intl.NumberFormat('en-US', {
      notation: 'compact',
      maximumFractionDigits,
    });
    compactFormatters.set(maximumFractionDigits, formatter);
  }
  return formatter.format(number);
}

export function formatCredits(value) {
  if (value === null || value === undefined || value === '') return null;
  const number = Number(value);
  if (!Number.isFinite(number)) return null;
  return formatNumber(Number(number.toPrecision(4)), { maximumFractionDigits: 6 });
}

export function formatFactor(value) {
  const number = Number(value);
  if (value === null || value === undefined || value === '' || !Number.isFinite(number)) return FALLBACK;
  return `${number}×`;
}

export function formatDateTime(value, {
  seconds = true,
  fallback = FALLBACK,
  timeZone = DISPLAY_TIME_ZONE,
} = {}) {
  if (value === null || value === undefined || value === '') return fallback;
  const plain = parsePlainDateTime(value);
  let parts = plain;
  if (!parts) {
    const date = toDate(value);
    if (!date) return fallback;
    parts = partsInZone(date, timeZone);
  }
  const head = `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`;
  return seconds ? `${head}:${parts.second}` : head;
}

export function formatDate(value, { fallback = FALLBACK, timeZone = DISPLAY_TIME_ZONE } = {}) {
  if (value === null || value === undefined || value === '') return fallback;
  const plain = parsePlainDateTime(value);
  if (plain) return `${plain.year}-${plain.month}-${plain.day}`;
  const date = toDate(value);
  if (!date) return fallback;
  const parts = partsInZone(date, timeZone);
  return `${parts.year}-${parts.month}-${parts.day}`;
}

export function formatMonthDay(value, { fallback = '', timeZone = DISPLAY_TIME_ZONE } = {}) {
  if (value === null || value === undefined || value === '') return fallback;
  if (value instanceof Date && !Number.isNaN(value.getTime())) {
    return `${value.getMonth() + 1}月${value.getDate()}日`;
  }
  const plain = parsePlainDateTime(value);
  if (plain) return `${Number(plain.month)}月${Number(plain.day)}日`;
  const date = toDate(value);
  if (!date) return fallback;
  const parts = partsInZone(date, timeZone);
  return `${Number(parts.month)}月${Number(parts.day)}日`;
}

export function formatClock(value, {
  fallback = FALLBACK,
  timeZone = DISPLAY_TIME_ZONE,
  seconds = true,
} = {}) {
  const date = toDate(value);
  if (!date) return fallback;
  const parts = partsInZone(date, timeZone);
  const head = `${parts.hour}:${parts.minute}`;
  return seconds ? `${head}:${parts.second}` : head;
}

export function formatDuration(ms, { fallback = FALLBACK, precision = 2 } = {}) {
  if (ms === null || ms === undefined || ms === '') return fallback;
  const number = Number(ms);
  if (!Number.isFinite(number) || number < 0) return fallback;
  if (number < 1000) return `${Math.round(number)} ms`;
  return `${(number / 1000).toFixed(precision)} s`;
}

function toTimestampMs(value) {
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value.getTime();
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return null;
    return Math.abs(value) < 1e12 ? value * 1000 : value;
  }
  const date = toDate(value);
  return date ? date.getTime() : null;
}

export function formatRelativeTime(value, { now = Date.now(), fallback = FALLBACK } = {}) {
  const target = toTimestampMs(value);
  const base = toTimestampMs(now);
  if (target === null || base === null) return fallback;
  const diff = target - base;
  const abs = Math.abs(diff);
  if (abs < 60_000) return diff > 0 ? '即将' : '刚刚';
  const future = diff > 0;
  if (abs < 3_600_000) return `${Math.floor(abs / 60_000)} 分钟${future ? '后' : '前'}`;
  if (abs < 86_400_000) return `${Math.floor(abs / 3_600_000)} 小时${future ? '后' : '前'}`;
  if (abs < 30 * 86_400_000) return `${Math.floor(abs / 86_400_000)} 天${future ? '后' : '前'}`;
  return formatDate(new Date(target));
}

export function formatPercent(value, { digits = 1, fallback = FALLBACK } = {}) {
  if (value === null || value === undefined || value === '') return fallback;
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return `${formatNumber(number, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}%`;
}
