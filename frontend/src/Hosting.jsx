import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  App, Avatar, Button, DatePicker, Drawer, Empty, Flex, Input, InputNumber,
  Modal, Select, Skeleton, Space, Switch, Table, Tabs, Tag,
} from 'antd';
import { HoverDropdown, HoverTooltip as Tooltip } from './hoverIntent.jsx';
import {
  CloudUploadOutlined, FolderOutlined, PlusOutlined, ReloadOutlined, SearchOutlined,
} from '@ant-design/icons';
import {
  Activity, AlertTriangle, ArrowUpDown, ChevronLeft, ChevronRight, CloudUpload, Coins, Globe, Network, ShieldCheck,
} from 'lucide-react';
import { reviewActions } from './hostingReview.mjs';
import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import { ProxyTag } from './proxyTags';
import OwnerCards, { recordColumns } from './OwnerCards';
import HostingLimits from './HostingLimits';
import AccountBatch from './AccountBatch';
import LoadingIcon from './LoadingIcon';
import { api } from './api';
import { fmtOD, fmtTime } from './shared';
import { formatNumber } from './formatters.mjs';
import {
  budgetAdviceTone,
  formatWaitDuration,
  guidanceStepsForRole,
  guidanceSummaryForRole,
  guidanceTitleForRole,
  hasRealQualitySample,
  qualityComponentRows,
  qualityFaultItems,
} from './hostingInsights.mjs';
import ErrorBoundary from './ErrorBoundary';
import { HOSTING_CARD_INCREMENT, growLimit, incrementalSlice } from './pagination.mjs';
import { nonNegativeIntegerError, numberRangeError } from './formValidation.mjs';

const OwnerDetail = React.lazy(() => import('./AccountDetail'));
const url = '/api/hosting';

const STATUS_META = [
  { value: '已启用', state: 'active' },
  { value: '未分配', state: 'unassigned' },
  { value: '待设置额度', state: 'draft' },
  { value: '待审核', state: 'pending' },
  { value: '已驳回', state: 'rejected' },
  { value: '已撤回', state: 'withdrawn' },
  { value: '管理停用', state: 'stopped' },
  { value: '已暂停', state: 'paused' },
  { value: '探测恢复中', state: 'suspended' },
];

const LOG_STATUS_LABELS = {
  200: '200 成功',
  400: '400 请求错误',
  401: '401 未授权',
  403: '403 禁止访问',
  404: '404 不存在',
  429: '429 限流',
  500: '500 服务异常',
  502: '502 网关错误',
  503: '503 暂不可用',
  504: '504 请求超时',
};

const appOption = (a) => ({
  value: a.id,
  keywords: [a.name, a.short, a.id].filter(Boolean).join(' '),
  label: <span className="entity-opt"><LoadingIcon src={a.icon} size={16} fallback={a.short || a.id} /><span>{a.short || a.name}</span></span>,
});

const statusOptions = STATUS_META.map(({ value, state }) => ({
  value,
  keywords: value,
  label: <span className="entity-opt"><span className="oc-status-dot" data-state={state} /><span>{value}</span></span>,
}));

const originOptions = [
  { value: '自营', keywords: '自营 平台', label: <span className="entity-opt"><ShieldCheck size={14} className="oc-ic-self" /><span>自营</span></span> },
  { value: '托管', keywords: '托管 共享', label: <span className="entity-opt"><CloudUpload size={14} className="oc-ic-host" /><span>托管</span></span> },
];

const who = (r) => (
  <span className="oc-user-cell">
    <LoadingIcon className="facet-avatar" size={22} src={r.avatar} fallback={r.username || '—'} />
    <Tooltip title={r.username}><span>{r.username || '—'}</span></Tooltip>
  </span>
);

const PRECHECK_LABELS = {
  identity: '身份去重',
  credential: '凭据可用',
  proxy: '代理可用',
  balance: '余额快照',
};

const qualityTone = (score) => (score >= 80 ? 'good' : score >= 60 ? 'warn' : 'bad');

function formatSuccessRate(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return null;
  const pct = n <= 1 ? n * 100 : n;
  return `${pct.toFixed(1).replace(/\.0$/, '')}%`;
}

