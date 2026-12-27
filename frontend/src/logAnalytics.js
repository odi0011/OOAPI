import { formatDuration, formatNumber } from './formatters.mjs';

function trimZero(value) {
  return value.replace(/\.0+$/, '').replace(/(\.\d*?)0+$/, '$1');
}

export function formatTokens(value, compact = false) {
  const n = Math.max(0, Number(value) || 0);
  if (compact) {
    if (n >= 1e9) return `${trimZero((n / 1e9).toFixed(2))}B`;
    if (n >= 1e6) return `${trimZero((n / 1e6).toFixed(2))}M`;
    if (n >= 1e3) return `${trimZero((n / 1e3).toFixed(1))}K`;
  }
  return formatNumber(n, { fallback: '0' });
}

export function formatLatency(ms) {
  const n = Number(ms) || 0;
  if (!n) return '—';
  return formatDuration(n, { precision: n < 10000 ? 2 : 1 });
}

function tokenTotal(row) {
  return (Number(row.prompt_tokens) || 0) + (Number(row.completion_tokens) || 0);
}

function appForRow(row) {
  const id = row.icon_app || row.native_app || 'gateway';
  return {
    id,
    icon: row.native_icon || '/static/icons/odai-logo.png',
    short: row.native_label || id,
  };
}

export function buildModelActivity(rows) {
  const map = new Map();
  for (const row of rows || []) {
    const name = row.model || row.native_model || '未知模型';
    let entry = map.get(name);
    if (!entry) {
      entry = {
        name,
        tokens: 0,
        requests: 0,
        cost: 0,
        iconData: {
          app: appForRow(row),
          model: { id: row.model || name, name: row.model || name },
          icons: row.model_icons,
        },
      };
      map.set(name, entry);
    }
    entry.tokens += tokenTotal(row);
    entry.requests += 1;
    entry.cost += Number(row.cost_od) || 0;
  }
  return [...map.values()].sort((a, b) => b.tokens - a.tokens);
}

export function buildGroupActivity(rows) {
  const map = new Map();
  for (const row of rows || []) {
    const name = row.group_name || '历史未留存';
    const key = row.group_id ?? name;
    let entry = map.get(key);
    if (!entry) {
      entry = { id: key, name, apps: [], appIds: new Set(), keys: [], models: [], modelTokens: new Map(), tokens: 0, cost: 0, requests: 0 };
      map.set(key, entry);
    }
    const apps = Array.isArray(row.group_apps) && row.group_apps.length ? row.group_apps : [appForRow(row)];
    for (const app of apps) {
      if (!app || entry.appIds.has(app.id)) continue;
      entry.appIds.add(app.id);
      entry.apps.push(app);
    }
    const keyName = row.key_name || row.key_prefix || '历史未留存';
    if (!entry.keys.includes(keyName)) entry.keys.push(keyName);
    const model = row.model || row.native_model || '未知模型';
    if (!entry.models.includes(model)) entry.models.push(model);
    entry.modelTokens.set(model, (entry.modelTokens.get(model) || 0) + tokenTotal(row));
    entry.tokens += tokenTotal(row);
    entry.cost += Number(row.cost_od) || 0;
    entry.requests += 1;
  }
  return [...map.values()]
    .map(({ modelTokens, ...entry }) => ({
      ...entry,
      models: [...entry.models].sort((a, b) => (modelTokens.get(b) || 0) - (modelTokens.get(a) || 0)),
    }))
    .sort((a, b) => b.tokens - a.tokens);
}

export function buildDailyContributions(rows, weeks = 13) {
  const byDay = new Map();
  for (const row of rows || []) {
    const day = String(row.created_at || '').slice(0, 10);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) continue;
    byDay.set(day, (byDay.get(day) || 0) + tokenTotal(row));
  }
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const start = new Date(today);
  start.setDate(start.getDate() - start.getDay() - (weeks - 1) * 7);
  const days = [];
  let max = 0;
  for (let i = 0; i < weeks * 7; i += 1) {
    const date = new Date(start);
    date.setDate(start.getDate() + i);
    const key = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
    const count = byDay.get(key) || 0;
    max = Math.max(max, count);
    days.push({ date: key, count });
  }
  return days.map(day => ({
    ...day,
    level: day.count <= 0 ? 0 : Math.max(1, Math.ceil((day.count / Math.max(1, max)) * 4)),
  }));
}

