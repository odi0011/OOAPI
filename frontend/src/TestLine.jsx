import React, { useEffect, useSyncExternalStore } from 'react';
import { ModelIcon } from './Models';

import LoadingIcon from './LoadingIcon';
import NumberTicker from './NumberTicker';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { formatNumber } from './formatters.mjs';

let active = {};
let globalSummary = null;
export function updateActivity(rows = {}, nextSummary) {
  const nextRows = rows && typeof rows === 'object' ? { ...rows } : {};
  for (const id of Object.keys(nextRows)) {
    if (JSON.stringify(active[id]) === JSON.stringify(nextRows[id])) nextRows[id] = active[id];
  }
  active = nextRows;
  if (nextSummary !== undefined) {
    if (JSON.stringify(globalSummary) !== JSON.stringify(nextSummary)) {
      globalSummary = nextSummary;
    }
  }
  notify();
}

export function useLiveFaces(id) {
  return useSyncExternalStore(subscribe, () => active[id]);
}

export function useLiveSummary() {
  return useSyncExternalStore(subscribe, () => globalSummary);
}

function splitTokens(n) {
  if (n >= 1e9) return { val: n / 1e9, decimals: 2, unit: 'B', spaced: false };
  if (n >= 1e6) return { val: n / 1e6, decimals: n >= 1e8 ? 1 : 2, unit: 'M', spaced: false };
  if (n >= 1e3) return { val: n / 1e3, decimals: n >= 1e5 ? 0 : 1, unit: 'K', spaced: false };
  return { val: Math.round(n), decimals: 0, unit: 'tok', spaced: true };
}

function splitOD(n) {
  if (n >= 1e6) return { val: n / 1e6, decimals: 2, unit: 'M OD', spaced: false };
  if (n >= 1e3) return { val: n / 1e3, decimals: 2, unit: 'K OD', spaced: false };
  if (n >= 100) return { val: n, decimals: 1, unit: 'OD', spaced: true };
  if (n >= 0.01) return { val: n, decimals: 2, unit: 'OD', spaced: true };
  return { val: n, decimals: 4, unit: 'OD', spaced: true };
}

function splitLatency(ms) {
  if (ms >= 60000) return { val: ms / 60000, decimals: 1, unit: 'm', spaced: false };
  if (ms >= 1000) return { val: ms / 1000, decimals: 1, unit: 's', spaced: false };
  return { val: Math.round(ms), decimals: 0, unit: 'ms', spaced: false };
}

