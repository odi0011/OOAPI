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
  return n.toLocaleString('zh-CN');
}

export function formatLatency(ms) {
  const n = Number(ms) || 0;
  if (!n) return '—';
  return n < 1000 ? `${Math.round(n)} ms` : `${(n / 1000).toFixed(n < 10000 ? 2 : 1)} s`;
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
  const grouped = new Map();
  for (const item of parsed) {
    const bucket = Math.floor(item.time / step) * step;
    if (!grouped.has(bucket)) grouped.set(bucket, []);
    grouped.get(bucket).push(item.row);
  }
  let buckets = [...grouped.entries()].sort((a, b) => a[0] - b[0]).map(([time, list]) => ({
    time, label: labelOf(time), ...bucketValues(list),
  }));
  if (buckets.length < 2 && parsed.length > 1) {
    buckets = parsed.slice(-maxBuckets).map(({ row, time }) => ({
      time,
      label: labelOf(time).slice(0, 5),
      ...bucketValues([row]),
    }));
  }
  return buckets.slice(-maxBuckets);
}
