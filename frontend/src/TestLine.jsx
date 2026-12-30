import React, { useEffect, useSyncExternalStore } from 'react';
import { ModelIcon } from './Models';

import LoadingIcon from './LoadingIcon';
import { Activity, Clock3, Coins, Layers3 } from 'lucide-react';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { formatNumber } from './formatters.mjs';

let active = {};
let globalSummary = null;
const summaryListeners = new Set();
const subscribeSummary = fn => { summaryListeners.add(fn); return () => summaryListeners.delete(fn); };
const faceListeners = new Map();

function sameFaces(a, b) {
  return a === b || (a?.count === b?.count && a?.faces?.length === b?.faces?.length &&
    (a?.faces || []).every((face, i) => face.src === b.faces[i].src && face.initial === b.faces[i].initial));
}

export function updateActivity(rows = {}, nextSummary) {
  const previous = active;
  active = rows || {};
  for (const id of new Set([...Object.keys(previous), ...Object.keys(active)])) {
    if (sameFaces(previous[id], active[id])) {
      if (previous[id]) active[id] = previous[id];
    } else {
      faceListeners.get(id)?.forEach(fn => fn());
    }
  }
  if (nextSummary === undefined) return;
  if (nextSummary && globalSummary && sameFaces(globalSummary, nextSummary) &&
      ['tokens', 'cost_od', 'avg_ms', 'rpm'].every(k => globalSummary[k] === nextSummary[k])) return;
  globalSummary = nextSummary;
  summaryListeners.forEach(fn => fn());
}

export function useLiveFaces(id) {
  const listen = React.useCallback(fn => {
    const key = String(id);
    const set = faceListeners.get(key) || new Set();
    faceListeners.set(key, set);
    set.add(fn);
    return () => {
      set.delete(fn);
      if (!set.size) faceListeners.delete(key);
    };
  }, [id]);
  return useSyncExternalStore(listen, () => active[id]);
}

export function useLiveSummary() {
  return useSyncExternalStore(subscribeSummary, () => globalSummary);
}

function compact(n) {
  if (n < 1000) return String(n);
  const scale = n >= 1e9 ? 1e9 : n >= 1e6 ? 1e6 : 1e3;
  const digits = n >= scale * 100 ? 1 : 2;
  return Number((n / scale).toFixed(digits)) + (scale === 1e9 ? 'B' : scale === 1e6 ? 'M' : 'K');
}

function Metric({ icon: Icon, kind, value, unit, title }) {
  return (
    <Tooltip title={title}>
      <span className={'ht-item ht-' + kind} aria-label={title}>
        <Icon size={14} strokeWidth={1.85} aria-hidden />
        <span className="ht-value">{value}{unit && <span className="ht-unit">{unit}</span>}</span>
      </span>
    </Tooltip>
  );
}

export const HeaderTelemetry = React.memo(function HeaderTelemetry() {
  const data = useLiveSummary();
  if (!data) return null;
  const { count, faces = [], tokens, cost_od: cost, avg_ms: ms, rpm } = data;
  const od = cost >= 1000 ? compact(cost) : cost > 0 && cost < .0001 ? '<0.0001'
    : cost > 0 && cost < .01 ? cost.toFixed(4) : cost.toFixed(2);
  const latency = !ms ? '—' : ms < 1000 ? ms : (ms / 1000).toFixed(1);
  return (
    <div className="header-telemetry" role="group" aria-label="全站用量与实时请求">
      {count > 0 && faces.length > 0 && (
        <Tooltip title={`当前 ${count} 位用户正在调用`}>
          <span className="ht-faces" aria-label={`${count} 人正在调用`}>
            {faces.map((face, i) => (
              <LoadingIcon key={`${face.src || face.initial}-${i}`} src={face.src} fallback={face.initial} size={20} />
            ))}
            {count > 3 && <span className="ht-faces-more">+{count - 2}</span>}
          </span>
        </Tooltip>
      )}
      <span className="ht-today">今日</span>
      <Metric kind="tokens" icon={Layers3} value={compact(tokens)}
        title={`今日全站 Token 总量 ${formatNumber(tokens)}`} />
      <Metric kind="cost" icon={Coins} value={od} unit="OD币"
        title={`今日全站消耗 ${formatNumber(cost, { minimumFractionDigits: 2, maximumFractionDigits: 8 })} OD币`} />
      <Metric kind="time" icon={Clock3} value={latency} unit={!ms ? '' : ms < 1000 ? 'ms' : 's'}
        title={ms ? `近 5 分钟平均耗时 ${formatNumber(ms)} ms` : '近 5 分钟暂无有效耗时'} />
      <Metric kind="rpm" icon={Activity} value={rpm} unit="RPM" title={`近 60 秒完成 ${rpm} 次请求`} />
    </div>
  );
});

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
