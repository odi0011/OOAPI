import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { fmtOD } from './shared';
import { formatNumber } from './formatters.mjs';
import { buildTodayTrendSeries, formatLatency, formatTokens, summarizeUsage } from './logAnalytics';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';

const SERIES = [
  { key: 'cacheRead', label: '缓存读取', color: '#10b981' },
  { key: 'input', label: '未缓存输入', color: '#3b82f6' },
  { key: 'output', label: '输出', color: '#8b5cf6' },
  { key: 'cacheWrite', label: '缓存写入', color: '#f59e0b' },
];

const NICE_STEPS = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];

function niceScale(maxRaw, intervals = 3) {
  if (!maxRaw || maxRaw <= 0) {
    return { yMax: intervals, ticks: Array.from({ length: intervals + 1 }, (_, i) => i) };
  }
  const rough = maxRaw / intervals;
  const exp = Math.floor(Math.log10(rough));
  const base = 10 ** exp;
  const norm = rough / base;
  const mult = NICE_STEPS.find(s => s >= norm) ?? 10;
  const step = mult * base;
  const yMax = step * intervals;
  const ticks = Array.from({ length: intervals + 1 }, (_, i) => i * step);
  return { yMax, ticks };
}

function smoothPath(points, yFloor) {
  const n = points.length;
  if (!n) return '';
  if (n === 1) return `M ${points[0].x} ${points[0].y}`;
  if (n === 2) return `M ${points[0].x} ${points[0].y} L ${points[1].x} ${points[1].y}`;
  const dx = [];
  const slopes = [];
  for (let i = 0; i < n - 1; i += 1) {
    dx[i] = points[i + 1].x - points[i].x || 1;
    slopes[i] = (points[i + 1].y - points[i].y) / dx[i];
  }
  const tangents = new Array(n).fill(0);
  tangents[0] = slopes[0];
  tangents[n - 1] = slopes[n - 2];
  for (let i = 1; i < n - 1; i += 1) {
    if (slopes[i - 1] * slopes[i] <= 0) {
      tangents[i] = 0;
    } else {
      const w1 = 2 * dx[i] + dx[i - 1];
      const w2 = dx[i] + 2 * dx[i - 1];
      tangents[i] = (w1 + w2) / (w1 / slopes[i - 1] + w2 / slopes[i]);
    }
  }
  for (let i = 0; i < n - 1; i += 1) {
    if (slopes[i] === 0) {
      tangents[i] = 0;
      tangents[i + 1] = 0;
      continue;
    }
    const a = tangents[i] / slopes[i];
    const b = tangents[i + 1] / slopes[i];
    const s = a * a + b * b;
    if (s > 9) {
      const t = 3 / Math.sqrt(s);
      tangents[i] = t * a * slopes[i];
      tangents[i + 1] = t * b * slopes[i];
    }
  }
  const clampY = y => Math.min(yFloor, y);
  let d = `M ${points[0].x} ${points[0].y}`;
  for (let i = 0; i < n - 1; i += 1) {
    const p1 = points[i];
    const p2 = points[i + 1];
    const h = dx[i];
    const c1x = p1.x + h / 3;
    const c1y = clampY(p1.y + (tangents[i] * h) / 3);
    const c2x = p2.x - h / 3;
    const c2y = clampY(p2.y - (tangents[i + 1] * h) / 3);
    d += ` C ${c1x} ${c1y}, ${c2x} ${c2y}, ${p2.x} ${p2.y}`;
  }
  return d;
}

function areaPath(lineD, points, yFloor) {
  if (!lineD || points.length < 2) return '';
  return `${lineD} L ${points[points.length - 1].x} ${yFloor} L ${points[0].x} ${yFloor} Z`;
}