export function summarizeUsage(rows) {
  let cost = 0;
  let tokens = 0;
  let requests = 0;
  let success = 0;
  let latencySum = 0;
  let latencyCount = 0;
  let prompt = 0;
  let cacheRead = 0;
  let cacheWrite = 0;
  for (const row of rows || []) {
    cost += Number(row.cost_od) || 0;
    tokens += tokenTotal(row);
    requests += 1;
    if (Number(row.status_code) === 200) success += 1;
    const latency = Number(row.latency_ms) || 0;
    if (latency > 0) {
      latencySum += latency;
      latencyCount += 1;
    }
    prompt += Number(row.prompt_tokens) || 0;
    cacheRead += Number(row.cache_read_tokens) || 0;
    cacheWrite += Number(row.cache_write_tokens) || 0;
  }
  return {
    cost,
    tokens,
    requests,
    success,
    avgLatency: latencyCount ? latencySum / latencyCount : 0,
    prompt,
    cacheRead,
    cacheWrite,
    cacheHitRate: prompt > 0 ? Math.min(100, (cacheRead * 100) / prompt) : 0,
  };
}

function parseTime(value) {
  const text = String(value || '').trim().replace(' ', 'T');
  const ms = Date.parse(text);
  return Number.isFinite(ms) ? ms : null;
}

function bucketValues(rows) {
  let input = 0;
  let output = 0;
  let cacheRead = 0;
  let cacheWrite = 0;
  for (const row of rows) {
    const prompt = Number(row.prompt_tokens) || 0;
    const read = Number(row.cache_read_tokens) || 0;
    const write = Number(row.cache_write_tokens) || 0;
    input += Math.max(0, prompt - read - write);
    output += Number(row.completion_tokens) || 0;
    cacheRead += read;
    cacheWrite += write;
  }
  return { input, output, cacheRead, cacheWrite, total: input + output + cacheRead + cacheWrite };
}

export function buildTrendSeries(rows, maxBuckets = 14) {
  const parsed = (rows || [])
    .map(row => ({ row, time: parseTime(row.created_at) }))
    .filter(item => item.time !== null)
    .sort((a, b) => a.time - b.time);
  if (!parsed.length) return [];
  const span = parsed[parsed.length - 1].time - parsed[0].time;
  let step = 24 * 3600 * 1000;
  let labelOf = time => {
    const d = new Date(time);
    return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  };
  if (span <= 36 * 3600 * 1000) {
    step = 3600 * 1000;
    labelOf = time => `${String(new Date(time).getHours()).padStart(2, '0')}:00`;
  }
  if (span <= 2 * 3600 * 1000) {
    step = 10 * 60 * 1000;
    labelOf = time => {
      const d = new Date(time);
      return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
    };
  }
  if (span < step * 3) {
    step = Math.max(1000,Math.ceil(span / (maxBuckets-1) / 1000)*1000);
    labelOf = time => new Date(time).toTimeString().slice(0,8);
  } else if (span / step >= maxBuckets) {
    step *= Math.ceil(span / step / (maxBuckets-1));
  }
  const start = Math.floor(parsed[0].time/step)*step;
  const bins = Array.from({length:Math.floor((parsed.at(-1).time-start)/step)+1},()=>[]);
  for (const item of parsed) bins[Math.floor((item.time-start)/step)].push(item.row);
  return bins.map((list,i)=>({time:start+i*step,label:labelOf(start+i*step),...bucketValues(list)}));
}

const TODAY_STEPS = [
  { sec: 10, label: '10 秒', short: '10s' },
  { sec: 30, label: '30 秒', short: '30s' },
  { sec: 60, label: '1 分钟', short: '1m' },
  { sec: 120, label: '2 分钟', short: '2m' },
  { sec: 300, label: '5 分钟', short: '5m' },
  { sec: 600, label: '10 分钟', short: '10m' },
  { sec: 900, label: '15 分钟', short: '15m' },
  { sec: 1800, label: '30 分钟', short: '30m' },
  { sec: 3600, label: '1 小时', short: '1h' },
  { sec: 7200, label: '2 小时', short: '2h' },
  { sec: 10800, label: '3 小时', short: '3h' },
];

