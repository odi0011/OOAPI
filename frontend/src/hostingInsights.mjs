// Pure display helpers for hosting forecasts, quality explanations and review SLA.
// Kept dependency-free so node tests can cover them directly.

export function formatWaitDuration(seconds, { fallback = '—' } = {}) {
  if (seconds === null || seconds === undefined || seconds === '') return fallback;
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return fallback;
  if (value < 60) return `${Math.round(value)} 秒`;
  if (value < 3600) return `${Math.round(value / 60)} 分钟`;
  if (value < 86400) return `${(value / 3600).toFixed(1)} 小时`;
  return `${(value / 86400).toFixed(1)} 天`;
}

export function budgetAdviceTone(action) {
  if (action === 'increase') return 'good';
  if (action === 'decrease') return 'warn';
  if (action === 'no_data') return 'muted';
  return 'neutral';
}

export function qualityComponentRows(quality) {
  const explanation = quality && typeof quality === 'object' ? quality.explanation : null;
  const components = explanation && explanation.components && typeof explanation.components === 'object'
    ? explanation.components
    : {};
  const order = ['success_rate', 'ttft', 'budget', 'concurrency'];
  return order
    .filter((key) => components[key] && typeof components[key] === 'object')
    .map((key) => {
      const item = components[key];
      const weight = Number(item.weight);
      const contribution = Number(item.contribution);
      return {
        key,
        label: String(item.label || key),
        weightText: Number.isFinite(weight) ? `${Math.round(weight * 100)}%` : '—',
        contributionText: Number.isFinite(contribution) ? contribution.toFixed(1) : '—',
        neutral: !!item.neutral,
        detail: String(item.explanation || ''),
      };
    });
}

export function qualityFaultItems(quality) {
  const explanation = quality && typeof quality === 'object' ? quality.explanation : null;
  const faults = explanation && explanation.faults && typeof explanation.faults === 'object'
    ? explanation.faults
    : {};
  const number = (key) => {
    const value = Number(faults[key] ?? 0);
    return Number.isFinite(value) ? value : 0;
  };
  return [
    { key: 'owner', label: '号主侧异常', value: number('owner_faults_24h') },
    { key: 'upstream', label: '上游异常（不计入分母）', value: number('upstream_faults_24h') },
    { key: 'unknown', label: '未知失败（半权）', value: number('unknown_faults_24h') },
  ];
}
