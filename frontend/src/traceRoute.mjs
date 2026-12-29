// Pure ESM parser for gateway price_snapshot.route steps, candidates, attempts,
// output plans, cooldown skips, and variant metadata.

import { formatNumber } from './formatters.mjs';

const FALLBACK_APP_LABELS = {
  workbuddy: 'WorkBuddy',
  workbuddy_ai: 'WorkBuddy AI',
  codebuddy_ai: 'CodeBuddy AI',
  openai: 'OpenAI',
  qoder: 'Qoder',
  qoder_global: 'Qoder 国际版',
  trae: 'TRAE',
  trae_global: 'TRAE 国际版',
  zcode: 'ZCode',
  zcode_global: 'ZCode 国际版',
  minimax_code: 'MiniMax Code',
  codearts: 'CodeArts',
  dumate: '豆包工作',
  monkeycode: 'MonkeyCode',
  monkeycode_global: 'MonkeyCode 国际版',
  modelscope: 'ModelScope',
  newapi: 'New API',
};

const REJECTION_LABELS = {
  upstream_throttled: '上游限流',
  upstream_retryable: '上游临时错误',
  upstream_error: '上游返回错误',
  upstream_unauthorized: '上游认证失效',
  upstream_forbidden: '上游拒绝访问',
  upstream_timeout: '上游请求超时',
  transport_error: '网络传输失败',
  timeout: '请求超时',
  context_length_exceeded: '上下文长度超限',
  unsupported_options: '参数不兼容',
  model_not_found: '无可用模型路由',
  quota_exceeded: '账户额度不足',
  provider_disabled: '官方接入未启用',
  catalog_unavailable: '模型目录未就绪',
  pricing_unavailable: '原生费率未配置',
  official_reservation_rejected: '官方预算预占被拒',
  official_usage_unavailable: '官方用量核销不可用',
  official_budget_mismatch: '官方预算不一致',
  body: '请求体格式错误',
};

const VARIANT_ACTION_LABELS = {
  inject: '首轮注入',
  reanchor_switch: '切换重锚',
  reanchor: '压缩重锚',
  keep: '保持会话',
  passthrough: '透传',
  pass: '透传',
};

function str(v) {
  return v == null ? '' : String(v).trim();
}

export function formatDurationSec(sec) {
  const n = Math.max(0, Math.round(Number(sec) || 0));
  if (n < 60) return `${n} 秒`;
  const h = Math.floor(n / 3600);
  const m = Math.floor((n % 3600) / 60);
  const s = n % 60;
  if (h > 0) return m > 0 ? `${h} 小时 ${m} 分` : `${h} 小时`;
  return s > 0 ? `${m} 分 ${s} 秒` : `${m} 分钟`;
}

export function formatCompactTokens(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n >= 1e6) return `${(n / 1e6).toFixed(n % 1e6 === 0 ? 0 : 1).replace(/\.0$/, '')}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(n % 1e3 === 0 ? 0 : 1).replace(/\.0$/, '')}K`;
  return formatNumber(n, { maximumFractionDigits: 0 });
}

export function formatExactTokens(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return '—';
  return formatNumber(Math.round(n), { maximumFractionDigits: 0 });
}

function appGroupBase(id) {
  const s = str(id);
  return s === 'workbuddy_ai' ? 'workbuddy' : s.replace(/_global$/, '');
}

