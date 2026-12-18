import React, { useMemo } from 'react';
import { fmtOD } from './shared';
import { buildTrendSeries, formatLatency, formatTokens, summarizeUsage } from './logAnalytics';

const SEGMENTS = [
  { key: 'input', label: '输入', className: 'seg-input' },
  { key: 'output', label: '输出', className: 'seg-output' },
  { key: 'cacheRead', label: '缓存读取', className: 'seg-read' },
  { key: 'cacheWrite', label: '缓存写入', className: 'seg-write' },
];

export default function UsageTrend({ rows = [] }) {
  const summary = useMemo(() => summarizeUsage(rows), [rows]);
  const series = useMemo(() => buildTrendSeries(rows), [rows]);
  const maxTotal = Math.max(1, ...series.map(item => item.total));
  const showEvery = Math.max(1, Math.ceil(series.length / 7));
  const seriesTotals = useMemo(() => {
    const totals = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
    for (const item of series) {
      for (const key of Object.keys(totals)) totals[key] += item[key] || 0;
    }
    return totals;
  }, [series]);

  return (
    <section className="logs-widget usage-trend" aria-label="使用趋势">
      <div className="usage-trend-head">
        <div>
          <p className="usage-trend-title">使用趋势</p>
          <small>输入 / 输出 / 缓存命中读取统计</small>
        </div>
        <span className="usage-hit-pill" title={`缓存读取 ${formatTokens(summary.cacheRead)} / 输入 ${formatTokens(summary.prompt)}`}>
          缓存命中 {summary.cacheHitRate.toFixed(1)}%
        </span>
      </div>

      <div className="usage-kpis">
        <div className="usage-kpi">
          <small>总消费</small>
          <b title={`${fmtOD(summary.cost)} OD币`}>{fmtOD(summary.cost)}</b>
          <span>OD币</span>
        </div>
        <div className="usage-kpi">
          <small>平均耗时</small>
          <b>{formatLatency(summary.avgLatency)}</b>
          <span>{summary.requests ? `${summary.success} 次成功` : '暂无请求'}</span>
        </div>
        <div className="usage-kpi">
          <small>总 Token</small>
          <b title={`${formatTokens(summary.tokens)} Token`}>{formatTokens(summary.tokens, true)}</b>
          <span>缓存读 {formatTokens(summary.cacheRead, true)}</span>
        </div>
        <div className="usage-kpi">
          <small>总请求</small>
          <b>{summary.requests.toLocaleString('zh-CN')}</b>
          <span>失败 {Math.max(0, summary.requests - summary.success)} 次</span>
        </div>
      </div>

      <div className="usage-chart-legend" aria-hidden="true">
        {SEGMENTS.map(segment => (
          <span key={segment.key}>
            <i className={segment.className} />
            {segment.label} <b>{formatTokens(seriesTotals[segment.key], true)}</b>
          </span>
        ))}
      </div>

      <div className="usage-chart">
        {series.length > 0 ? (
          <div className="usage-chart-bars" role="img" aria-label="Token 使用趋势柱状图">
            <div className="usage-chart-grid" aria-hidden="true"><span /><span /><span /></div>
            {series.map((bucket, index) => (
              <div
                className="usage-col"
                key={`${bucket.time}-${index}`}
                title={`${bucket.label}\n输入 ${formatTokens(bucket.input)}\n输出 ${formatTokens(bucket.output)}\n缓存读取 ${formatTokens(bucket.cacheRead)}\n缓存写入 ${formatTokens(bucket.cacheWrite)}`}
              >
                <div className="usage-stack">
                  {SEGMENTS.map(segment => {
                    const value = bucket[segment.key] || 0;
                    if (value <= 0) return null;
                    return (
                      <span
                        key={segment.key}
                        className={`usage-seg ${segment.className}`}
                        style={{ height: `${(value / maxTotal) * 100}%` }}
                      />
                    );
                  })}
                </div>
                <small>{index % showEvery === 0 ? bucket.label : ''}</small>
              </div>
            ))}
          </div>
        ) : (
          <div className="usage-empty">暂无使用趋势数据</div>
        )}
      </div>
    </section>
  );
}