function parseDaySeconds(ts) {
  const m = String(ts || '').match(/(\d{2}):(\d{2})(?::(\d{2}))?/);
  if (!m) return null;
  const sec = Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3] || 0);
  return Number.isFinite(sec) ? Math.max(0, Math.min(86399, sec)) : null;
}

function fmtClock(sec, withSeconds = false) {
  const clamped = Math.max(0, Math.min(86400, Math.round(sec)));
  const hh = String(Math.floor(clamped / 3600)).padStart(2, '0');
  const mm = String(Math.floor((clamped % 3600) / 60)).padStart(2, '0');
  if (!withSeconds) return `${hh}:${mm}`;
  const ss = String(clamped % 60).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}

export function buildTodayTrendSeries(points, maxNodes = 15) {
  const parsed = (points || [])
    .map(p => ({ p, sec: parseDaySeconds(p.t ?? p.created_at) }))
    .filter(item => item.sec !== null)
    .sort((a, b) => a.sec - b.sec);

  if (!parsed.length) return { buckets: [], step: null };

  const minSec = parsed[0].sec;
  const maxSec = parsed[parsed.length - 1].sec;

  let chosen = TODAY_STEPS[TODAY_STEPS.length - 1];
  let start = 0;
  let end = 0;

  if (maxSec === minSec) {
    chosen = TODAY_STEPS[2]; // 1m window centered around the single call
    const center = Math.floor(minSec / chosen.sec) * chosen.sec;
    start = Math.max(0, center - chosen.sec * 2);
    end = Math.min(86400 - chosen.sec, start + chosen.sec * 4);
  } else {
    for (const candidate of TODAY_STEPS) {
      const s = Math.floor(minSec / candidate.sec) * candidate.sec;
      let e = Math.floor(maxSec / candidate.sec) * candidate.sec;
      if (e <= s) e = Math.min(86400 - candidate.sec, s + candidate.sec);
      const nodes = Math.floor((e - s) / candidate.sec) + 1;
      if (nodes <= maxNodes) {
        chosen = candidate;
        start = s;
        end = e;
        break;
      }
    }
    if (end <= start) {
      start = Math.floor(minSec / chosen.sec) * chosen.sec;
      end = Math.max(start + chosen.sec, Math.floor(maxSec / chosen.sec) * chosen.sec);
    }
  }

  const withSec = chosen.sec < 60;
  const count = Math.max(2, Math.floor((end - start) / chosen.sec) + 1);
  const buckets = Array.from({ length: count }, (_, idx) => {
    const s = start + idx * chosen.sec;
    const e = Math.min(86400, s + chosen.sec);
    return {
      sec: s,
      label: fmtClock(s, withSec),
      range: `${fmtClock(s, withSec)} – ${fmtClock(e, withSec)}`,
      input: 0,
      output: 0,
      cacheRead: 0,
      cacheWrite: 0,
      total: 0,
      requests: 0,
    };
  });

  for (const { p, sec } of parsed) {
    const idx = Math.min(count - 1, Math.max(0, Math.floor((sec - start) / chosen.sec)));
    const b = buckets[idx];
    const input = Number(p.i ?? Math.max(0, (Number(p.prompt_tokens) || 0) - (Number(p.cache_read_tokens) || 0) - (Number(p.cache_write_tokens) || 0))) || 0;
    const output = Number(p.o ?? p.completion_tokens) || 0;
    const cacheRead = Number(p.r ?? p.cache_read_tokens) || 0;
    const cacheWrite = Number(p.w ?? p.cache_write_tokens) || 0;
    const reqs = Number(p.n) || 1;
    b.input += input;
    b.output += output;
    b.cacheRead += cacheRead;
    b.cacheWrite += cacheWrite;
    b.total += input + output + cacheRead + cacheWrite;
    b.requests += reqs;
  }

  return { buckets, step: chosen };
}