export function buildAppResolver(row = {}) {
  const byId = new Map();
  const byBase = new Map();
  const register = (item) => {
    if (!item || !item.id) return;
    const entry = {
      id: str(item.id),
      label: str(item.short || item.name || FALLBACK_APP_LABELS[item.id] || item.id),
      icon: str(item.icon),
      region: str(item.region),
    };
    byId.set(entry.id, entry);
    const base = appGroupBase(entry.id);
    if (!byBase.has(base) && entry.icon) byBase.set(base, entry);
  };
  if (Array.isArray(row.group_apps)) {
    for (const a of row.group_apps) register(a);
  }
  if (row.native_app) {
    register({
      id: row.native_app,
      short: row.native_label || FALLBACK_APP_LABELS[row.native_app] || row.native_app,
      icon: row.native_icon || byId.get(row.native_app)?.icon || byBase.get(appGroupBase(row.native_app))?.icon || '',
    });
  }

  return function resolveApp(appId) {
    const id = str(appId);
    if (!id) return null;
    if (byId.has(id)) return byId.get(id);
    const base = byBase.get(appGroupBase(id));
    return {
      id,
      label: FALLBACK_APP_LABELS[id] || base?.label || id,
      icon: base?.icon || '',
      region: '',
    };
  };
}

function parseAttemptReason(reason) {
  const parts = str(reason).split(/\s*·\s*/).filter(Boolean);
  const out = {
    effort: '',
    thinking: '',
    maxTokens: '',
    toolsCount: 0,
    toolResultsCount: 0,
    toolChoice: '',
    parallelTools: '',
    planSummary: '',
    catalogMax: '',
    clampReason: '',
    sharedWindow: '',
  };
  for (const seg of parts) {
    if (seg === '调用') continue;
    let m;
    if ((m = /^推理\s+(.+)$/.exec(seg))) {
      if (m[1] !== '未指定') out.effort = m[1];
    } else if ((m = /^thinking\s+(.+)$/i.exec(seg))) {
      if (m[1] !== '未指定') out.thinking = m[1];
    } else if ((m = /^上限\s+(.+)$/.exec(seg))) {
      if (m[1] !== '未指定') out.maxTokens = m[1];
    } else if ((m = /^工具\s+(\d+)$/.exec(seg))) {
      out.toolsCount = Number(m[1]) || 0;
    } else if ((m = /^回传\s+(\d+)$/.exec(seg))) {
      out.toolResultsCount = Number(m[1]) || 0;
    } else if ((m = /^选择\s+(.+)$/.exec(seg))) {
      if (m[1] !== '未指定') out.toolChoice = m[1];
    } else if ((m = /^并行\s+(.+)$/.exec(seg))) {
      if (m[1] !== '未指定') out.parallelTools = m[1];
    } else if ((m = /^请求\s+(.+)$/.exec(seg))) {
      out.planSummary = m[1];
    } else if ((m = /^目录上限\s+(.+)$/.exec(seg))) {
      out.catalogMax = m[1];
    } else if ((m = /^共享窗口\s+(.+)$/.exec(seg))) {
      out.sharedWindow = m[1];
    } else if (['原样', '变体输出上限', '共享窗口剩余空间'].includes(seg)) {
      out.clampReason = seg;
    }
  }
  return out;
}

function parseRejection(reason) {
  const text = str(reason);
  const reqMatch = /·\s*上游请求号\s+([^\s·]+)/.exec(text);
  const upstreamReqId = reqMatch ? reqMatch[1] : '';
  const cleaned = text.replace(/\s*·\s*上游请求号\s+[^\s·]+/, '').trim();
  const code = cleaned.split(/\s*·\s*/)[0].trim();
  const label = REJECTION_LABELS[code] || cleaned || '调用失败';
  return { code, label, detail: cleaned !== code ? cleaned : '', upstreamReqId };
}

