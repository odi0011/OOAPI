import React, { useEffect, useMemo, useRef, useState } from 'react';
import { fmtOD } from './shared';
import { buildTrendSeries, formatLatency, formatTokens, summarizeUsage } from './logAnalytics';

const SERIES = [
  { key: 'input', label: '未缓存输入', color: '#315fde' },
  { key: 'output', label: '输出', color: '#8b5cf6' },
  { key: 'cacheRead', label: '缓存读取', color: '#16a34a' },
  { key: 'cacheWrite', label: '缓存写入', color: '#f59e0b' },
];

function niceMax(value) {
  if (!value || value <= 0) return 1;
  const exp = Math.floor(Math.log10(value));
  const base = 10 ** exp;
  const n = value / base;
  const mult = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10;
  return mult * base;
}

function smoothPath(points) {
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
  let d = `M ${points[0].x} ${points[0].y}`;
  for (let i = 0; i < n - 1; i += 1) {
    const p1 = points[i];
    const p2 = points[i + 1];
    const h = dx[i];
    const c1x = p1.x + h / 3;
    const c1y = p1.y + (tangents[i] * h) / 3;
    const c2x = p2.x - h / 3;
    const c2y = p2.y - (tangents[i + 1] * h) / 3;
    d += ` C ${c1x} ${c1y}, ${c2x} ${c2y}, ${p2.x} ${p2.y}`;
  }
  return d;
}

export default function UsageTrend({ rows = [] }) {
  const summary = useMemo(() => summarizeUsage(rows), [rows]);
  const series = useMemo(() => buildTrendSeries(rows), [rows]);
  const seriesTotals = useMemo(() => {
    const totals = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
    for (const item of series) {
      for (const key of Object.keys(totals)) totals[key] += item[key] || 0;
    }
    return totals;
  }, [series]);
  const wrapRef = useRef(null);
  const [width, setWidth] = useState(640);
  const [hover, setHover] = useState(null);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return undefined;
    const measure = () => setWidth(Math.max(280, Math.round(el.clientWidth || 640)));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const [hidden,setHidden]=useState([]);
  const visible=SERIES.filter(s=>!hidden.includes(s.key));
  const height = 170;
  const pad = { left: 44, right: 22, top: 14, bottom: 26 };
  const plotW = Math.max(20, width - pad.left - pad.right);
  const plotH = height - pad.top - pad.bottom;
  const maxRaw = Math.max(1, ...series.flatMap(item => visible.map(s => item[s.key] || 0)));
  const yMax = niceMax(maxRaw);
  const xOf = index => (series.length <= 1 ? pad.left + plotW / 2 : pad.left + (plotW * index) / (series.length - 1));
  const compressed = visible.some(s=>seriesTotals[s.key]>0 && seriesTotals[s.key]*10<Math.max(...visible.map(v=>seriesTotals[v.key])));
  const yOf = value => {
    const fraction = Math.min(value || 0, yMax) / yMax;
    return pad.top + plotH * (1 - (compressed ? Math.sqrt(fraction) : fraction));
  };
  const pointsBySeries = visible.map(segment => series.map((bucket, index) => ({
    x: xOf(index),
    y: yOf(bucket[segment.key] || 0),
    value: bucket[segment.key] || 0,
  })));
  const ticks = [0, 0.25, 0.5, 0.75, 1].map(ratio => (compressed ? ratio**2 : ratio) * yMax);
  const labelEvery = Math.max(1, Math.ceil(series.length / (width<420?4:6)));
  const hovered = hover != null ? series[hover] : null;
  const hoverX = hover != null ? xOf(hover) : 0;
  const tooltipStyle = hover != null
    ? { left: Math.min(Math.max(hoverX, 82), Math.max(82, width - 82)), top: 4 }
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

  return (
    <section className="logs-widget usage-trend" aria-label="使用趋势">
      <div className="usage-trend-head">
        <div>
          <p className="usage-trend-title">使用趋势{compressed && <small title="平方根刻度放大小数值，悬停查看实际用量">平方根刻度</small>}</p>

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

      <div className="usage-chart-legend">
        {SERIES.map(segment => (
          <button type="button" key={segment.key} aria-pressed={!hidden.includes(segment.key)}
            onClick={()=>setHidden(prev=>prev.includes(segment.key)?prev.filter(k=>k!==segment.key):prev.length===SERIES.length-1?[]:[...prev,segment.key])}>
            <i style={{ background: segment.color }} />
            {segment.label} <b>{formatTokens(seriesTotals[segment.key], true)}</b>
          </button>
        ))}
      </div>

      <div className="usage-chart-wrap" ref={wrapRef} onPointerMove={handleMove} onPointerLeave={() => setHover(null)}>
        {series.length > 0 ? (
          <>
            <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="usage-line-svg"
              role="img" aria-label="输入、输出、缓存读取、缓存写入 Token 多折线趋势图">
              {ticks.map((value, index) => (
                <g key={index}>
                  <line x1={pad.left} x2={width - pad.right} y1={yOf(value)} y2={yOf(value)} className="usage-grid-line" />
                  <text x={pad.left - 8} y={yOf(value) + 3.5} textAnchor="end" className="usage-axis-text">
                    {formatTokens(value, true)}
                  </text>
                </g>
              ))}
              {series.map((bucket, index) => (
                index % labelEvery === 0 ? (
                  <text key={`${bucket.time}-${index}`} x={xOf(index)} y={height - 7} textAnchor="middle" className="usage-axis-text">
                    {bucket.label}
                  </text>
                ) : null
              ))}
              {hover != null && (
                <line x1={hoverX} x2={hoverX} y1={pad.top} y2={pad.top + plotH} className="usage-hover-line" />
              )}
              {visible.map((segment, seriesIndex) => {
                const points = pointsBySeries[seriesIndex];
                return (
                  <g key={segment.key}>
                    {points.length > 1 && (
                      <path d={smoothPath(points)} fill="none" stroke={segment.color} strokeWidth="2.1"
                        strokeLinecap="round" strokeLinejoin="round" />
                    )}
                    {points.map((point, pointIndex) => (
                      (hover === pointIndex || series.length <= 4)
                        ? (
                          <circle key={pointIndex} cx={point.x} cy={point.y} r={hover === pointIndex ? 4 : 2.7}
                            fill={segment.color} stroke="#fff" strokeWidth="1.5" />
                        ) : null
                    ))}
                  </g>
                );
              })}
            </svg>
            {hovered && (
              <div className="usage-tooltip" style={tooltipStyle}>
                <b>{hovered.label}</b>
                {SERIES.map(segment => (
                  <div key={segment.key}>
                    <span><i style={{ background: segment.color }} />{segment.label}</span>
                    <strong>{formatTokens(hovered[segment.key])}</strong>
                  </div>
                ))}
              </div>
            )}
          </>
        ) : (
          <div className="usage-empty">暂无使用趋势数据</div>
        )}
      </div>
    </section>
  );
}
