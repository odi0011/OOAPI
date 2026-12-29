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

export function hasRealQualitySample(row) {
  const quality = row && typeof row === 'object' ? row.quality : null;
  if (!quality || typeof quality !== 'object') return false;
  const rawScore = Number(quality.score);
  if (!Number.isFinite(rawScore)) return false;
  const sample = quality.explanation && typeof quality.explanation === 'object'
    ? quality.explanation.sample_size
    : null;
  if (sample && typeof sample === 'object') {
    const raw24 = Number(sample.raw_24h || 0);
    const eff = Number(sample.effective || 0);
    const sel = Number(sample.selected_24h ?? quality.selected_24h ?? 0);
    if (raw24 > 0 || eff > 0 || sel > 0) return true;
    return quality.success_rate != null;
  }
  const sel24 = Number(quality.selected_24h || 0);
  return sel24 > 0 || quality.success_rate != null;
}

export function guidanceTitleForRole(guidance, manage = false) {
  if (!guidance || typeof guidance !== 'object' || guidance.applicable === false) return '';
  const title = String(guidance.title || '').trim();
  if (manage && title === '联系管理员') return '待管理员复核';
  return title || (manage ? '待管理员复核' : '恢复引导');
}

export function guidanceSummaryForRole(guidance, manage = false) {
  if (!guidance || typeof guidance !== 'object' || guidance.applicable === false) return '';
  const summary = String(guidance.summary || '').trim();
  if (manage && /联系管理员/.test(summary)) {
    return '当前降权原因需要管理员人工复核，确认状态正常后可恢复启用。';
  }
  return summary;
}

export function guidanceStepsForRole(guidance, manage = false) {
  if (!guidance || typeof guidance !== 'object' || guidance.applicable === false) return [];
  const raw = Array.isArray(guidance.steps) ? guidance.steps.map((s) => String(s || '').trim()).filter(Boolean) : [];
  if (!manage) return raw;
  return raw.map((step) => {
    if (/联系管理员/.test(step)) {
      return '确认账户凭据与上游状态正常后，可通过「管理停用 / 恢复启用」或复核操作调整状态。';
    }
    if (/复核完成前无需重复操作/.test(step)) {
      return '完成复核前系统会保留只读诊断记录，并在满足条件时自动探测恢复。';
    }
    return step;
  });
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