function parseSkipStep(step, appInfo) {
  const reason = str(step.reason);
  const parts = reason.split(/\s*·\s*/).filter(Boolean);
  let tag = '跳过';
  let tone = 'warn';
  let model = str(step.model);
  let remainingText = '';
  let headline = reason;

  const cooldownMatch = /^模型冷却\s*([A-Z0-9_]+)?/i.exec(parts[0] || '');
  if (cooldownMatch) {
    tag = '冷却中';
    const code = cooldownMatch[1] || '';
    const remPart = parts.find((p) => /^剩余\s*\d+\s*秒/.test(p));
    if (remPart) {
      const sec = Number((/\d+/.exec(remPart) || [0])[0]);
      remainingText = `剩余 ${formatDurationSec(sec)}`;
    }
    const modelPart = parts[parts.length - 1];
    if (!model && modelPart && !/^剩余|^模型冷却/.test(modelPart)) {
      model = modelPart;
    }
    headline = code === 'RATE_LIMITED' ? '触发上游限流冷却' : code ? `冷却 (${code})` : '模型冷却中';
  } else if (reason.startsWith('超出目录长度限制')) {
    tag = '长度超限';
    tone = 'error';
    if (!model && parts[1]) model = parts[1];
    headline = parts.slice(2).join(' · ') || '超出目录长度限制';
  } else if (/已拒绝/.test(reason)) {
    tag = '已熔断';
    tone = 'warn';
    headline = reason;
  } else if (/不支持|不兼容|无法传递/.test(reason)) {
    tag = '不兼容';
    tone = 'muted';
    if (!model && parts.length >= 2) {
      model = parts[parts.length - 1];
      headline = parts.slice(0, -1).join(' · ');
    }
  } else if (/目录未就绪|不可用|未启用|未配置|已变更/.test(reason)) {
    tag = '不可用';
    tone = 'muted';
    headline = reason;
  }

  return {
    account: step.account,
    app: appInfo,
    model,
    tag,
    tone,
    headline,
    remainingText,
    rawReason: reason,
  };
}