export default function UsageTrend({ data = null, rows = [] }) {
  const uid = useId().replace(/:/g, '');
  const summary = useMemo(() => {
    if (data?.summary) {
      const s = data.summary;
      return {
        cost: Number(s.cost) || 0,
        tokens: Number(s.tokens) || 0,
        requests: Number(s.requests) || 0,
        success: Number(s.success) || 0,
        failed: Number(s.failed) || Math.max(0, (Number(s.requests) || 0) - (Number(s.success) || 0)),
        avgLatency: Number(s.avg_latency) || 0,
        prompt: Number(s.prompt) || 0,
        cacheRead: Number(s.cache_read) || 0,
        cacheWrite: Number(s.cache_write) || 0,
        cacheHitRate: Number(s.cache_hit_rate) || 0,
      };
    }
    const s = summarizeUsage(rows);
    return { ...s, failed: Math.max(0, s.requests - s.success) };
  }, [data, rows]);

  const { buckets: series, step } = useMemo(
    () => buildTodayTrendSeries(data ? data.points : rows),
    [data, rows],
  );

  const seriesTotals = useMemo(() => {
    const totals = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
    for (const item of series) {
      totals.input += item.input || 0;
      totals.output += item.output || 0;
      totals.cacheRead += item.cacheRead || 0;
      totals.cacheWrite += item.cacheWrite || 0;
    }
    return totals;
  }, [series]);

  const wrapRef = useRef(null);
  const [box, setBox] = useState({ width: 560, height: 118 });
  const [hover, setHover] = useState(null);
  const [hidden, setHidden] = useState([]);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return undefined;
    const measure = () => setBox({
      width: Math.max(260, Math.round(el.clientWidth || 560)),
      height: Math.max(98, Math.round(el.clientHeight || 118)),
    });
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const visible = SERIES.filter(s => !hidden.includes(s.key));
  const drawn = visible
    .filter(s => seriesTotals[s.key] > 0)
    .sort((a, b) => (seriesTotals[b.key] || 0) - (seriesTotals[a.key] || 0));

  const { width, height } = box;
  const pad = { left: 42, right: 14, top: 10, bottom: 22 };
  const plotW = Math.max(20, width - pad.left - pad.right);
  const plotH = Math.max(36, height - pad.top - pad.bottom);
  const yFloor = pad.top + plotH;

  const maxRaw = Math.max(
    0,
    ...series.flatMap(item => (drawn.length ? drawn : visible).map(s => item[s.key] || 0)),
  );
  const { yMax, ticks } = niceScale(maxRaw, 3);
  const xOf = index => (series.length <= 1 ? pad.left + plotW / 2 : pad.left + (plotW * index) / (series.length - 1));
  const yOf = value => pad.top + plotH * (1 - Math.min(value || 0, yMax) / Math.max(1, yMax));

  const paths = drawn.map(segment => {
    const pts = series.map((bucket, index) => ({
      x: xOf(index),
      y: yOf(bucket[segment.key] || 0),
      value: bucket[segment.key] || 0,
    }));
    const lineD = smoothPath(pts, yFloor);
    const fillD = areaPath(lineD, pts, yFloor);
    return { segment, pts, lineD, fillD };
  });

  // Pick clean, non-overlapping X-axis tick indices (always keeping start & end)
  const maxLabels = Math.max(3, Math.floor(plotW / 58));
  const labelIndices = useMemo(() => {
    const n = series.length;
    if (!n) return new Set();
    if (n <= maxLabels) return new Set(series.map((_, i) => i));
    const stride = Math.ceil((n - 1) / (maxLabels - 1));
    const set = new Set([0, n - 1]);
    for (let i = stride; i < n - 1; i += stride) {
      if ((n - 1 - i) >= Math.ceil(stride * 0.55)) set.add(i);
    }
    return set;
  }, [series, maxLabels]);

  const hovered = hover != null ? series[hover] : null;
  const hoverX = hover != null ? xOf(hover) : 0;
  const tipWidth = 176;
  const placeLeft = hoverX > width * 0.54;
  const tooltipStyle = hover != null
    ? {
      left: placeLeft
        ? Math.max(8, hoverX - tipWidth - 12)
        : Math.min(Math.max(8, width - tipWidth - 8), hoverX + 12),
      top: 4,
    }
    : undefined;

  const handleMove = event => {
    if (!series.length) return;
    if (series.length === 1) {
      setHover(0);
      return;
    }
    const rect = wrapRef.current?.getBoundingClientRect();
    if (!rect) return;
    const localX = event.clientX - rect.left;
    const ratio = (localX - pad.left) / plotW;
    setHover(Math.min(series.length - 1, Math.max(0, Math.round(ratio * (series.length - 1)))));
  };

  const toggleSeries = key => setHidden(prev => (
    prev.includes(key)
      ? prev.filter(k => k !== key)
      : prev.length === SERIES.length - 1 ? [] : [...prev, key]
  ));

  return (
    <section className="logs-widget usage-trend" aria-label="今日使用趋势">
      <div className="usage-kpi-strip">
        <div className="usage-metric">
          <small>今日消费</small>
          <Tooltip title={`${fmtOD(summary.cost)} OD币`}><b>{fmtOD(summary.cost)}</b></Tooltip>
          <span>OD币</span>
        </div>
        <div className="usage-metric">
          <small>今日用量</small>
          <Tooltip title={`${formatTokens(summary.tokens)} Token`}><b>{formatTokens(summary.tokens, true)}</b></Tooltip>
          <span>缓存读 {formatTokens(summary.cacheRead, true)}</span>
        </div>
        <div className="usage-metric">
          <small>平均耗时</small>
          <b>{formatLatency(summary.avgLatency)}</b>
          <span>{summary.requests ? `${summary.success} 次成功` : '暂无请求'}</span>
        </div>
        <div className="usage-metric">
          <small>今日请求</small>
          <b>{formatNumber(summary.requests)}</b>
          <span className={summary.failed > 0 ? 'is-err' : undefined}>
            {summary.failed > 0 ? `失败 ${summary.failed} 次` : summary.requests ? '全部成功' : '今日 0 次'}
          </span>
        </div>
      </div>

      <div className="usage-meta-bar">
        <div className="usage-chart-legend">
          {SERIES.map(segment => {
            const total = seriesTotals[segment.key] || 0;
            const off = hidden.includes(segment.key);
            return (
              <button
                type="button"
                key={segment.key}
                aria-pressed={!off}
                className={total === 0 && !off ? 'is-zero' : undefined}
                onClick={() => toggleSeries(segment.key)}
              >
                <i style={{ background: segment.color }} />
                <span>{segment.label}</span>
                <b>{formatTokens(total, true)}</b>
              </button>
            );
          })}
        </div>
        <div className="usage-badges">
          <Tooltip title={`今日缓存读取 ${formatTokens(summary.cacheRead)} / 输入 ${formatTokens(summary.prompt)}`}>
            <span
              className="usage-hit-pill"
            >
              命中 {summary.cacheHitRate.toFixed(1)}%
            </span>
          </Tooltip>
          <Tooltip title={step ? `仅统计今日数据 · X 轴动态按 ${step.label} 切分` : '仅统计今日数据'}>
            <span
              className="usage-step-pill"
            >
              {step ? `今日 · ${step.short}` : '今日'}
            </span>
          </Tooltip>
        </div>
      </div>

      <div
        className="usage-chart-wrap"
        ref={wrapRef}
        onPointerMove={handleMove}
        onPointerLeave={() => setHover(null)}
      >
        {series.length > 0 ? (
          <>
            <svg
              width={width}
              height={height}
              viewBox={`0 0 ${width} ${height}`}
              className="usage-line-svg"
              role="img"
              aria-label="今日输入、输出、缓存读取、缓存写入 用量趋势图"
            >
              <defs>
                {drawn.map(segment => (
                  <linearGradient key={segment.key} id={`${uid}-${segment.key}`} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={segment.color} stopOpacity="0.18" />
                    <stop offset="100%" stopColor={segment.color} stopOpacity="0" />
                  </linearGradient>
                ))}
              </defs>

              {ticks.map((value, index) => {
                const y = yOf(value);
                const isBase = index === 0;
                return (
                  <g key={index}>
                    <line
                      x1={pad.left}
                      x2={width - pad.right}
                      y1={y}
                      y2={y}
                      className={isBase ? 'usage-base-line' : 'usage-grid-line'}
                    />
                    <text x={pad.left - 7} y={y + 3.5} textAnchor="end" className="usage-axis-text">
                      {maxRaw > 0 ? formatTokens(value, true) : (isBase ? '0' : '')}
                    </text>
                  </g>
                );
              })}

              {series.map((bucket, index) => (
                labelIndices.has(index) ? (
                  <text
                    key={`${bucket.sec}-${index}`}
                    x={xOf(index)}
                    y={height - 5}
                    textAnchor={index === 0 ? 'start' : index === series.length - 1 ? 'end' : 'middle'}
                    className="usage-axis-text"
                  >
                    {bucket.label}
                  </text>
                ) : null
              ))}

              {paths.map(({ segment, fillD }) => (
                fillD ? (
                  <path
                    key={`area-${segment.key}`}
                    d={fillD}
                    fill={`url(#${uid}-${segment.key})`}
                  />
                ) : null
              ))}

              {hover != null && (
                <line x1={hoverX} x2={hoverX} y1={pad.top} y2={yFloor} className="usage-hover-line" />
              )}

              {paths.map(({ segment, pts, lineD }) => (
                <g key={`line-${segment.key}`}>
                  {pts.length > 1 && (
                    <path
                      d={lineD}
                      fill="none"
                      stroke={segment.color}
                      strokeWidth="2"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  )}
                  {hover != null && pts[hover] && (
                    <>
                      <circle cx={pts[hover].x} cy={pts[hover].y} r="6.5" fill={segment.color} fillOpacity="0.18" />
                      <circle
                        cx={pts[hover].x}
                        cy={pts[hover].y}
                        r="3.4"
                        fill={segment.color}
                        stroke="#fff"
                        strokeWidth="1.6"
                      />
                    </>
                  )}
                </g>
              ))}
            </svg>
            {hovered && (
              <div className="usage-tooltip" style={tooltipStyle}>
                <div className="usage-tip-head">
                  <b>{hovered.range}</b>
                  <span>{hovered.requests} 次</span>
                </div>
                {SERIES.map(segment => {
                  const val = hovered[segment.key] || 0;
                  if (val === 0 && (seriesTotals[segment.key] || 0) === 0) return null;
                  return (
                    <div key={segment.key} className="usage-tip-row">
                      <span><i style={{ background: segment.color }} />{segment.label}</span>
                      <strong>{formatTokens(val)}</strong>
                    </div>
                  );
                })}
              </div>
            )}
          </>
        ) : (
          <div className="usage-empty">今日暂无调用趋势</div>
        )}
      </div>
    </section>
  );
}
