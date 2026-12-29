import React, { useEffect, useState } from 'react';
import { Modal, Skeleton, Tabs, Tag } from 'antd';
import { Sparkles } from 'lucide-react';
import { api } from './api';
import { GroupIcon } from './GroupIcon';
import LoadingIcon from './LoadingIcon';
import { ModelIcon } from './Models';
import { fmtOD, fmtFactor, factorClass, fmtDuration } from './shared';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';

import { Billing, Client, Conversation, RouteTimeline } from './TracePanels';
import { findLatestUserMessage } from './traceConversation.mjs';

export function NativeModel({row, showRate = true}) {
  if (!row.native_model) return null;
  const factor = row.native_multiplier;
  const showFactor = showRate && typeof factor === 'number' && Number.isFinite(factor) && factor >= 0;
  return <Tooltip title={[row.native_label || row.native_app,row.native_model].filter(Boolean).join(' · ')}><span className="native-model">
    <span aria-hidden="true">↳</span>
    <LoadingIcon size={16} src={row.native_icon} fallback={row.native_label || row.native_app}/>
    <span className="native-id">{row.native_model}</span>
    {showFactor && <Tooltip title={'上游模型倍率 '+fmtFactor(factor)}><span className={'native-rate factor-text '+factorClass(factor)}>{fmtFactor(factor)}</span></Tooltip>}
  </span></Tooltip>;
}

export default function LogDetail({row:r, clientIcons = {}, onClose}) {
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
  const latest = findLatestUserMessage(messages);
  const storedClient = r.client && typeof r.client === 'object' ? r.client : null;
  const client = { ip: r.client_ip, ...(storedClient || {}), ...(trace?.client || {}) };
  const clientReady = Boolean(storedClient && Object.keys(storedClient).length) || trace !== undefined || Boolean(error);
  const fields = [
    ['用户',<><LoadingIcon className="trace-user" size={22} src={r.avatar} fallback={r.username}/>{r.username}</>],
    ['分组',<>{!!r.group_apps?.length && <GroupIcon apps={r.group_apps} size={23}/>}{r.group_name || '—'}</>],
    ['上游账户',<><LoadingIcon size={20} src={r.native_icon} fallback={r.native_label || r.native_app}/>{r.account_name || r.native_label || '—'}</>],
    ['API Key',<span className="log-key-head"><span className="log-key-name">{[r.key_name,r.key_prefix].filter(Boolean).join(' · ') || '历史未留存'}</span>{r.key_smart_adapt && <Tooltip title="已开启智能适配"><span className="log-adapt-tag"><Sparkles size={10} aria-hidden="true" /><span>适配</span></span></Tooltip>}</span>],
    ['模型',<div className="trace-model-stack"><span className="trace-model-main"><ModelIcon app={{id:r.native_app,icon:r.native_icon}} model={{id:r.model || ''}} icons={r.model_icons}/><Tooltip title={r.model || undefined}><span className="trace-model-name">{r.model || '—'}</span></Tooltip></span>{r.native_model&&r.native_model!==r.model&&<NativeModel row={r}/>}</div>],
    ...(r.error ? [['失败原因',r.status_hint || r.error]] : []),
    ['账户所有者',r.owner?.username?<><LoadingIcon size={22} src={r.owner.avatar} fallback={r.owner.username}/>{r.owner.username}</>:'—'],
  ];
  const tabs = [
    ['meta','调用信息',<div className="trace-grid">{[
      ...(r.backfilled ? [['身份信息','按迁移时可查信息补录']] : []),
      ['时间',r.created_at],['端点',r.endpoint],['协议',r.protocol],['推理强度',r.effective_effort ? (r.reasoning_effort || '原请求')+' → '+(r.effective_effort==='default'?'上游默认':r.effective_effort==='disabled'?'关闭':r.effective_effort) : r.reasoning_effort],
      ...(r.protocol==='openai_images' ? [['出图数量',r.status_code===200?'1 张':'0 张']] : [['输入 / 输出',r.prompt_tokens+' / '+r.completion_tokens],['缓存读 / 写',(r.legacy_cache_unverified?'未知（旧记录为 0）':r.cache_read_tokens)+' / '+r.cache_write_tokens]]),
      ['总耗时',fmtDuration(r.latency_ms)],['扣费',fmtOD(r.cost_od)+' OD币'],['IP',r.client_ip]
    ].map(([k,v])=><div key={k}><small>{k}</small><div>{v || '—'}</div></div>)}</div>],
    ...(r.price_snapshot?.route?.steps ? [['route','调度过程',<RouteTimeline r={r}/>]] : []),
    ['price','计费快照',<Billing r={r}/>],
    ['client','客户端',!clientReady ? <div role="status" aria-label="正在加载客户端信息" aria-busy="true"><Skeleton active avatar title={{width:120}} paragraph={{rows:3,width:['85%','58%','70%']}}/></div> : <Client r={r} client={client} icons={clientIcons}/>],
    ...(trace ? [
      ['context','上下文',<Conversation r={r} body={body} messages={messages}/>],
      ['sent','用户发送',<Conversation r={r} messages={latest} mode="sent"/>],
      ['reply','回复',<Conversation r={r} trace={trace} mode="reply"/>],
    ] : [])
  ];
  return <Modal open centered width={820} footer={null} onCancel={onClose} className="trace-modal"
    title={<span>调用详情　<Tag color={r.status_code<300?'success':'error'} title={`HTTP ${r.status_code}`}>{r.status_label || r.status_code}</Tag></span>}>
    <div className="trace-grid trace-summary">
      {fields.map(([k,v])=><div key={k}><small>{k}</small><div>{v || '—'}</div></div>)}
    </div>
    <Tabs items={tabs.map(([key,label,children])=>({key,label,children}))}/>

    {(error || trace === null) && <div className="trace-note">{error || '此条记录无可用的审计内容'}</div>}
  </Modal>;
}