export function parseRouteSnapshot(route, row = {}) {
  const steps = Array.isArray(route?.steps) ? route.steps : [];
  const resolveApp = buildAppResolver(row);

  // Infer account -> appId map from all steps + final log row
  const accountAppId = new Map();
  if (row.account_id != null && row.native_app) {
    accountAppId.set(String(row.account_id), str(row.native_app));
  }
  for (const s of steps) {
    if (s && s.account != null && s.account !== '—' && s.app) {
      accountAppId.set(String(s.account), str(s.app));
    }
  }

  const appForStep = (step) => {
    const id = str(step.app) || accountAppId.get(String(step.account ?? '')) || '';
    return resolveApp(id);
  };

  const policies = [];
  const skips = [];
  const candidates = [];
  const attempts = [];
  const notes = [];
  const errors = [];

  for (const rawStep of steps) {
    if (!rawStep || typeof rawStep !== 'object') continue;
    const reason = str(rawStep.reason);
    const app = appForStep(rawStep);

    // 1. Key routing policy
    if (reason.startsWith('Key 路线')) {
      policies.push(reason.replace(/^Key 路线\s*·\s*/, '').trim() || reason);
      continue;
    }

    // 2. Candidate rank step: "smart 候选 1 · deepseek-v4.1-flash" or "候选 1 · ..."
    const candMatch = /^(?:(\w+)\s+)?候选\s+(\d+)(?:\s*·\s*(.+))?$/.exec(reason);
    if (candMatch) {
      candidates.push({
        rank: Number(candMatch[2]),
        strategy: candMatch[1] || '',
        account: rawStep.account,
        app,
        model: str(rawStep.model || candMatch[3]),
        status: 'standby',
      });
      continue;
    }

    // 3. Dispatch attempt step: "调用" or "调用 · ..."
    if (reason === '调用' || reason.startsWith('调用 ·') || reason.startsWith('调用·')) {
      const parsed = parseAttemptReason(reason);
      const outputPlan = rawStep.output_plan && typeof rawStep.output_plan === 'object' ? rawStep.output_plan : null;
      const effortPlan = rawStep.effort_plan && typeof rawStep.effort_plan === 'object' ? rawStep.effort_plan : null;
      attempts.push({
        index: attempts.length + 1,
        account: rawStep.account,
        app,
        model: str(rawStep.model),
        ...parsed,
        outputPlan,
        effortPlan,
        status: 'pending',
        errorLabel: '',
        errorCode: '',
        errorDetail: '',
        upstreamReqId: '',
      });
      continue;
    }

    // 4. Cost note
    if (reason === '上游成本待核算') {
      notes.push({ account: rawStep.account, app, text: reason });
      continue;
    }

    // 5. Known rejection attached to the most recent attempt (same account/model or last pending attempt)
    const isSkip = /^(模型冷却|超出目录长度限制|适配器无法传递|OpenAI 官方|官方项目|官方模型|目录未就绪|该账户已拒绝|同一应用已拒绝|官方凭据)/.test(reason)
      || /不支持/.test(reason);
    if (isSkip) {
      skips.push(parseSkipStep(rawStep, app));
      continue;
    }

    const lastAttempt = attempts[attempts.length - 1];
    const isSameAttempt = lastAttempt
      && lastAttempt.status === 'pending'
      && (rawStep.account == null || String(rawStep.account) === String(lastAttempt.account))
      && (!rawStep.model || str(rawStep.model) === lastAttempt.model);

    if (isSameAttempt) {
      const rej = parseRejection(reason);
      lastAttempt.status = 'failed';
      lastAttempt.errorLabel = rej.label;
      lastAttempt.errorCode = rej.code;
      lastAttempt.errorDetail = rej.detail;
      lastAttempt.upstreamReqId = rej.upstreamReqId;
      continue;
    }

    // 6. Standalone error or unhandled note
    const rej = parseRejection(reason);
    errors.push({
      account: rawStep.account,
      app,
      model: str(rawStep.model),
      label: rej.label,
      code: rej.code,
      detail: rej.detail || reason,
      upstreamReqId: rej.upstreamReqId,
    });
  }

  // Finalize last pending attempt based on HTTP status code
  const httpOk = Number(row.status_code) >= 200 && Number(row.status_code) < 300;
  for (let i = 0; i < attempts.length; i += 1) {
    const a = attempts[i];
    if (a.status === 'pending') {
      const isLast = i === attempts.length - 1;
      a.status = isLast && httpOk ? 'ok' : 'failed';
      if (a.status === 'failed' && !a.errorLabel) {
        a.errorLabel = row.status_hint || (row.status_code ? `HTTP ${row.status_code}` : '调用失败');
      }
    }
  }

  // Cross-link candidate status from attempts
  for (const cand of candidates) {
    const matching = attempts.filter(
      (a) => String(a.account) === String(cand.account) && (!cand.model || !a.model || a.model === cand.model),
    );
    if (matching.some((a) => a.status === 'ok')) {
      cand.status = 'selected';
    } else if (matching.length > 0) {
      cand.status = 'failed';
      cand.failLabel = matching[matching.length - 1].errorLabel;
    }
  }

  // Extract variant summary if present
  const rawVariant = route?.variant && typeof route.variant === 'object' ? route.variant : null;
  const variant = rawVariant ? {
    alias: str(rawVariant.alias),
    base: str(rawVariant.base),
    template: str(rawVariant.template),
    channel: str(rawVariant.channel),
    action: str(rawVariant.action),
    actionLabel: VARIANT_ACTION_LABELS[rawVariant.action] || str(rawVariant.action),
    turn: Number(rawVariant.turn) || 0,
    templateSwitches: Number(rawVariant.template_switches) || 0,
    compactionRecoveries: Number(rawVariant.compaction_recoveries) || 0,
    dedupRemoved: Number(rawVariant.dedup_removed) || 0,
    skills: Array.isArray(rawVariant.skills) ? rawVariant.skills.filter(Boolean) : [],
  } : null;

  const winningAttempt = attempts.find((a) => a.status === 'ok') || null;
  const failedAttempts = attempts.filter((a) => a.status === 'failed').length;

  return {
    policies,
    skips,
    candidates,
    attempts,
    notes,
    errors,
    variant,
    winningAttempt,
    failedAttempts,
    httpOk,
    strategy: candidates.find((c) => c.strategy)?.strategy || '',
    totalSteps: steps.length,
  };
}