function AccountHealthInfo({ row, manage = false }) {
  const quality = row?.quality && typeof row.quality === 'object' ? row.quality : null;
  const precheck = row?.precheck && typeof row.precheck === 'object' ? row.precheck : null;
  const reviewFlag = !!row?.review_flag;
  const degradedReason = row?.degraded_reason ? String(row.degraded_reason) : '';
  const guidance = row?.recovery_guidance || row?.degraded_guidance || null;
  const qualityExplanation = quality?.explanation && typeof quality.explanation === 'object'
    ? quality.explanation
    : null;

  if (!quality && !precheck && !reviewFlag && !degradedReason && !guidance) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无健康评估数据" />;
  }

  const hasSample = hasRealQualitySample(row);
  const rawScore = quality ? Number(quality.score) : NaN;
  const hasScore = hasSample && Number.isFinite(rawScore);
  const score = hasScore ? Math.max(0, Math.min(100, rawScore)) : null;
  const scoreText = score == null ? '' : (Number.isInteger(score) ? String(score) : score.toFixed(1));
  const rate = quality && quality.success_rate != null ? formatSuccessRate(quality.success_rate) : null;
  const rawSelected = quality && quality.selected_24h != null ? Number(quality.selected_24h) : NaN;
  const hasSelected = Number.isFinite(rawSelected);
  const checks = precheck?.checks && typeof precheck.checks === 'object' ? precheck.checks : {};
  const checkKeys = [
    ...Object.keys(PRECHECK_LABELS).filter((key) => Object.prototype.hasOwnProperty.call(checks, key)),
    ...Object.keys(checks).filter((key) => !Object.prototype.hasOwnProperty.call(PRECHECK_LABELS, key)),
  ];
  const reviewReasons = Array.isArray(row?.review_reasons) ? row.review_reasons.filter(Boolean) : [];
  const componentRows = qualityComponentRows(quality);
  const faultItems = qualityFaultItems(quality);
  const sampleSize = qualityExplanation?.sample_size && typeof qualityExplanation.sample_size === 'object'
    ? qualityExplanation.sample_size
    : null;
  const demotion = qualityExplanation?.demotion && typeof qualityExplanation.demotion === 'object'
    ? qualityExplanation.demotion
    : null;
  const recoveryCondition = qualityExplanation?.recovery_condition || guidance?.recovery_condition;
  const guidanceSteps = guidanceStepsForRole(guidance, manage);
  const gTitle = guidanceTitleForRole(guidance, manage);
  const gSummary = guidanceSummaryForRole(guidance, manage);

  return (
    <div className="oc-health-modal-body">
      {(reviewFlag || degradedReason) && (
        <div className="oc-health-alerts">
          {reviewFlag && <span className="oc-health-review">待复审{reviewReasons.length ? ` · ${reviewReasons.join('；')}` : ''}</span>}
          {degradedReason && <span className="oc-health-degraded">降权原因：{degradedReason}</span>}
        </div>
      )}

      {guidance && guidance.applicable !== false && (
        <div className="oc-health-guidance">
          <span className="oc-health-guidance-title">{gTitle}</span>
          {gSummary && <span className="oc-health-guidance-summary">{gSummary}</span>}
          {guidanceSteps.length > 0 && (
            <ol className="oc-health-steps">
              {guidanceSteps.map((step, index) => <li key={index}>{step}</li>)}
            </ol>
          )}
        </div>
      )}

      <div className="oc-health-section">
        <div className="oc-health-quality">
          {hasScore ? (
            <span className={`oc-health-score is-${qualityTone(score)}`}>
              质量分 <b>{scoreText}</b>
            </span>
          ) : (
            <span className="oc-muted">近 24h 暂无调用样本（默认中性分）</span>
          )}
          {hasSelected && (
            <span className="oc-health-metric">
              近24h被选中 <b>{formatNumber(rawSelected)}</b> 次
            </span>
          )}
          {rate && (
            <span className="oc-health-metric">
              成功率 <b>{rate}</b>
            </span>
          )}
        </div>
        {qualityExplanation && (
          <div className="oc-health-explain-body">
            {qualityExplanation.summary && <p>{String(qualityExplanation.summary)}</p>}
            {componentRows.length > 0 && (
              <ul className="oc-health-components">
                {componentRows.map((item) => (
                  <li key={item.key}>
                    <b>{item.label}</b>
                    <span>权重 {item.weightText}</span>
                    <span>贡献 {item.contributionText}</span>
                    {item.neutral && <em>中性值</em>}
                    <small>{item.detail}</small>
                  </li>
                ))}
              </ul>
            )}
            {faultItems.length > 0 && (
              <div className="oc-health-faults">
                {faultItems.map((item) => (
                  <span key={item.key}>{item.label} <b>{item.value}</b></span>
                ))}
              </div>
            )}
            {sampleSize && (
              <div className="oc-health-samples">
                有效样本 <b>{formatNumber(sampleSize.effective)}</b>
                <span> · 原始 {formatNumber(sampleSize.raw_24h)} 条</span>
                <span> · 成功 {formatNumber(sampleSize.successes)}</span>
              </div>
            )}
            {demotion?.degraded && (
              <div className="oc-health-demotion">
                降权原因：{demotion.reason || degradedReason || '待确认'}
              </div>
            )}
            {recoveryCondition && (
              <div className="oc-health-recovery">
                恢复条件：{recoveryCondition}
              </div>
            )}
          </div>
        )}
      </div>

      {precheck && (
        <div className="oc-health-precheck">
          <div className="oc-health-precheck-head">
            <span className={`oc-health-pass ${precheck.passed ? 'is-pass' : 'is-fail'}`}>
              {precheck.passed ? '预检通过' : '预检未通过'}
            </span>
            {precheck.checked_at && (
              <Tooltip title={String(precheck.checked_at)}>
                <span className="oc-health-time">{fmtTime(precheck.checked_at)}</span>
              </Tooltip>
            )}
          </div>
          {checkKeys.length > 0 && (
            <div className="oc-health-checks">
              {checkKeys.map((key) => {
                const item = checks[key];
                const passed = !!(item && typeof item === 'object' ? item.passed : item);
                const label = PRECHECK_LABELS[key] || key;
                const detail = item && typeof item === 'object' ? item.detail : undefined;
                return (
                  <Tooltip key={key} title={detail || undefined}>
                    <span className={`oc-health-check ${passed ? 'is-pass' : 'is-fail'}`}>
                      <span className="oc-health-mark">{passed ? '✓' : '✗'}</span>
                      <span>{label}</span>
                      <em>{passed ? '通过' : '未通过'}</em>
                    </span>
                  </Tooltip>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const col = (title, dataIndex, render) => ({ title, dataIndex, render, ellipsis: true });
const amount = (v) => Number(Number(v || 0).toFixed(8));

function usePolicy() {
  const [c, set] = useState();
  const { message } = App.useApp();
  useEffect(() => {
    api(`${url}/policy`).then(set).catch((e) => message.error(e.message));
  }, []);
  return [c, (v) => set((old) => ({ ...old, ...v })), message];
}

export function Policy({ apps }) {
  const [c, set, message] = usePolicy();
  const appById = useMemo(() => new Map((apps || []).map((a) => [a.id, a])), [apps]);
  if (!c) return <div role="status" aria-label="正在加载托管策略" aria-busy="true"><Skeleton active /></div>;
  const savePolicy = () => {
    const problem = numberRangeError(c.fee, '托管手续费百分比', 0, 100)
      || nonNegativeIntegerError(c.limit, '每人托管账户上限');
    if (problem) { message.error(problem); return; }
    api(`${url}/policy`, { method: 'PUT', body: c })
      .then(() => message.success('托管设置已保存'))
      .catch((e) => message.error(e.message));
  };
  return (
    <div className="oc-policy-form">
      <div className="oc-policy-field">
        <label className="oc-policy-label">允许托管的应用</label>
        <Select
          mode="multiple"
          aria-label="允许上传的应用"
          placeholder="暂不开放托管"
          value={c.apps}
          options={apps.map(appOption)}
          onChange={(nextApps) => set({ apps: nextApps })}
          tagRender={({ value, closable, onClose }) => {
            const app = appById.get(value);
            return (
              <Tag
                closable={closable}
                onClose={onClose}
                onMouseDown={(e) => { e.preventDefault(); e.stopPropagation(); }}
                className="oc-policy-tag"
              >
                <LoadingIcon src={app?.icon} size={14} fallback={app?.short || value} />
                <span>{app?.short || app?.name || value}</span>
              </Tag>
            );
          }}
        />
      </div>
      <div className="oc-policy-grid">
        <div className="oc-policy-field">
          <label className="oc-policy-label">平台手续费</label>
          <InputNumber
            aria-label="托管手续费百分比"
            style={{ width: '100%' }}
            min={0}
            max={100}
            suffix="%"
            value={c.fee}
            onChange={(fee) => set({ fee })}
          />
        </div>
        <div className="oc-policy-field">
          <label className="oc-policy-label">每人托管上限</label>
          <InputNumber
            aria-label="每人托管账户上限"
            style={{ width: '100%' }}
            min={0}
            precision={0}
            placeholder="0 表示不限"
            value={c.limit}
            onChange={(limit) => set({ limit })}
          />
          <small className="oc-policy-hint">填 0 不限数量（计入待审核账户）</small>
        </div>
      </div>
      <div>
        <Button type="primary" onClick={savePolicy}>
          保存托管设置
        </Button>
      </div>
    </div>
  );
}

const LEDGER_KIND_LABELS = { earn: '收益', refund: '冲正', fee: '手续费', adjust: '调整' };
const LEDGER_STATE_LABELS = { pending: '待结算', available: '已入账', voided: '已作废' };
const LEDGER_STATE_COLORS = { pending: 'warning', available: 'success', voided: 'default' };
const shortTime = (value) => fmtTime(value);

function EarningsStat({ label, value, tone }) {
  return (
    <div className={`oc-earn-stat${tone ? ` is-${tone}` : ''}`}>
      <span className="oc-earn-stat-label">{label}</span>
      <span className="oc-earn-stat-value">{fmtOD(value)}</span>
      <small>OD币</small>
    </div>
  );
}

function EarningsEmpty({ loading }) {
  return loading
    ? <div role="status" aria-label="正在加载收益记录" aria-busy="true"><Skeleton active paragraph={{ rows: 3 }} /></div>
    : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无收益记录" />;
}

const BUDGET_ACTION_LABELS = {
  increase: '建议提高',
  decrease: '建议下调',
  keep: '建议维持',
  no_data: '暂无数据',
};

function EarningsInsights({ forecast, advice }) {
  const hasData = !!forecast?.has_data;
  const recommendation = advice?.recommendation && typeof advice.recommendation === 'object'
    ? advice.recommendation
    : {};
  const action = recommendation.action || advice?.action || 'no_data';
  const actionLabel = recommendation.title || BUDGET_ACTION_LABELS[action] || '暂无数据';
  const reason = recommendation.reason || advice?.reason || '';
  if (!hasData) {
    return (
      <div className="oc-insights-empty">
        <span className="oc-earnings-subtitle">收益预测与预算建议</span>
        <span className="oc-muted">
          {forecast?.reason || advice?.reason || '暂无收益数据，暂无法生成收益预测与预算建议'}
        </span>
      </div>
    );
  }

  const windows = forecast?.windows && typeof forecast.windows === 'object' ? forecast.windows : {};
  const w7 = windows['7d'] && typeof windows['7d'] === 'object' ? windows['7d'] : {};
  const w30 = windows['30d'] && typeof windows['30d'] === 'object' ? windows['30d'] : {};
  const expected = forecast?.expected && typeof forecast.expected === 'object' ? forecast.expected : {};
  const dailyRange = expected.daily && typeof expected.daily === 'object' ? expected.daily : {};
  const pending = forecast?.pending && typeof forecast.pending === 'object' ? forecast.pending : {};
  const budget = forecast?.budget && typeof forecast.budget === 'object' ? forecast.budget : {};
  const current = advice?.current && typeof advice.current === 'object' ? advice.current : {};
  const currentBudget = current.daily_budget_od ?? budget.daily_budget_od;
  const suggestedBudget = recommendation.suggested_daily_budget_od ?? advice?.suggested_daily_budget_od;
  const suggestedPercent = recommendation.suggested_percent ?? advice?.suggested_percent;
  const adjustment = recommendation.adjustment_percent ?? advice?.adjustment_percent;
  const explanation = Array.isArray(forecast?.explanation) ? forecast.explanation : [];
  const adviceReasons = Array.isArray(recommendation.reasons)
    ? recommendation.reasons
    : Array.isArray(advice?.reasons) ? advice.reasons : [];
  const qualityScore = budget.quality_score;
  const qualityFactor = budget.quality_factor;

  return (
    <section className="oc-insights" aria-label="收益预测与预算建议">
      <div className="oc-insights-grid">
        <div className="oc-insight-card is-forecast">
          <div className="oc-insight-head">
            <span className="oc-earnings-subtitle">收益预测</span>
            <span className="oc-insight-badge is-muted">仅供参考</span>
          </div>
          <div className="oc-insight-metrics">
            <div>
              <small>近7天日均</small>
              <b>{fmtOD(w7.avg_daily_od)}</b>
              <span>OD币</span>
            </div>
            <div>
              <small>近30天日均</small>
              <b>{fmtOD(w30.avg_daily_od)}</b>
              <span>OD币</span>
            </div>
            <div>
              <small>预计每日区间</small>
              <b>{fmtOD(dailyRange.low_od)} ~ {fmtOD(dailyRange.high_od)}</b>
              <span>OD币</span>
            </div>
          </div>
          <div className="oc-insight-line">
            <span>待结算 <b>{fmtOD(pending.total_od)}</b> OD币</span>
            <span>7天内到期 <b>{fmtOD(pending.next_7d_od)}</b> OD币</span>
            <span>已到期 <b>{fmtOD(pending.overdue_od)}</b> OD币</span>
          </div>
          {budget.available && (
            <div className="oc-insight-line">
              <span>当前日预算 <b>{fmtOD(budget.daily_budget_od)}</b> OD币</span>
              {qualityScore != null && <span>质量分均值 <b>{formatNumber(qualityScore, { maximumFractionDigits: 2 })}</b></span>}
              {qualityFactor != null && <span>质量系数 <b>{formatNumber(qualityFactor, { maximumFractionDigits: 3 })}</b></span>}
            </div>
          )}
          {explanation.length > 0 && (
            <details className="oc-insight-details">
              <summary>预测口径与明细</summary>
              <ul>
                {explanation.map((line, index) => <li key={index}>{String(line)}</li>)}
              </ul>
            </details>
          )}
        </div>
        <div className="oc-insight-card is-advice">
          <div className="oc-insight-head">
            <span className="oc-earnings-subtitle">预算建议</span>
            <span className={`oc-insight-badge is-${budgetAdviceTone(action)}`}>{actionLabel}</span>
          </div>
          {reason && <div className="oc-insight-advice-reason">{String(reason)}</div>}
          <div className="oc-insight-line">
            {currentBudget != null && <span>当前日预算 <b>{fmtOD(currentBudget)}</b> OD币</span>}
            {suggestedBudget != null && <span>建议日预算 <b>{fmtOD(suggestedBudget)}</b> OD币</span>}
            {suggestedPercent != null && <span>建议比例 <b>{formatNumber(suggestedPercent, { maximumFractionDigits: 2 })}%</b></span>}
            {adjustment != null && Number(adjustment) !== 0 && (
              <span>调整幅度 <b>{Number(adjustment) > 0 ? '+' : ''}{formatNumber(adjustment, { maximumFractionDigits: 2 })}%</b></span>
            )}
          </div>
          {adviceReasons.length > 0 && (
            <details className="oc-insight-details">
              <summary>建议依据</summary>
              <ul>
                {adviceReasons.map((line, index) => <li key={index}>{String(line)}</li>)}
              </ul>
            </details>
          )}
        </div>
      </div>
    </section>
  );
}

function OwnerEarnings({ embedded = false, modelIcons = {} }) {
  const { message } = App.useApp();
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const load = () => {
    setLoading(true);
    api(`${url}/earnings`)
      .then(setData)
      .catch((e) => message.error(e.message))
      .finally(() => setLoading(false));
  };
  useEffect(() => { load(); }, []);

  const summary = data?.summary || {};
  const daily = data?.daily || [];
  const recent = data?.entries || data?.recent || [];
  const dailyColumns = [
    { title: '日期', dataIndex: 'date', width: 100 },
    {
      title: '笔数',
      dataIndex: 'entries',
      width: 88,
      render: (v, r) => (
        <Tooltip title={`收益 ${r.earn_entries || 0} 笔 · 冲正 ${r.refund_entries || 0} 笔`}>
          <span>{v || 0} <small className="oc-muted">({r.earn_entries || 0}/{r.refund_entries || 0})</small></span>
        </Tooltip>
      ),
    },
    {
      title: '收益净额 (OD币)',
      dataIndex: 'income_od',
      align: 'right',
      render: (v, r) => (
        <Tooltip title={`收益 ${fmtOD(r.earn_od)} · 冲正 ${fmtOD(r.refund_od)}`}>
          <span className={Number(v) < 0 ? 'oc-earn-neg' : ''}>{fmtOD(v)}</span>
        </Tooltip>
      ),
    },
    {
      title: '手续费 (OD币)',
      dataIndex: 'fee_od',
      align: 'right',
      render: (v) => fmtOD(v),
    },
  ];
  const entryColumns = [
    { title: '时间', dataIndex: 'created_at', width: 128, render: shortTime },
    { title: '账户', dataIndex: 'aid', width: 64, render: (v) => `#${v}` },
    {
      title: '类型',
      dataIndex: 'kind',
      width: 70,
      render: (v, r) => (
        <Tag bordered={false} color={v === 'refund' ? 'red' : v === 'earn' ? 'blue' : 'default'} title={r.detail?.reason || undefined}>
          {LEDGER_KIND_LABELS[v] || v}
        </Tag>
      ),
    },
    {
      title: '状态',
      dataIndex: 'state',
      width: 74,
      render: (v) => <Tag bordered={false} color={LEDGER_STATE_COLORS[v] || 'default'}>{LEDGER_STATE_LABELS[v] || v}</Tag>,
    },
    {
      title: '模型',
      dataIndex: 'model',
      width: 152,
      ellipsis: true,
      render: (v, r) => (v ? (
        <span className="entity-opt">
          <ModelIcon
            app={{ id: r.app || 'gateway', icon: '/static/icons/odai-logo.png' }}
            model={{ id: v, name: v }}
            icons={modelIcons}
            size={15}
          />
          <span>{v}</span>
        </span>
      ) : <span className="oc-muted">—</span>),
    },
    { title: '扣费', dataIndex: 'charge_od', width: 88, align: 'right', render: (v) => fmtOD(v) },
    { title: '手续费', dataIndex: 'fee_od', width: 82, align: 'right', render: (v) => fmtOD(v) },
    {
      title: '收益',
      dataIndex: 'income_od',
      width: 92,
      align: 'right',
      render: (v) => <span className={Number(v) < 0 ? 'oc-earn-neg' : ''}>{fmtOD(v)}</span>,
    },
    {
      title: '可用时间',
      dataIndex: 'available_at',
      width: 128,
      render: (v, r) => (r.state === 'pending' ? shortTime(v) : r.state === 'available' ? '已入账' : '—'),
    },
  ];

  return (
    <div className={embedded ? 'oc-earnings-panel is-embedded' : 'oc-panel oc-earnings-panel'}>
      <div className="oc-toolbar-row">
        <span className="oc-bar-title">
          {!embedded && '我的收益'}
          <span className="oc-count-badge">{summary.entries || 0} 笔</span>
        </span>
        <div className="oc-toolbar-right">
          <span className="oc-summary-pill">
            <span>手续费合计 <b>{fmtOD(summary.total_fee_od)}</b> OD币</span>
          </span>
          <Button size="small" icon={<ReloadOutlined aria-hidden />} loading={loading} onClick={load}>刷新</Button>
        </div>
      </div>
      <div className="oc-earn-stats">
        <EarningsStat label="待结算" value={summary.pending_od} tone="pending" />
        <EarningsStat label="已入账" value={summary.available_od} tone="available" />
        <EarningsStat label="累计收益" value={summary.total_income_od} tone="total" />
      </div>
      {data && (
        <EarningsInsights
          forecast={data.forecast || data.insights?.forecast}
          advice={data.budget_advice || data.budget_suggestion || data.insights?.budget_advice}
        />
      )}
      {loading && !data ? <EarningsEmpty loading /> : (
        <div className="oc-earnings-grid">
          <section className="oc-earnings-section">
            <div className="oc-earnings-subtitle">
              近 30 天按日明细
              <span className="oc-count-badge">{daily.length} 天</span>
            </div>
            <Table
              size="small"
              className="usage-table oc-earnings-table"
              rowKey="date"
              pagination={false}
              scroll={{ x: 'max-content', y: 246 }}
              dataSource={daily}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="近 30 天暂无收益" /> }}
              columns={dailyColumns}
            />
          </section>
          <section className="oc-earnings-section">
            <div className="oc-earnings-subtitle">
              最近账本明细
              <span className="oc-count-badge">{recent.length} 条</span>
            </div>
            <Table
              size="small"
              className="usage-table oc-earnings-table"
              rowKey="id"
              pagination={false}
              scroll={{ x: 'max-content', y: 246 }}
              dataSource={recent}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无账本明细" /> }}
              columns={entryColumns}
            />
          </section>
        </div>
      )}
    </div>
  );
}

function AdminEarnings({ embedded = false }) {
  const { message } = App.useApp();
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const load = () => {
    setLoading(true);
    api(`${url}/earnings/admin`)
      .then(setData)
      .catch((e) => message.error(e.message))
      .finally(() => setLoading(false));
  };
  useEffect(() => { load(); }, []);

  const summary = data?.summary || {};
  const refunds = data?.refunds || data?.refund_records || [];
  const owners = data?.top_owners || [];
  const ownerCell = (v, r) => (
    <span className="oc-user-cell">
      <LoadingIcon className="facet-avatar" size={20} src={r.avatar} fallback={v || `#${r.owner}`} />
      <span>{v || `#${r.owner}`}</span>
    </span>
  );
  const ownerColumns = [
    { title: '号主', dataIndex: 'username', width: 132, ellipsis: true, render: ownerCell },
    { title: '待结算', dataIndex: 'pending_od', width: 92, align: 'right', render: (v) => fmtOD(v) },
    { title: '已入账', dataIndex: 'available_od', width: 92, align: 'right', render: (v) => fmtOD(v) },
    { title: '累计收益', dataIndex: 'total_income_od', width: 102, align: 'right', render: (v) => fmtOD(v) },
    { title: '手续费', dataIndex: 'total_fee_od', width: 88, align: 'right', render: (v) => fmtOD(v) },
    { title: '笔数', dataIndex: 'entries', width: 62, align: 'right' },
  ];
  const refundColumns = [
    { title: '时间', dataIndex: 'created_at', width: 128, render: shortTime },
    { title: '号主', dataIndex: 'username', width: 118, ellipsis: true, render: ownerCell },
    { title: '账户', dataIndex: 'aid', width: 64, render: (v) => `#${v}` },
    {
      title: '状态',
      dataIndex: 'state',
      width: 74,
      render: (v) => <Tag bordered={false} color={LEDGER_STATE_COLORS[v] || 'default'}>{LEDGER_STATE_LABELS[v] || v}</Tag>,
    },
    {
      title: '冲正金额',
      dataIndex: 'income_od',
      width: 98,
      align: 'right',
      render: (v) => <span className="oc-earn-neg">{fmtOD(v)}</span>,
    },
    { title: '手续费', dataIndex: 'fee_od', width: 84, align: 'right', render: (v) => fmtOD(v) },
    {
      title: '原因',
      dataIndex: 'reason',
      width: 144,
      ellipsis: true,
      render: (v) => v || <span className="oc-muted">—</span>,
    },
    {
      title: '操作人',
      dataIndex: 'actor',
      width: 92,
      ellipsis: true,
      render: (v) => v || <span className="oc-muted">—</span>,
    },
  ];

  return (
    <div className={embedded ? 'oc-earnings-panel is-embedded' : 'oc-panel oc-earnings-panel'}>
      <div className="oc-toolbar-row">
        <span className="oc-bar-title">
          {!embedded && '平台收益汇总'}
          <span className="oc-count-badge">{summary.entries || 0} 笔</span>
        </span>
        <div className="oc-toolbar-right">
          <span className="oc-summary-pill">
            <span>手续费净额 <b>{fmtOD(summary.total_fee_od)}</b> OD币</span>
          </span>
          <Button size="small" icon={<ReloadOutlined aria-hidden />} loading={loading} onClick={load}>刷新</Button>
        </div>
      </div>
      <div className="oc-earn-stats oc-earn-stats--admin">
        <EarningsStat label="平台手续费净额" value={summary.total_fee_od} tone="fee" />
        <EarningsStat label="待结算总额" value={summary.pending_od} tone="pending" />
        <EarningsStat label="已入账总额" value={summary.available_od} tone="available" />
        <EarningsStat label="累计收益" value={summary.total_income_od} tone="total" />
      </div>
      {loading && !data ? <EarningsEmpty loading /> : (
        <div className="oc-earnings-grid">
          <section className="oc-earnings-section">
            <div className="oc-earnings-subtitle">
              号主收益 Top
              <span className="oc-count-badge">{owners.length}</span>
            </div>
            <Table
              size="small"
              className="usage-table oc-earnings-table"
              rowKey={(r) => String(r.owner)}
              pagination={false}
              scroll={{ x: 'max-content', y: 220 }}
              dataSource={owners}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无号主收益" /> }}
              columns={ownerColumns}
            />
          </section>
          <section className="oc-earnings-section">
            <div className="oc-earnings-subtitle">
              最近冲正记录
              <span className="oc-count-badge">{refunds.length}</span>
            </div>
            <Table
              size="small"
              className="usage-table oc-earnings-table"
              rowKey="id"
              pagination={false}
              scroll={{ x: 'max-content', y: 220 }}
              dataSource={refunds}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无冲正记录" /> }}
              columns={refundColumns}
            />
          </section>
        </div>
      )}
    </div>
  );
}

export function Invite({ uid, go }) {
  const [c] = usePolicy();
  const key = `hosting-invite-${uid}`;
  const [open, set] = useState(() => Number(localStorage.getItem(key) || 0) < Date.now());
  if (!open || !c?.apps.length) return null;
  function close() {
    localStorage.setItem(key, String(Date.now() + 86400000));
    set(false);
  }
  return (
    <Modal open centered width={420} footer={null} onCancel={close}>
      <div style={{ background: 'radial-gradient(ellipse at top,#e0ebff,transparent 75%)', textAlign: 'center', padding: '32px 12px 12px' }}>
        <Avatar size={56} style={{ background: '#355ce6' }} icon={<CloudUploadOutlined aria-hidden />} />
        <h2>让闲置额度变成 OD币</h2>
        <p>托管账户通过审核后，每收到 100 OD币调用费，<br />你可获得 <b>{amount(100 - c.fee)} OD币</b>，平台收取 {c.fee}%。</p>
        <Button type="primary" onClick={() => { close(); go('hosting'); }}>查看我的托管</Button>
        <Button type="text" onClick={() => { close(); localStorage.setItem(key, '9999999999999'); }}>不再提醒</Button>
      </div>
    </Modal>
  );
}

const accountState = (r) => (
  r.state_label || (r.draft ? '待设置额度' : r.pending_by ? '待审核'
    : r.stopped ? '管理停用'
      : r.paused ? '已暂停'
        : r.suspended ? '探测恢复中'
          : !r.groups?.some((g) => !g.endsWith('（停用）')) ? '未分配'
            : '已启用')
);

const SUMMARY_STATE_LABELS = {
  draft: '待设置额度',
  pending: '待审核',
  active: '已启用',
  paused: '已暂停',
  suspended: '管理停用',
  degraded: '探测恢复中',
  rejected: '已驳回',
  withdrawn: '已撤回',
};

const SUMMARY_STATE_COLORS = {
  draft: 'processing',
  pending: 'warning',
  active: 'success',
  paused: 'default',
  suspended: 'error',
  degraded: 'error',
  rejected: 'error',
  withdrawn: 'default',
};

const QUALITY_BUCKET_META = [
  ['<60', '低分 <60', 'bad'],
  ['60-80', '60-80', 'warn'],
  ['80-90', '80-90', 'mid'],
  ['90+', '90+', 'good'],
];

const summaryNumber = (value) => {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
};

const fmtSummaryNumber = (value) => formatNumber(summaryNumber(value), {
  maximumFractionDigits: 2,
});

function QueueActionButtons({ item, manage, confirm, confirmReject }) {
  const one = [item.aid];
  if (item.state === 'pending') {
    return manage ? (
      <Space size={4}>
        <Button size="small" type="primary" onClick={() => confirm('通过审核', 'approve', one)}>通过</Button>
        <Button size="small" danger onClick={() => confirmReject('驳回申请', one)}>驳回</Button>
      </Space>
    ) : (
      <Button size="small" danger onClick={() => confirm('撤回申请', 'withdraw', one)}>撤回</Button>
    );
  }
  const paused = manage ? !!item.stopped : !!item.paused;
  const label = manage ? (paused ? '恢复启用' : '管理停用') : (paused ? '恢复' : '暂停');
  return (
    <Button size="small" onClick={() => confirm(label, paused ? 'resume' : 'pause', one)}>
      {label}
    </Button>
  );
}

function HostingSummaryPanel({
  summary, queues, apps = [], manage, confirm, confirmReject, onInspectItem, embedded = false,
}) {
  if (!summary || typeof summary !== 'object') return null;
  const appById = new Map((apps || []).map((item) => [item.id, item]));
  const states = summary.states && typeof summary.states === 'object' ? summary.states : {};
  const budget = summary.budget && typeof summary.budget === 'object' ? summary.budget : {};
  const tokens = budget.tokens && typeof budget.tokens === 'object' ? budget.tokens : {};
  const quality = summary.quality && typeof summary.quality === 'object' ? summary.quality : {};
  const buckets = quality.buckets && typeof quality.buckets === 'object' ? quality.buckets : {};
  const queueData = queues && typeof queues === 'object' ? queues : {};

  const totalAccounts = summaryNumber(summary.accounts);
  const usedOd = summaryNumber(budget.used_od);
  const budgetOd = summaryNumber(budget.budget_od);
  const remainingOd = summaryNumber(budget.remaining_od);
  const reservedOd = summaryNumber(budget.reserved_od);
  const budgetConfigured = summaryNumber(budget.accounts) > 0 || budgetOd > 0 || usedOd > 0;
  const budgetPct = budgetOd > 0 ? Math.min(100, Math.max(0, (usedOd / budgetOd) * 100)) : 0;
  const tokenAccounts = summaryNumber(tokens.accounts);

  const qualityBuckets = QUALITY_BUCKET_META.map(([key, label, tone]) => ({
    key, label, tone, count: summaryNumber(buckets[key]),
  }));
  const qualityNoData = summaryNumber(quality.no_data);
  const qualityTotal = qualityBuckets.reduce((sum, item) => sum + item.count, 0) + qualityNoData;
  const reviewSla = summary.review_sla && typeof summary.review_sla === 'object'
    ? summary.review_sla
    : summary.sla && typeof summary.sla === 'object' ? summary.sla : null;
  const slaPending = reviewSla ? summaryNumber(reviewSla.pending) : 0;
  const slaOverdue = reviewSla ? summaryNumber(reviewSla.overdue) : 0;

  const queueTotal = summaryNumber(summary.pending) + summaryNumber(summary.degraded) + summaryNumber(summary.review);
  const queueGroups = [
    {
      key: 'pending',
      title: '待审核队列',
      count: summaryNumber(summary.pending),
      items: Array.isArray(queueData.pending) ? queueData.pending.filter((item) => item && typeof item === 'object') : [],
    },
    {
      key: 'degraded',
      title: '降权 / 探测恢复队列',
      count: summaryNumber(summary.degraded),
      items: Array.isArray(queueData.degraded) ? queueData.degraded.filter((item) => item && typeof item === 'object') : [],
    },
    {
      key: 'review',
      title: '待复审队列',
      count: summaryNumber(summary.review),
      items: Array.isArray(queueData.review) ? queueData.review.filter((item) => item && typeof item === 'object') : [],
    },
  ].filter((group) => group.count > 0 || group.items.length > 0);

  return (
    <div className={embedded ? 'oc-host-summary is-embedded' : 'oc-panel oc-host-summary'}>
      {!embedded && (
        <div className="oc-toolbar-row">
          <span className="oc-bar-title">
            托管运营概览
            <span className="oc-count-badge">{totalAccounts} 个账户</span>
          </span>
        </div>
      )}

      <div className={`oc-host-stats${embedded ? ' is-embedded' : ''}`}>
        <section className="oc-host-stat">
          <div className="oc-host-stat-head">
            <span>账户池</span>
            <b>{totalAccounts}</b>
          </div>
          <div className="oc-host-state-tags">
            {Object.entries(states).filter(([, count]) => summaryNumber(count) > 0).map(([state, count]) => (
              <Tag key={state} bordered={false} color={SUMMARY_STATE_COLORS[state] || 'default'}>
                {SUMMARY_STATE_LABELS[state] || state} {summaryNumber(count)}
              </Tag>
            ))}
          </div>
        </section>

        <section className="oc-host-stat">
          <div className="oc-host-stat-head">
            <span>今日预算消耗</span>
            <b>{budgetConfigured ? <>{fmtOD(usedOd)} <small>OD币</small></> : <small>未配置</small>}</b>
          </div>
          {budgetConfigured ? (
            <>
              <div className="oc-host-meter" aria-hidden="true">
                <span style={{ width: `${budgetPct}%` }} />
              </div>
              <div className="oc-host-budget-line">
                <span>预算 <b>{fmtOD(budgetOd)}</b></span>
                <span>剩余 <b>{fmtOD(remainingOd)}</b></span>
                {reservedOd > 0 && <span>预留 <b>{fmtOD(reservedOd)}</b></span>}
              </div>
            </>
          ) : (
            <div className="oc-host-budget-line">
              <span className="oc-muted">当前无账户设置日预算上限</span>
            </div>
          )}
          {tokenAccounts > 0 && (
            <div className="oc-host-budget-line is-token">
              <span>Token 已用 <b>{fmtSummaryNumber(tokens.used)}</b></span>
              <span>预算 <b>{fmtSummaryNumber(tokens.budget)}</b></span>
              <span>剩余 <b>{fmtSummaryNumber(tokens.remaining)}</b></span>
            </div>
          )}
        </section>

        <section className="oc-host-stat">
          <div className="oc-host-stat-head">
            <span>质量分分布</span>
            <b>{qualityTotal}</b>
          </div>
          <div className="oc-host-quality-bar" aria-hidden="true">
            {qualityBuckets.map((item) => item.count > 0 && (
              <span
                key={item.key}
                data-tone={item.tone}
                style={{ width: `${(item.count / Math.max(1, qualityTotal)) * 100}%` }}
              />
            ))}
            {qualityNoData > 0 && (
              <span data-tone="none" style={{ width: `${(qualityNoData / Math.max(1, qualityTotal)) * 100}%` }} />
            )}
          </div>
          <div className="oc-host-quality-legend">
            {qualityBuckets.map((item) => (
              <span key={item.key} data-tone={item.tone}>
                <i />{item.label} <b>{item.count}</b>
              </span>
            ))}
            <span data-tone="none"><i />无数据 <b>{qualityNoData}</b></span>
          </div>
        </section>

        <section className="oc-host-stat">
          <div className="oc-host-stat-head">
            <span>待处理队列</span>
            <b>{queueTotal}</b>
          </div>
          <div className="oc-host-queue-counters">
            <span className="is-pending">待审核 <b>{summaryNumber(summary.pending)}</b></span>
            <span className="is-degraded">探测恢复中 <b>{summaryNumber(summary.degraded)}</b></span>
            <span className="is-review">待复审 <b>{summaryNumber(summary.review)}</b></span>
          </div>
        </section>
      </div>

      {manage && reviewSla && (
        slaPending > 0 ? (
          <div className="oc-host-sla" aria-label="审核队列 SLA 统计">
            <div className="oc-host-sla-head">
              <span>审核队列 SLA</span>
              <small>超时阈值 &gt;{formatNumber(summaryNumber(reviewSla.overdue_hours) || 24)}h</small>
            </div>
            <div className="oc-host-sla-stats">
              <span>待审核 <b>{slaPending}</b></span>
              <span>最长等待 <b>{formatWaitDuration(reviewSla.longest_wait_seconds)}</b></span>
              <span>平均等待 <b>{formatWaitDuration(reviewSla.average_wait_seconds)}</b></span>
              <span>中位等待 <b>{formatWaitDuration(reviewSla.median_wait_seconds)}</b></span>
              <span className={slaOverdue > 0 ? 'is-overdue' : 'is-ok'}>
                超时数量 <b>{slaOverdue}</b>
              </span>
              {reviewSla.oldest?.aid != null && (
                <span className="oc-host-sla-oldest">
                  最久等待 <b>#{reviewSla.oldest.aid}</b>
                </span>
              )}
            </div>
          </div>
        ) : (
          <div className="oc-host-sla is-idle" aria-label="审核队列 SLA 统计">
            <span>审核队列空闲</span>
            <small>超时阈值 &gt;{formatNumber(summaryNumber(reviewSla.overdue_hours) || 24)}h</small>
          </div>
        )
      )}

      {queueGroups.length > 0 ? (
        <div className="oc-host-queues">
          {queueGroups.map((group) => (
            <section key={group.key} className="oc-host-queue">
              <div className="oc-host-queue-title">
                <span>{group.title}</span>
                <span className="oc-count-badge">{group.count}</span>
                {group.items.length < group.count && <small>前 {group.items.length} 个</small>}
              </div>
              <div className="oc-host-queue-list">
                {group.items.length === 0 ? (
                  <span className="oc-muted">暂无可展示账户</span>
                ) : group.items.map((item) => {
                  const appInfo = appById.get(item.app);
                  const gTitle = guidanceTitleForRole(item.recovery_guidance, manage);
                  return (
                    <div className="oc-host-queue-row" key={`${group.key}-${item.aid}`}>
                      <div className="oc-host-queue-main">
                        <LoadingIcon
                          src={appInfo?.icon}
                          fallback={appInfo?.short || item.app || '#'}
                          size={18}
                        />
                        <span className="oc-host-queue-name">{item.name || `#${item.aid}`}</span>
                        <span className="oc-queue-app-meta">{appInfo?.short || item.app} · #{item.aid}</span>
                        <Tag bordered={false} color={SUMMARY_STATE_COLORS[item.state] || 'default'}>
                          {item.state_label || SUMMARY_STATE_LABELS[item.state] || item.state}
                        </Tag>
                        {group.key === 'review' && (
                          <Tooltip title={(Array.isArray(item.review_reasons) ? item.review_reasons : []).join('；') || undefined}>
                            <span className="oc-host-queue-flag">待复审</span>
                          </Tooltip>
                        )}
                        {group.key === 'degraded' && item.degraded_reason && (
                          <Tooltip title={String(item.degraded_reason)}>
                            <span className="oc-host-queue-reason">{String(item.degraded_reason)}</span>
                          </Tooltip>
                        )}
                        {group.key === 'degraded' && !item.degraded_reason && gTitle && (
                          <span className="oc-host-queue-guidance">{gTitle}</span>
                        )}
                        {group.key === 'pending' && item.wait_seconds != null && (
                          <Tooltip title={item.submitted_at ? `提交时间 ${fmtTime(item.submitted_at)}` : undefined}>
                            <span className={`oc-host-queue-wait${item.overdue ? ' is-overdue' : ''}`}>
                              等待 {formatWaitDuration(item.wait_seconds)}
                              {item.overdue ? ' · 已超时' : ''}
                            </span>
                          </Tooltip>
                        )}
                      </div>
                      <Space size={4}>
                        {onInspectItem && (
                          <Button size="small" type="link" onClick={() => onInspectItem(item)}>详情</Button>
                        )}
                        <QueueActionButtons
                          item={item}
                          manage={manage}
                          confirm={confirm}
                          confirmReject={confirmReject}
                        />
                      </Space>
                    </div>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      ) : (
        <div className="oc-host-queues-empty">当前无待处理队列</div>
      )}
    </div>
  );
}

function HostingOpsBar({ summary, manage, onOpenOps, onOpenEarnings }) {
  if (!summary || typeof summary !== 'object') return null;
  const states = summary.states && typeof summary.states === 'object' ? summary.states : {};
  const budget = summary.budget && typeof summary.budget === 'object' ? summary.budget : {};
  const tokens = budget.tokens && typeof budget.tokens === 'object' ? budget.tokens : {};
  const totalAccounts = summaryNumber(summary.accounts);
  const pendingCount = summaryNumber(summary.pending);
  const degradedCount = summaryNumber(summary.degraded);
  const reviewCount = summaryNumber(summary.review);
  const queueTotal = pendingCount + degradedCount + reviewCount;
  const usedOd = summaryNumber(budget.used_od);
  const budgetOd = summaryNumber(budget.budget_od);
  const showBudget = budgetOd > 0 || usedOd > 0 || summaryNumber(tokens.accounts) > 0;

  return (
    <div className="oc-ops-bar">
      <div className="oc-ops-metrics">
        <span className="oc-ops-chip">
          账户池 <b>{totalAccounts}</b>
        </span>
        {Object.entries(states)
          .filter(([state, count]) => summaryNumber(count) > 0 && state !== 'pending' && state !== 'degraded')
          .map(([state, count]) => (
            <Tag key={state} bordered={false} color={SUMMARY_STATE_COLORS[state] || 'default'}>
              {SUMMARY_STATE_LABELS[state] || state} {summaryNumber(count)}
            </Tag>
          ))}
        {pendingCount > 0 && (
          <button type="button" className="oc-ops-alert is-pending" onClick={onOpenOps}>
            待审核 <b>{pendingCount}</b>
          </button>
        )}
        {degradedCount > 0 && (
          <button type="button" className="oc-ops-alert is-degraded" onClick={onOpenOps}>
            探测恢复中 <b>{degradedCount}</b>
          </button>
        )}
        {reviewCount > 0 && (
          <button type="button" className="oc-ops-alert is-review" onClick={onOpenOps}>
            待复审 <b>{reviewCount}</b>
          </button>
        )}
        {showBudget && (
          <span className="oc-ops-chip">
            今日预算 <b>{fmtOD(usedOd)}</b> / {fmtOD(budgetOd)} OD币
          </span>
        )}
      </div>
      <div className="oc-ops-actions">
        <Button size="small" className="oc-ops-btn" icon={<Activity size={13} />} onClick={onOpenOps}>
          运营概览{queueTotal > 0 ? <span className="oc-ops-badge">{queueTotal}</span> : null}
        </Button>
        <Button size="small" className="oc-ops-btn" icon={<Coins size={13} />} onClick={onOpenEarnings}>
          {manage ? '收益汇总' : '收益明细'}
        </Button>
      </div>
    </div>
  );
}

function HostingSkeleton({ manage }) {
  return (
    <div className="oc-page hosting-skeleton" role="status"
      aria-label={manage ? '正在加载账户数据' : '正在加载托管数据'} aria-busy="true">
      <div className="oc-ops-bar" aria-hidden="true">
        <span className="hosting-sk-line is-title" />
        <div className="oc-ops-actions">
          <span className="hosting-sk-line is-btn" />
          <span className="hosting-sk-line is-btn" />
        </div>
      </div>
      <div className="oc-panel hosting-sk-panel" aria-hidden="true">
        <div className="oc-toolbar-row hosting-sk-toolbar">
          <span className="hosting-sk-line is-title" />
          <div className="oc-toolbar-right">
            <span className="hosting-sk-line is-btn" />
            <span className="hosting-sk-line is-btn" />
          </div>
        </div>
        <div className="hosting-sk-facets">
          {[0, 1, 2, 3, 4].map((item) => (
            <span key={item} className="hosting-sk-line is-chip" />
          ))}
        </div>
        <div className="hosting-sk-table">
          {[0, 1, 2, 3, 4, 5].map((row) => (
            <div key={row} className={`hosting-sk-row${row === 0 ? ' is-head' : ''}`}>
              {[0, 1, 2, 3, 4, 5].map((cell) => <i key={cell} />)}
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

export default function Hosting({ load: loadModels, today, setSubset, listRevision, manage, settings, catalogs, apps, accounts, add, openAccount, refresh, run }) {
  const [c, , message] = usePolicy();
  const { modal } = App.useApp();
  const stripRef = useRef(null);
  const seqRef = useRef(0);

  const [d, setD] = useState(null);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [ids, setIds] = useState([]);
  const [batch, setBatch] = useState(false);
  const [cardLimit, setCardLimit] = useState(HOSTING_CARD_INCREMENT);

  // Account filters (card-only on /hosting; server-side table filters on /admin/accounts)
  const [q, setQ] = useState('');
  const [appFilter, setAppFilter] = useState();
  const [statusFilter, setStatusFilter] = useState(() =>
    manage && new URLSearchParams(window.location.search).get('review') === 'pending' ? '待审核' : undefined);
  const [groupFilter, setGroupFilter] = useState();
  const [originFilter, setOriginFilter] = useState();
  const [ownerFilter, setOwnerFilter] = useState();
  const [proxyFilter, setProxyFilter] = useState();
  const [sortBy, setSortBy] = useState('default');

  // Independent usage-table filters on /hosting (NEVER coupled to top card filters)
  const [logQ, setLogQ] = useState('');
  const [logAccount, setLogAccount] = useState();
  const [logUser, setLogUser] = useState();
  const [logGroup, setLogGroup] = useState();
  const [logModel, setLogModel] = useState();
  const [logStatus, setLogStatus] = useState();
  const [logDates, setLogDates] = useState(null);

  // Modals / dialogs
  const [queue, setQueue] = useState([]);
  const [runs, setRuns] = useState(null);
  const [focus, setFocus] = useState(null);
  const [healthRow, setHealthRow] = useState(null);
  const [opsOpen, setOpsOpen] = useState(false);
  const [earningsOpen, setEarningsOpen] = useState(false);

  const path = useMemo(() => {
    const params = new URLSearchParams({ manage: String(!!manage), page: String(page) });
    if (manage) {
      if (q.trim()) params.set('q', q.trim());
      if (appFilter) params.set('app', appFilter);
      if (groupFilter) params.set('group', groupFilter);
      if (originFilter) params.set('origin', originFilter);
      if (statusFilter) params.set('status', statusFilter);
      if (ownerFilter) params.set('owner', ownerFilter);
      if (proxyFilter) params.set('proxy', proxyFilter);
      if (sortBy && sortBy !== 'default') params.set('sort', sortBy);
    } else {
      if (logQ.trim()) params.set('log_q', logQ.trim());
      if (logAccount) params.set('log_account', String(logAccount));
      if (logUser) params.set('log_user', logUser);
      if (logGroup) params.set('log_group', logGroup);
      if (logModel) params.set('log_model', logModel);
      if (logStatus) params.set('log_status', String(logStatus));
      if (logDates?.[0] && logDates?.[1]) {
        params.set('log_from', logDates[0].format('YYYY-MM-DD'));
        params.set('log_to', logDates[1].format('YYYY-MM-DD'));
      }
    }
    return `${url}?${params.toString()}`;
  }, [
    manage, page, q, appFilter, groupFilter, originFilter, statusFilter, ownerFilter, proxyFilter, sortBy,
    logQ, logAccount, logUser, logGroup, logModel, logStatus, logDates,
  ]);

  const accept = (res) => {
    setD(res);
    setSubset(res.accounts.map((r) => r.aid).join(','));
  };

  const load = async () => {
    const seq = ++seqRef.current;
    setLoading(true);
    try {
      const res = await api(path);
      if (seq === seqRef.current) accept(res);
    } catch (e) {
      if (seq === seqRef.current) message.error(e.message);
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  };

  const revision = manage ? listRevision : accounts.map((a) => `${a.id}:${a.name}:${a.pending}`).join(',');
  useEffect(() => {
    const debounceMs = (manage ? q : logQ).trim() ? 220 : 0;
    const timer = setTimeout(() => { load(); }, debounceMs);
    return () => clearTimeout(timer);
  }, [path, revision]);

  useEffect(() => {
    if (manage) setPage(1);
  }, [manage, q, appFilter, statusFilter, groupFilter, originFilter, ownerFilter, proxyFilter, sortBy]);

  useEffect(() => {
    if (!manage) setPage(1);
  }, [manage, logQ, logAccount, logUser, logGroup, logModel, logStatus, logDates]);

  useEffect(() => {
    setCardLimit(HOSTING_CARD_INCREMENT);
  }, [q, appFilter, statusFilter, groupFilter, sortBy]);

  if (!c || !d) return <HostingSkeleton manage={manage} />;

  const admin = !!d.admin;

  const startHosting = () => add({
    apps: c.apps, fee: c.fee,
    onAdded: created => {
      setQueue(created.map(a => ({ aid:a.id, name:a.name, app:a.app, draft:true })));
      load();
    },
  });

  const act = async (action, list = ids, params = {}) => {
    try {
      await api(`${url}/action`, { method: 'POST', body: { ...params, action, ids: list } });
      setIds([]);
      message.success('已更新');
      await load();
      refresh(true);
      return true;
    } catch (e) {
      message.error(e.message);
      return false;
    }
  };

  const reopen = async (r) => {
    if (await act('reopen', [r.aid])) setQueue([{ ...r, draft: true }]);
  };

  const confirmReject = (title, list) => {
    let reason = '';
    return modal.confirm({
      title: `${title} ${list.length} 个账户？`,
      okText: title,
      okButtonProps: { danger: true },
      cancelText: '取消',
      content: (
        <Input.TextArea
          autoFocus
          rows={3}
          maxLength={500}
          showCount
          placeholder="请填写驳回理由（必填）"
          style={{ marginTop: 12 }}
          onChange={(e) => { reason = e.target.value; }}
        />
      ),
      onOk: async () => {
        const text = reason.trim();
        if (!text) {
          message.error('请填写驳回理由');
          return Promise.reject(new Error('请填写驳回理由'));
        }
        await act('reject', list, { reason: text });
      },
    });
  };

  const confirm = (title, action, list = ids) => {
    if (action === 'reject') return confirmReject(title, list);
    return modal.confirm({
      title: `${title} ${list.length} 个账户？`,
      okText: title,
      cancelText: '取消',
      onOk: () => act(action, list),
    });
  };

  const pair = (v, s) => (
    <div className="log-pair">
      <span>{v}</span>
      <small>{s}</small>
    </div>
  );

  // Card-only filtering & sorting on /hosting (never touches usage table!)
  const cardRows = manage
    ? d.accounts
    : (() => {
        const needle = q.trim().toLowerCase();
        const filtered = d.accounts.filter((r) => (
          (!groupFilter || (groupFilter === '__none__' ? !r.groups?.length : r.groups?.includes(groupFilter)))
          && (!statusFilter || accountState(r) === statusFilter)
          && (!appFilter || r.app === appFilter)
          && (!needle || [r.name, ...(r.groups || []), String(r.aid), `#${r.aid}`, r.app]
            .some((x) => x?.toLowerCase().includes(needle)))
        ));
        if (sortBy === 'default') return filtered;
        return [...filtered].sort((a, b) => (b[sortBy] || 0) - (a[sortBy] || 0));
      })();

  const { visible: visibleCardRows, remaining: remainingCardRows } = incrementalSlice(cardRows, cardLimit);
  const hasCardFilter = Boolean(q.trim() || appFilter || statusFilter || groupFilter || sortBy !== 'default');
  const resetCardFilters = () => {
    setQ('');
    setAppFilter(undefined);
    setStatusFilter(undefined);
    setGroupFilter(undefined);
    setSortBy('default');
  };

  const hasAdminFilter = Boolean(
    q.trim() || appFilter || statusFilter || groupFilter || originFilter || ownerFilter || proxyFilter || sortBy !== 'default',
  );
  const resetAdminFilters = () => {
    setIds([]);
    setQ('');
    setAppFilter(undefined);
    setStatusFilter(undefined);
    setGroupFilter(undefined);
    setOriginFilter(undefined);
    setOwnerFilter(undefined);
    setProxyFilter(undefined);
    setSortBy('default');
    setPage(1);
  };

  const hasLogFilter = Boolean(logQ.trim() || logAccount || logUser || logGroup || logModel || logStatus || logDates);
  const resetLogFilters = () => {
    setLogQ('');
    setLogAccount(undefined);
    setLogUser(undefined);
    setLogGroup(undefined);
    setLogModel(undefined);
    setLogStatus(undefined);
    setLogDates(null);
    setPage(1);
  };

  const scrollStrip = (dir) => {
    const el = stripRef.current;
    if (!el || !el.firstElementChild) return;
    const edges = Array.from(el.children, (item) => item.offsetLeft - el.firstElementChild.offsetLeft);
    const target = dir > 0
      ? edges.find((x) => x > el.scrollLeft + 2)
      : [...edges].reverse().find((x) => x < el.scrollLeft - 2);
    el.scrollTo({ left: target ?? (dir > 0 ? el.scrollWidth : 0), behavior: 'smooth' });
  };

  const ownerActions = (r) => {
    const one = [r.aid];
    const paused = admin ? r.stopped : r.paused;
    const actions = reviewActions(r);
    const canReopen = !admin && actions.reopen;
    const closeAfter = (handler) => (event) => {
      handler(event);
      setFocus(null);
    };
    return (
      <Space size={4}>
        {canReopen && <Button size="small" type="primary" onClick={closeAfter(() => reopen(r))}>重新提交</Button>}
        {!admin && (
          <>
            {(actions.draft || actions.live) && <Button size="small" type="link" onClick={closeAfter(() => setQueue([r]))}>{actions.draft ? '设置额度' : '限额'}</Button>}
            <Button size="small" type="link" onClick={closeAfter(() => api(`${url}/${r.aid}/runs`).then(setRuns).catch((e) => message.error(e.message)))}>自检</Button>
          </>
        )}
        {(admin || actions.live) && <Button size="small" type="link" onClick={closeAfter(() => act(paused ? 'resume' : 'pause', one))}>{paused ? '恢复' : '暂停'}</Button>}
        {(admin || actions.withdraw) && (
          <Button danger type="link" size="small" onClick={closeAfter(() => confirm(admin ? '删除' : '撤回', admin ? 'delete' : 'withdraw', one))}>
            {admin ? '删除' : '撤回'}
          </Button>
        )}
      </Space>
    );
  };

  const visibleApps = apps.filter((a) => manage || d.accounts.some((r) => r.app === a.id));

  const groupFilterOptions = manage
    ? [
        ...[...(c.choices || []), ...(c.disabled || [])].map((g) => ({
          value: g.name,
          keywords: g.name,
          label: <span className="entity-opt"><GroupIcon apps={g.apps || []} size={18} /><span>{g.name}</span></span>,
        })),
        {
          value: '__none__',
          keywords: '未分组 无分组',
          label: <span className="entity-opt"><FolderOutlined aria-hidden style={{ color: '#94a3b8', fontSize: 14 }} /><span>未分组</span></span>,
        },
      ]
    : [
        ...[...new Set(d.accounts.flatMap((a) => a.groups || []))].map((name) => {
          const appsList = d.accounts.find((r) => r.badges?.[name])?.badges[name]?.apps || [];
          return {
            value: name,
            keywords: name,
            label: <span className="entity-opt"><GroupIcon apps={appsList} size={18} /><span>{name}</span></span>,
          };
        }),
        ...(d.accounts.some((a) => !a.groups?.length)
          ? [{
              value: '__none__',
              keywords: '未分组 无分组',
              label: <span className="entity-opt"><FolderOutlined aria-hidden style={{ color: '#94a3b8', fontSize: 14 }} /><span>未分组</span></span>,
            }]
          : []),
      ];

  const adminFacets = d.facets || {};
  const ownerOptions = (adminFacets.owners || []).map((u) => ({
    value: u.username,
    keywords: u.username,
    label: (
      <span className="entity-opt">
        <LoadingIcon className="facet-avatar" src={u.avatar} fallback={u.username} size={18} />
        <span>{u.username}</span>
        <span className="oc-opt-count">{u.count}</span>
      </span>
    ),
  }));

  const proxyOptions = (adminFacets.proxies || []).map((p) => {
    let iconNode;
    if (p.kind === 'node') {
      iconNode = <ProxyTag proxy={{ region: p.region, port: p.port, note: p.note }} />;
    } else if (p.kind === 'direct') {
      iconNode = <span className="entity-opt"><Globe size={14} className="oc-ic-muted" /><span>{p.label}</span></span>;
    } else if (p.kind === 'custom') {
      iconNode = <span className="entity-opt"><Network size={14} className="oc-ic-self" /><span>{p.label}</span></span>;
    } else {
      iconNode = <span className="entity-opt"><AlertTriangle size={14} className="oc-ic-err" /><span>{p.label}</span></span>;
    }
    return {
      value: p.value,
      keywords: [p.label, p.region, p.note].filter(Boolean).join(' '),
      label: iconNode,
    };
  });

  const sortOptions = (manage
    ? [
        ['default', '默认排序'],
        ['calls', '今日调用最多'],
        ['tokens', '今日用量最高'],
        ['revenue', '今日扣费最高'],
        ['created_asc', '最早创建'],
      ]
    : [
        ['default', '默认排序'],
        ['calls', '今日调用最多'],
        ['tokens', '今日用量最高'],
        ['cached', '缓存读取最多'],
        admin ? ['revenue', '今日扣费最高'] : ['earned', '累计收益最高'],
      ]
  ).map(([value, text]) => ({
    value,
    label: <span className="entity-opt"><ArrowUpDown size={13} className="oc-ic-muted" /><span>{text}</span></span>,
  }));

  // Independent usage-table facet options for /hosting
  const logFacets = d.log_facets || {};
  const logModelIcons = logFacets.model_icons || settings?.model_icons || {};

  const logAccountOptions = (logFacets.accounts || []).map((a) => ({
    value: a.aid,
    keywords: [a.name, `#${a.aid}`, String(a.aid), a.short, a.app].filter(Boolean).join(' '),
    label: (
      <span className="entity-opt">
        <LoadingIcon src={a.icon} fallback={a.short || a.app || '#'} size={16} />
        <span>{a.name}</span>
        <span className="oc-opt-sub">#{a.aid}</span>
      </span>
    ),
  }));

  const logUserOptions = (logFacets.users || []).map((u) => ({
    value: u.username,
    keywords: u.username,
    label: (
      <span className="entity-opt">
        <LoadingIcon className="facet-avatar" src={u.avatar} fallback={u.username} size={18} />
        <span>{u.username}</span>
      </span>
    ),
  }));

  const logGroupOptions = (logFacets.groups || []).map((g) => ({
    value: g.name,
    keywords: g.name,
    label: (
      <span className="entity-opt">
        {!!g.apps?.length && <GroupIcon apps={g.apps} size={18} />}
        <span>{g.name}</span>
      </span>
    ),
  }));

  const logModelOptions = (logFacets.models || []).map((m) => ({
    value: m.model,
    keywords: [m.model, m.app].filter(Boolean).join(' '),
    label: (
      <span className="entity-opt">
        <ModelIcon
          app={{ id: m.app || 'gateway', icon: m.icon || '/static/icons/odai-logo.png' }}
          model={{ id: m.model, name: m.model }}
          icons={logModelIcons}
          size={16}
        />
        <span>{m.model}</span>
      </span>
    ),
  }));

  const logStatusOptions = [
    {
      value: 'ok',
      keywords: '成功 2xx 正常',
      label: <span className="entity-opt"><span className="oc-status-dot" data-state="ok" /><span>全部成功 (2xx)</span></span>,
    },
    {
      value: 'err',
      keywords: '失败 异常 错误 4xx 5xx',
      label: <span className="entity-opt"><span className="oc-status-dot" data-state="err" /><span>全部异常</span></span>,
    },
    ...(logFacets.statuses || []).map((code) => {
      const text = LOG_STATUS_LABELS[code] || String(code);
      const st = code >= 200 && code < 300 ? 'ok' : code === 429 ? 'warn' : 'err';
      return {
        value: String(code),
        keywords: `${code} ${text}`,
        label: <span className="entity-opt"><span className="oc-status-dot" data-state={st} /><span>{text}</span></span>,
      };
    }),
  ];

  const batchMenuItems = Object.entries({
    edit: '批量修改',
    test: '批量测试',
    approve: '通过审核',
    reject: '驳回申请',
    pause: '管理停用',
    resume: '恢复启用',
    delete: '删除账户',
  }).map(([key, label]) => ({
    key,
    label,
    danger: key === 'delete' || key === 'reject',
    onClick: async () => {
      if (key === 'edit') setBatch(true);
      else if (key === 'test') {
        for (const a of accounts.filter((item) => ids.includes(item.id))) {
          await run(a, 'test', { auto: true });
        }
      } else {
        confirm(label, key);
      }
    },
  }));

  return (
    <Flex vertical gap={12} className="oc-page">
      <HostingOpsBar
        summary={d.summary}
        manage={manage}
        onOpenOps={() => setOpsOpen(true)}
        onOpenEarnings={() => setEarningsOpen(true)}
      />
      {manage ? (
        <div className="oc-panel oc-admin-panel">
          <div className="oc-toolbar-row">
            <Input
              size="small"
              allowClear
              prefix={<SearchOutlined aria-hidden />}
              placeholder="搜索名称、编号、所有者"
              aria-label="搜索账户"
              style={{ width: 224 }}
              value={q}
              onChange={(e) => { setIds([]); setQ(e.target.value); }}
            />
            <span className="oc-count-pill">共 <b>{d.totalRows}</b> 个账户</span>
            {ids.length > 0 && <span className="oc-selected-pill">已选 <b>{ids.length}</b></span>}
            <div className="oc-toolbar-right">
              <HoverDropdown disabled={!ids.length} trigger={['click']} menu={{ items: batchMenuItems }}>
                <Button size="small" aria-haspopup="menu">批量操作{ids.length ? ` (${ids.length})` : ''} ▾</Button>
              </HoverDropdown>
              <Button size="small" icon={<ReloadOutlined aria-hidden />} loading={loading} onClick={() => { load(); refresh(true); }}>
                刷新
              </Button>
              <Button size="small" type="primary" icon={<PlusOutlined aria-hidden />} onClick={() => add()}>
                添加账户
              </Button>
            </div>
          </div>

          <div className="oc-facets">
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按应用筛选"
              placeholder="应用"
              optionFilterProp="keywords"
              popupMatchSelectWidth={200}
              value={appFilter}
              options={visibleApps.map(appOption)}
              onChange={(v) => { setIds([]); setAppFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              aria-label="按状态筛选"
              placeholder="状态"
              value={statusFilter}
              options={statusOptions}
              onChange={(v) => { setIds([]); setStatusFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按分组筛选"
              placeholder="分组"
              optionFilterProp="keywords"
              popupMatchSelectWidth={230}
              value={groupFilter}
              options={groupFilterOptions}
              onChange={(v) => { setIds([]); setGroupFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              aria-label="按来源筛选"
              placeholder="来源"
              value={originFilter}
              options={originOptions}
              onChange={(v) => { setIds([]); setOriginFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按所有者筛选"
              placeholder="所有者"
              optionFilterProp="keywords"
              popupMatchSelectWidth={200}
              value={ownerFilter}
              options={ownerOptions}
              onChange={(v) => { setIds([]); setOwnerFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按代理节点筛选"
              placeholder="代理"
              optionFilterProp="keywords"
              popupMatchSelectWidth={220}
              value={proxyFilter}
              options={proxyOptions}
              onChange={(v) => { setIds([]); setProxyFilter(v); }}
            />
            <Select
              size="small"
              aria-label="排序方式"
              value={sortBy}
              options={sortOptions}
              popupMatchSelectWidth={160}
              onChange={(v) => { setIds([]); setSortBy(v); }}
            />
            {hasAdminFilter && (
              <Button size="small" type="link" onClick={resetAdminFilters}>重置</Button>
            )}
          </div>

          {batch && (
            <AccountBatch
              ids={ids}
              accounts={accounts}
              settings={settings}
              catalogs={catalogs}
              config={c}
              onClose={() => setBatch(false)}
              onDone={() => { setBatch(false); setIds([]); load(); refresh(true); }}
            />
          )}

          <OwnerCards
            load={loadModels}
            today={today}
            openAccount={openAccount}
            catalogs={catalogs}
            settings={settings}
            rows={d.accounts}
            accounts={accounts}
            apps={apps}
            admin={admin}
            manage
            loading={loading}
            ids={ids}
            I={setIds}
            state={accountState}
            act={act}
            confirm={confirm}
            who={who}
            onInspectHealth={setHealthRow}
            page={page}
            P={setPage}
            totalRows={d.totalRows}
            emptyText={hasAdminFilter ? '没有符合筛选条件的账户' : '暂无托管账户'}
          />
        </div>
      ) : (
        <>
          <div className="oc-panel oc-hosting-top">
            <div className="oc-card-filters">
              <span className="oc-bar-title">
                我的账户
                <span className="oc-count-badge">
                  {hasCardFilter
                    ? `${cardRows.length} / ${d.accounts.length}`
                    : `${d.accounts.length}${!admin && c.limit ? ` / ${c.limit}` : ''}`}
                </span>
              </span>
              <Input
                size="small"
                allowClear
                prefix={<SearchOutlined aria-hidden />}
                placeholder="搜索账户 / 编号"
                aria-label="筛选账户卡片"
                value={q}
                onChange={(e) => setQ(e.target.value)}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按应用筛选卡片"
                placeholder="应用"
                optionFilterProp="keywords"
                popupMatchSelectWidth={190}
                value={appFilter}
                options={visibleApps.map(appOption)}
                onChange={setAppFilter}
              />
              <Select
                size="small"
                allowClear
                aria-label="按状态筛选卡片"
                placeholder="状态"
                value={statusFilter}
                options={statusOptions}
                onChange={setStatusFilter}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按分组筛选卡片"
                placeholder="分组"
                optionFilterProp="keywords"
                popupMatchSelectWidth={220}
                value={groupFilter}
                options={groupFilterOptions}
                onChange={setGroupFilter}
              />
              <Select
                size="small"
                aria-label="卡片排序"
                value={sortBy}
                options={sortOptions}
                popupMatchSelectWidth={160}
                onChange={setSortBy}
              />
              {hasCardFilter && (
                <Button size="small" type="link" onClick={resetCardFilters}>重置</Button>
              )}

              <div className="oc-toolbar-right">
                {!admin && (
                  <Tooltip title={`开启后可调用自己托管的账户，自用同样收取 ${c.fee}% 手续费`}>
                    <span className="oc-own-toggle">
                      <span>允许自用</span>
                      <Switch size="small" aria-label="允许自用" checked={d.own} onChange={(allowed) => act('own', [], { allowed })} />
                    </span>
                  </Tooltip>
                )}
                {cardRows.length > 0 && (
                  <Space size={4}>
                    <Button size="small" aria-label="向左滚动账户" icon={<ChevronLeft size={14} />} onClick={() => scrollStrip(-1)} />
                    <Button size="small" aria-label="向右滚动账户" icon={<ChevronRight size={14} />} onClick={() => scrollStrip(1)} />
                  </Space>
                )}
                <Button
                  size="small"
                  type="primary"
                  icon={<PlusOutlined aria-hidden />}
                  disabled={!admin && (!c.apps.length || (!!c.limit && d.accounts.length >= c.limit))}
                  onClick={() => (admin ? add() : startHosting())}
                >
                  添加账户
                </Button>
              </div>
            </div>

            <OwnerCards
              load={loadModels}
              today={today}
              openAccount={openAccount}
              catalogs={catalogs}
              settings={settings}
              rows={visibleCardRows}
              accounts={accounts}
              apps={apps}
              admin={admin}
              manage={false}
              state={accountState}
              onReopen={reopen}
              onInspectHealth={setHealthRow}
              who={who}
              stripRef={stripRef}
              emptyText={hasCardFilter ? '没有符合筛选条件的托管账户' : '暂无托管账户，点击「添加账户」开始托管'}
              open={(r) => {
                if (r.draft) { setQueue([r]); return; }
                const a = accounts.find((item) => item.id === r.aid);
                if (admin && a) openAccount(a, 'overview');
                else setFocus(r);
              }}
            />

            {remainingCardRows > 0 && (
              <Flex justify="center" style={{ marginTop: 12 }}>
                <Button onClick={() => setCardLimit((limit) => growLimit(limit, HOSTING_CARD_INCREMENT, cardRows.length))}>
                  显示更多（剩余 {remainingCardRows} 个账户）
                </Button>
              </Flex>
            )}

            {!!d.decisions?.length && (
              <div className="oc-decisions">
                {d.decisions.map((r, i) => (
                  <span key={i} className="oc-decision-item">
                    <span>{fmtTime(r.created_at)}</span>
                    <b>{r.name}</b>
                    <span>{r.reason}</span>
                  </span>
                ))}
              </div>
            )}
          </div>

          <div className="oc-panel oc-usage-panel">
            <div className="oc-toolbar-row">
              <Input
                size="small"
                allowClear
                prefix={<SearchOutlined aria-hidden />}
                placeholder="搜索模型、账户、用户"
                aria-label="搜索使用记录"
                style={{ width: 210 }}
                value={logQ}
                onChange={(e) => setLogQ(e.target.value)}
              />
              <DatePicker.RangePicker
                size="small"
                aria-label="按日期筛选使用记录"
                value={logDates}
                onChange={setLogDates}
                placeholder={['开始日期', '结束日期']}
              />
              <Button size="small" icon={<ReloadOutlined aria-hidden />} loading={loading} onClick={() => { load(); refresh(true); }}>
                刷新
              </Button>
              {hasLogFilter && (
                <Button size="small" type="link" onClick={resetLogFilters}>重置</Button>
              )}
              <div className="oc-toolbar-right">
                <span className="oc-summary-pill">
                  <span>{formatNumber(d.count || 0)} 条</span>
                  <span className="oc-summary-sep" />
                  <span>{admin ? '累计扣费' : '累计收益'} <b>{fmtOD(d.total)}</b> OD币</span>
                </span>
              </div>
            </div>

            <div className="oc-facets">
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按账户筛选记录"
                placeholder="账户"
                optionFilterProp="keywords"
                popupMatchSelectWidth={240}
                value={logAccount}
                options={logAccountOptions}
                onChange={setLogAccount}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按调用用户筛选记录"
                placeholder="调用用户"
                optionFilterProp="keywords"
                popupMatchSelectWidth={200}
                value={logUser}
                options={logUserOptions}
                onChange={setLogUser}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按分组筛选记录"
                placeholder="分组"
                optionFilterProp="keywords"
                popupMatchSelectWidth={230}
                value={logGroup}
                options={logGroupOptions}
                onChange={setLogGroup}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按模型筛选记录"
                placeholder="模型"
                optionFilterProp="keywords"
                popupMatchSelectWidth={240}
                value={logModel}
                options={logModelOptions}
                onChange={setLogModel}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按状态筛选记录"
                placeholder="状态"
                optionFilterProp="keywords"
                popupMatchSelectWidth={180}
                value={logStatus}
                options={logStatusOptions}
                onChange={setLogStatus}
              />
            </div>

            <Table
              size="small"
              className="usage-table record-table"
              rowKey="log_id"
              loading={loading}
              scroll={{ x: 'max-content' }}
              dataSource={d.logs}
              rowClassName={(r) => (r.status_code != null && Number(r.status_code) >= 400 ? 'record-failed-row' : '')}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={hasLogFilter ? '当前筛选条件下暂无使用记录' : '暂无使用记录'} /> }}
              pagination={{
                pageSize: 25,
                current: page,
                total: d.count,
                onChange: setPage,
                showSizeChanger: false,
                showTotal: (t) => `共 ${t} 条`,
              }}
              columns={recordColumns(who, admin, pair, {
                showDebit: (d.logs || []).some((row) => row.debit_raw != null || row.debit_credits != null),
              })}
            />
          </div>
        </>
      )}

      {focus && (
        <ErrorBoundary modal onReset={() => setFocus(null)}>
          <OwnerDetail
            key={focus.aid}
            account={{ profile: {}, rules: {}, ...accounts.find((a) => a.id === focus.aid), id: focus.aid, name: focus.name, app: focus.app }}
            app={apps.find((a) => a.id === focus.app) || { id: focus.app, short: focus.app }}
            settings={settings}
            catalog={catalogs[focus.aid]}
            onReload={() => refresh(true)}
            onClose={() => setFocus(null)}
            canUpdate={false}
            canExecute={false}
            canDelete={false}
            ownerActions={ownerActions(focus)}
          />
        </ErrorBoundary>
      )}

      {queue.length > 0 && (
        <HostingLimits key={queue[0].aid} account={queue[0]} app={apps.find(a => a.id === queue[0].app)}
          onClose={() => { setQueue([]); load(); }}
          onDone={() => { setQueue(prev => prev.slice(1)); load(); refresh(true); }} />
      )}

      <Modal
        open={Boolean(healthRow)}
        title={healthRow ? `健康与质量分 · ${healthRow.name || `#${healthRow.aid}`}` : '健康与质量分'}
        width={520}
        onCancel={() => setHealthRow(null)}
        footer={healthRow ? (
          <Space>
            {accounts.some((a) => a.id === healthRow.aid) && (
              <Button
                size="small"
                onClick={() => {
                  const target = accounts.find((a) => a.id === healthRow.aid);
                  setHealthRow(null);
                  if (target) openAccount(target, 'overview');
                }}
              >
                查看账户详情
              </Button>
            )}
            <Button size="small" type="primary" onClick={() => setHealthRow(null)}>关闭</Button>
          </Space>
        ) : null}
        destroyOnHidden
      >
        {healthRow && <AccountHealthInfo row={healthRow} manage={manage} />}
      </Modal>

      <Drawer
        title="托管运营概览"
        open={opsOpen}
        onClose={() => setOpsOpen(false)}
        width={780}
        destroyOnHidden
      >
        <HostingSummaryPanel
          summary={d.summary}
          queues={d.queues}
          apps={apps}
          manage={manage}
          confirm={confirm}
          confirmReject={confirmReject}
          onInspectItem={(item) => {
            const full = d.accounts.find((r) => r.aid === item.aid) || item;
            setHealthRow(full);
          }}
          embedded
        />
      </Drawer>

      <Drawer
        title={manage ? '平台收益汇总' : '托管收益明细'}
        open={earningsOpen}
        onClose={() => setEarningsOpen(false)}
        width={880}
        destroyOnHidden
      >
        {manage ? (
          <AdminEarnings embedded />
        ) : admin ? (
          <Tabs
            size="small"
            items={[
              { key: 'owner', label: '我的收益', children: <OwnerEarnings embedded modelIcons={settings?.model_icons} /> },
              { key: 'admin', label: '平台收益汇总', children: <AdminEarnings embedded /> },
            ]}
          />
        ) : (
          <OwnerEarnings embedded modelIcons={settings?.model_icons} />
        )}
      </Drawer>

      <Modal title="自检记录" open={!!runs} footer={null} onCancel={() => setRuns(null)}>
        <Table
          size="small"
          rowKey="id"
          dataSource={runs}
          columns={[col('时间', 'created_at'), col('任务', 'kind'), col('状态', 'status'), col('耗时', 'duration_ms')]}
        />
      </Modal>
    </Flex>
  );
}