const TokenGlyph = () => (
  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <path d="M12 3.5 3.5 8 12 12.5 20.5 8 12 3.5Z" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" />
    <path d="M3.5 12.2 12 16.7l8.5-4.5" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
    <path d="M3.5 16.4 12 20.9l8.5-4.5" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

const CoinGlyph = () => (
  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <circle cx="12" cy="12" r="8.25" stroke="currentColor" strokeWidth="1.7" />
    <path d="M12 7.8v8.4M14.6 9.8c0-1-1.16-1.7-2.6-1.7s-2.6.7-2.6 1.7c0 1.2 1.2 1.6 2.6 2s2.6.8 2.6 2c0 1.05-1.16 1.8-2.6 1.8s-2.6-.75-2.6-1.8" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" />
  </svg>
);

const ClockGlyph = () => (
  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <circle cx="12" cy="12" r="8.25" stroke="currentColor" strokeWidth="1.7" />
    <path d="M12 7.8V12l3 1.8" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

const RpmGlyph = () => (
  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <path d="M3 12h4.2l2.1-5.8 3.4 11.6 2.1-5.8H21" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

export function HeaderTelemetry() {
  const data = useLiveSummary();
  if (!data) return null;
  const count = Number(data.count) || 0;
  const faces = Array.isArray(data.faces) ? data.faces : [];
  const tokens = Number(data.tokens) || 0;
  const cost = Number(data.cost_od) || 0;
  const avgMs = Number(data.avg_ms) || 0;
  const rpm = Number(data.rpm) || 0;

  const tok = tokens > 0 ? splitTokens(tokens) : null;
  const od = cost > 0 ? splitOD(cost) : null;
  const lat = avgMs > 0 ? splitLatency(avgMs) : null;

  const showFaces = count > 0 && faces.length > 0;
  const showTokens = Boolean(tok && Number(tok.val.toFixed(tok.decimals)) > 0);
  const showCost = Boolean(od && Number(od.val.toFixed(od.decimals)) > 0);
  const showAvg = Boolean(lat && Number(lat.val.toFixed(lat.decimals)) > 0);
  const showRpm = Math.round(rpm) > 0;

  if (!showFaces && !showTokens && !showCost && !showAvg && !showRpm) return null;

  return (
    <div className="header-telemetry" aria-label="实时运行指标">
      {showFaces && (
        <Tooltip title={`当前 ${count} 位用户正在调用`}>
          <span className="ht-item ht-faces" aria-label={`${count} 人正在调用`}>
            <span className="ht-faces-stack">
              {faces.map((face, i) => (
                <LoadingIcon key={`${face.src || face.initial}-${i}`} src={face.src} fallback={face.initial} size={19} />
              ))}
            </span>
            {count > 3 && <span className="ht-faces-more">+{count - 2}</span>}
          </span>
        </Tooltip>
      )}
      {showTokens && (
        <Tooltip title={`今日 Token 总量：${formatNumber(tokens)}`}>
          <span className="ht-item" aria-label={`实时 Token ${tok.val.toFixed(tok.decimals)}${tok.unit}`}>
            <span className="ht-icon"><TokenGlyph /></span>
            <span className={`ht-val${tok.spaced ? ' is-spaced' : ''}`}>
              <NumberTicker
                className="ht-num"
                value={tok.val}
                decimals={tok.decimals}
                duration={0.6}
                stagger={0.025}
              />
              <span className="ht-unit">{tok.unit}</span>
            </span>
          </span>
        </Tooltip>
      )}
      {showCost && (
        <Tooltip title={`今日 OD 币消耗：${formatNumber(cost, { minimumFractionDigits: 2, maximumFractionDigits: 4 })} OD`}>
          <span className="ht-item" aria-label={`实时 OD 币消耗 ${od.val.toFixed(od.decimals)} ${od.unit}`}>
            <span className="ht-icon"><CoinGlyph /></span>
            <span className={`ht-val${od.spaced ? ' is-spaced' : ''}`}>
              <NumberTicker
                className="ht-num"
                value={od.val}
                decimals={od.decimals}
                duration={0.6}
                stagger={0.025}
              />
              <span className="ht-unit">{od.unit}</span>
            </span>
          </span>
        </Tooltip>
      )}
      {showAvg && (
        <Tooltip title={`近期平均耗时：${avgMs >= 1000 ? `${(avgMs / 1000).toFixed(2)}s` : `${Math.round(avgMs)}ms`}`}>
          <span className="ht-item" aria-label={`平均耗时 ${lat.val.toFixed(lat.decimals)}${lat.unit}`}>
            <span className="ht-icon"><ClockGlyph /></span>
            <span className={`ht-val${lat.spaced ? ' is-spaced' : ''}`}>
              <NumberTicker
                className="ht-num"
                value={lat.val}
                decimals={lat.decimals}
                duration={0.6}
                stagger={0.025}
              />
              <span className="ht-unit">{lat.unit}</span>
            </span>
          </span>
        </Tooltip>
      )}
      {showRpm && (
        <Tooltip title={`近 1 分钟请求速率：${rpm} RPM`}>
          <span className="ht-item" aria-label={`实时 RPM ${rpm}`}>
            <span className="ht-icon"><RpmGlyph /></span>
            <span className="ht-val is-spaced">
              <NumberTicker
                className="ht-num"
                value={rpm}
                decimals={0}
                duration={0.5}
                stagger={0.025}
              />
              <span className="ht-unit">RPM</span>
            </span>
          </span>
        </Tooltip>
      )}
    </div>
  );
}

export function Faces({id}) {
  const data = useLiveFaces(id);
  if (!data) return null;
  return <span className="live-faces" aria-label={data.count+' 人正在调用'}>
    {data.faces.map((face,i)=><LoadingIcon key={i} src={face.src} fallback={face.initial} size={17}/>)}
    {data.count>3 && <span>+{data.count-2}</span>}
  </span>;
}

const snapshots = new Map();
const listeners = new Set();
const subscribe = fn => { listeners.add(fn); return () => listeners.delete(fn); };
const notify = () => listeners.forEach(fn => fn());

function result(run) {
  const response = run?.details?.response || run?.response;
  return {runId:run?.id, model:run?.details?.model || run?.model, done:true,
    text:run?.status === 'failed' ? run.message : response || run?.message};
}

export function finishManual(id, run, error, model) {
  if (!listeners.size || (!run && !error)) return;
  snapshots.set(id, run ? result(run) : {model, text:error, done:true, until:Date.now()+10000});
  notify();
}

export function useTestFeed(uid, refresh, applyTests) {
  useEffect(() => {
    if (!uid) return;
    const source = new EventSource('/api/test-feed');
    let timer;
    const clearActive = () => {
      for (const [id,item] of snapshots) if (!item.done) snapshots.delete(id);
      notify();
    };
    source.onerror = clearActive;
    source.onmessage = e => {
      const updates = JSON.parse(e.data);
      for (const [id, value] of Object.entries(updates)) {
        if (value.done && !value.runId) value.until = Date.now()+10000;
        snapshots.set(Number(id), value);
      }
      if (Object.values(updates).some(v => v.done)) {
        applyTests(updates);
        clearTimeout(timer);
        timer = setTimeout(() => refresh(), 350);
      }
      notify();
    };
    return () => {
      source.close();
      clearTimeout(timer);
      snapshots.clear();
      notify();
    };
  }, [uid, refresh, applyTests]);
}

export function TestLine({ account, app, catalog, icons, stream, latestRun }) {
  const live = useSyncExternalStore(subscribe, () => snapshots.get(account.id));
  const last = (account.latest_test?.id || 0) > (latestRun?.id || 0) ? account.latest_test : latestRun;
  const pending = live && (!live.done || live.runId > (last?.id || 0) || live.until > Date.now());
  const item = stream?.kind === 'test' ? stream : pending ? live : result(last);
  const model = catalog?.models?.find(m => m.id === item.model) || {id:item.model};
  const label = model.name || model.id;
  const text = (item.text || '').slice(0,400).replace(/\s+/g,' ').trim();
  return <div className="test-line" aria-label="最新测试结果" aria-busy={!item.done}>
    <Faces id={account.id}/>
    {label && <Tooltip title={label}><span className="test-model">
      <ModelIcon {...{app,model,icons}} size={15}/>
    </span></Tooltip>}
    <span className="test-prompt" aria-hidden="true">›</span>
    <Tooltip title={item.done ? text : undefined}><span className="test-output">{text || (item.done ? '—' : '')}</span></Tooltip>
    {!item.done && <span className="test-cursor" aria-hidden="true"/>}
  </div>;
}
