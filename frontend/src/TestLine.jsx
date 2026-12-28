import React, { useEffect, useSyncExternalStore } from 'react';
import { ModelIcon } from './Models';

import LoadingIcon from './LoadingIcon';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';

let active = {};
export function updateActivity(rows) {
  for (const id of Object.keys(rows)) {
    if (JSON.stringify(active[id]) === JSON.stringify(rows[id])) rows[id] = active[id];
  }
  active = rows;
  notify();
}

export function useLiveFaces(id) {
  return useSyncExternalStore(subscribe, () => active[id]);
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
