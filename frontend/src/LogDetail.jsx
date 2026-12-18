import React, { useEffect, useState } from 'react';
import { Empty, Modal, Skeleton, Tabs, Tag } from 'antd';
import { api } from './api';
import { GroupIcon } from './GroupIcon';
import LoadingIcon from './LoadingIcon';
import { ModelIcon } from './Models';
import { fmtOD } from './shared';

function Body({ value }) {
  if (value == null || value === '') return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="无内容" />;
  return <pre className="trace-body">{typeof value === 'string' ? value : JSON.stringify(value,null,2)}</pre>;
}

export function NativeModel({row}) {
  if (!row.native_model) return null;
  return <span className="native-model" title={[row.native_label || row.native_app,row.native_model].filter(Boolean).join(' · ')}>
    <span aria-hidden="true">↳</span>
    <LoadingIcon size={16} src={row.native_icon} fallback={row.native_label || row.native_app}/>
    <span>{row.native_model}</span>
  </span>;
}

export default function LogDetail({row:r, onClose}) {
  const [trace,setTrace] = useState();
  const [error,setError] = useState('');
  useEffect(()=>{
    const abort = new AbortController();
    api('/api/admin/logs/'+r.id+'/trace',{signal:abort.signal,cache:'no-store'})
      .then(data=>setTrace(data.trace)).catch(e=>{ if(!abort.signal.aborted) setError(e.message); });
    return ()=>abort.abort();
  },[r.id]);
  const body = trace?.request || {};
  const messages = body.messages || body.input || body.contents || body.prompt || body.message;
  const latest = Array.isArray(messages) ? [...messages].reverse().find(m=>m?.role==='user' || typeof m==='string') : messages;
  const client = {ip:r.client_ip, ...trace?.client};
  const fields = [
    ['用户',<><LoadingIcon className="trace-user" size={22} src={r.avatar} fallback={r.username}/>{r.username}</>],
    ['分组',<>{!!r.group_apps?.length && <GroupIcon apps={r.group_apps} size={23}/>}{r.group_name || '—'}</>],
    ['上游账户',r.account_name],['KEY',[r.key_name,r.key_prefix].filter(Boolean).join(' · ') || '历史未留存'],
    ['模型',<><ModelIcon app={{id:r.native_app,icon:r.native_icon}} model={{id:r.model || ''}} icons={r.model_icons}/>{r.model}</>],
    ...(r.error ? [['失败原因',r.error]] : []),
    ['上游模型 ID',r.native_model ? <NativeModel row={r}/> : '—'],
  ];
  const tabs = [
    ['meta','调用信息',<div className="trace-grid">{[
      ...(r.backfilled ? [['身份信息','按迁移时可查信息补录']] : []),
      ['时间',r.created_at],['端点',r.endpoint],['协议',r.protocol],['推理强度',r.reasoning_effort],
      ['输入 / 输出',r.prompt_tokens+' / '+r.completion_tokens],['缓存读 / 写',(r.legacy_cache_unverified?'未知（旧记录为 0）':r.cache_read_tokens)+' / '+r.cache_write_tokens],
      ['总耗时',r.latency_ms+' ms'],['扣费',fmtOD(r.cost_od)+' OD币'],['IP',r.client_ip]
    ].map(([k,v])=><div key={k}><small>{k}</small><div>{v || '—'}</div></div>)}</div>],
    ...(r.price_snapshot?.route?.steps ? [['route','调度过程',<ol>{r.price_snapshot.route.steps.map((step,i)=>
      <li key={i} style={{paddingBlock:6}}>账户 #{step.account} · {step.reason} {step.app || step.model || ''}</li>)}</ol>]] : []),
    ...(r.price_snapshot ? [['price','计费快照',<Body value={r.price_snapshot}/>]] : []),
    ['client','客户端',<Body value={client}/>],
    ...(trace ? [
      ['context','上下文',<Body value={{system:body.system || body.instructions || body.systemInstruction,messages,tools:body.tools}}/>],
      ['sent','用户发送',<Body value={latest || messages}/>],
      ['reply','回复',<Body value={trace.reply || trace.response}/>],
      ['request','请求 JSON',<Body value={body}/>],
      ['response','响应数据',<Body value={trace.response}/>],
    ] : [])
  ];
  return <Modal open centered width={820} footer={null} onCancel={onClose} className="trace-modal"
    title={<span>调用详情　<Tag color={r.status_code<300?'success':'error'}>{r.status_code}</Tag></span>}>
    <div className="trace-grid trace-summary">
      {fields.map(([k,v])=><div key={k}><small>{k}</small><div>{v || '—'}</div></div>)}
    </div>
    <Tabs items={tabs.map(([key,label,children])=>({key,label,children}))}/>
    {trace === undefined && !error && <Skeleton active paragraph={{rows:1}} title={false}/>}
    {(error || trace === null) && <div className="trace-note">{error || '此条记录无可用的审计内容'}</div>}
  </Modal>;
}
