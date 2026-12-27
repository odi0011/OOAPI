import React, {useState} from 'react';
import LoadingIcon from './LoadingIcon';
import { clientIcon, clients as clientCatalogMap } from './clientIcons';
import { formatNumber } from './formatters.mjs';
import './trace-panels.css';

const list = x => Array.isArray(x) ? x : x == null ? [] : [x];
const str = x => typeof x === 'string' || typeof x === 'number' ? String(x) : '';
const num = x => x == null ? '—' : formatNumber(x, { maximumFractionDigits: 10 });
function Raw({data,label='原始 JSON'}) {
  const [open,set] = useState(false);
  if(data == null) return null;
  return <details className="od-raw" onToggle={e=>set(e.currentTarget.open)}>
    <summary>{label}</summary>{open && <pre className="trace-body">{JSON.stringify(data,null,2)}</pre>}
  </details>;
}

export function Billing({r}) {
  const s=r.price_snapshot, m=s?.meter, rates=s?.cost;
  if(s?.sharing)return <div>托管收益 {num(s.sharing.income)} OD币 · 平台毛利 {num(s.sharing.fee)} OD币（手续费 {s.sharing.rate}%）</div>;
  if(s?.version===2) {
    const a=s.sale, n=Math.max(0,r.prompt_tokens), cr=Math.min(n,r.cache_read_tokens||0);
    const cw=a?.cache_write_per_m?Math.min(n-cr,r.cache_write_tokens||0):0;
    return <><div className="od-bill">
      <div><small>扣费 · OD</small><strong>{num(r.cost_od)}</strong></div>
      <div><small>成本 · OD</small><strong>{m?.known?num(r.upstream_cost_od):m?.mode==='subscription'?'按周期核算':'—'}</strong></div>
      <div><small>毛利 · OD</small><strong>{m?.known?num(r.profit_od):'—'}</strong></div>
    </div><div className="od-math"><b>分组倍率 {s.factor}× · {s.market?.source==='fallback'?'兜底定价':a?'折后单价 / 百万 Token':'按成功次数'}</b>
      <p>{a?'(输入 '+(n-cr-cw)+' × '+a.input_per_m+' + 读 '+cr+' × '+a.cache_read_per_m+' + 写 '+cw+' × '+a.cache_write_per_m+' + 输出 '+r.completion_tokens+' × '+a.output_per_m+') ÷ 1,000,000':(s.quantity||0)+' × '+s.base_per_call+' × '+s.factor}</p>
      {m?.known&&<p>上游扣除 {m.upstream_units??m.credits} × {m.amount} ÷ {m.units} = {num(r.upstream_cost_od)} OD</p>}
    </div><Raw data={s}/></>
  }
  if(r.protocol==='openai_images') return <>
    <div className="od-bill">
      <div><small>成功出图</small><strong>{r.status_code===200?1:0} 张</strong></div>
      <div><small>单次价格（OD币）</small><strong>{num(s?.unit_price_od)}</strong></div>
      <div><small>扣费（OD币）</small><strong>{num(r.cost_od)}</strong></div>
    </div>
    <div className="od-math"><b>{r.status_code===200?'按成功次数计费':'未成功出图，不扣费'}</b>
      <p>{s?.size || 'auto'} · {s?.quality || 'auto'} · 上游成本未回传</p></div>
    <Raw data={s}/>
  </>;
  const p=Math.max(0,+r.prompt_tokens||0), read=Math.min(p,Math.max(0,+r.cache_read_tokens||0));
  const write=rates?.cache_write_per_m>0 ? Math.min(p-read,Math.max(0,+r.cache_write_tokens||0)) : 0;
  const terms=[
    ['输入',p-read-write,rates?.input_per_m],
    ['缓存读取',read,rates?.cache_read_per_m ?? rates?.input_per_m],
    ['缓存写入',write,rates?.cache_write_per_m],
    ['输出',+r.completion_tokens||0,rates?.output_per_m]
  ].filter(([,n])=>n);
  const estimate=terms.reduce((v,[,n,k])=>v+n*Number(k),0)/1e6;
  const tokenMatch=m?.basis==='tokens' || (!m && rates && !r.legacy_cache_unverified && Math.abs(estimate-r.upstream_cost_od)<5.01e-9);
  const actual=m?.basis==='receipt' || m?.basis==='credits';
  const debit=m?.receipt ? num(m.receipt.raw)+' '+m.receipt.unit : m?.credits!=null ? num(m.credits)+' 积分' : m ? '未回传' : '未留存';
  return <>
    <div className="od-bill">
      <div><small>原积分 / 余额扣减</small><strong>{debit}</strong></div>
      <div><small>{actual?"实扣折算":"估算成本"}（OD币）</small><strong>{num(r.upstream_cost_od)}</strong></div>
      <div><small>毛利（OD币）</small><strong style={{color:r.profit_od<0?'#cb3547':r.profit_od>0?'#00865f':undefined}}>{num(r.profit_od)}</strong></div>
    </div>
    <div className="od-math">
      {m?.basis==='receipt' ? <><b>消费流水 · 已匹配</b><p>{num(m.receipt.raw)} {m.receipt.unit} ÷ {num(m.receipt.divisor)} = {num(r.upstream_cost_od)} OD币</p><p>原估算 {num(m.estimated_od)} · 差额 {num(r.upstream_cost_od-m.estimated_od)} OD币</p></>
       : m?.basis==='calibrated' ? <><b>同账户、模型及时段 · {m.samples} 笔积分样本</b><p>{num(m.token_estimate_od)} × {num(m.factor)} = {num(r.upstream_cost_od)} OD币</p></>
       : m?.basis==='credits' ? <><b>积分折算</b><p>{num(m.credits)} 积分 × {num(m.unit_credit_cost_od)} OD币/积分 = {num(r.upstream_cost_od)} OD币</p></>
       : tokenMatch && terms.length ? <><b>{m?'按用量估算':'按历史单价复核'} · 每百万 Token</b>
        <p>（{terms.map(([label,n,k])=>label+' '+num(n)+' × '+num(k)).join(' + ')}）÷ 1,000,000 = {num(r.upstream_cost_od)} OD币</p></>
       : <p>{!rates && r.status_code>=400?'未生成计费明细':'缺少可核对的成本明细'}</p>}
      {m?.reconciliation && !actual && <p>对账 · {({pending:'等待上游流水',http_401:'需要上游登录授权',http_403:'上游未授权',no_session:'未连接账单账户'})[m.reconciliation] || '未匹配唯一流水'}</p>}
      <b>毛利 · 用户扣费 − {actual?'实扣折算':'估算成本'}</b>
      <p>{num(r.cost_od)} − {num(r.upstream_cost_od)} = {num(r.profit_od)} OD币</p>
    </div>
    <Raw data={s}/>
  </>;
}

export function Client({r,client:c,icons={}}) {
  const ua=str(c['user-agent']);
  const cid=str(c.id || r.client_id);
  const detected=str(c.name || r.client_name) || (cid && clientCatalogMap[cid]) ||
    ua.match(/claude[- ](?:code|cli)|codex(?:[_-]cli)?|opencode|openai[-\w]*|anthropic[-\w]*|curl|Mozilla/i)?.[0];
  const version=str(c.version || r.client_version);
  const src=cid || detected ? clientIcon(cid, icons) : null;
  return <>
    <div className="od-person">
      <LoadingIcon size={30} src={r.avatar} fallback={r.username}/>
      <span>{r.username}</span>
      <span aria-hidden="true">·</span>
      {src ? (
        <span className="od-client-badge">
          <LoadingIcon className="log-client-icon" size={16} src={src} fallback={detected || cid}/>
          <span>{detected || cid}</span>
          {version && <small>v{version}</small>}
        </span>
      ) : (
        <span>客户端未识别</span>
      )}
    </div>
    <div className="trace-grid">{[
      ['IP',c.ip],
      ['请求',[c.method,c.http && 'HTTP/'+c.http].filter(Boolean).join(' ')],
      ['客户端标题',c['x-title'] || c['x-client-name'] || c['x-app-name']],
      ['来源',c.referer || c['http-referer'] || c.origin],
      ['系统',[c['x-stainless-os'],c['x-stainless-arch']].filter(Boolean).join(' ')],
      ['SDK',[c['x-stainless-lang'],c['x-stainless-package-version']].filter(Boolean).join(' ')],
      ['语言',c['accept-language']],
      ['内容类型',c['content-type']],
      ['User-Agent',ua]
    ].filter(([,v])=>v).map(([k,v])=><div key={k} style={k==='User-Agent'?{gridColumn:'1/-1'}:{}}><small>{k}</small><div>{v}</div></div>)}</div>
    <Raw data={c}/>
  </>;
}

function content(x,depth=0) {
  if(depth>12 || !x) return '';
  if(Array.isArray(x)) return x.map(v=>content(v,depth+1)).filter(Boolean).join('\n');
  if(typeof x!=='object') return str(x);
  if(x.type==='thinking' || x.type==='reasoning' || x.thought===true) return '';
  if(x.image_url || x.inlineData || /image|audio|file/.test(x.type)) return '〔附件〕';
  if(x.functionCall || ['function_call','tool_use'].includes(x.type)) return '调用工具 · '+str(x.name || x.functionCall?.name);
  return content(x.text ?? x.content ?? x.parts ?? x.output ?? x.message ?? x.functionResponse?.response,depth+1);
}
function responseParts(t) {
  let text='', final='';
  const calls=new Map();
  for(const e of list(t.response)){
    if(!e || typeof e!=='object') continue;
    const choice=e.choices?.[0], d=choice?.delta || choice?.message;
    text+=content(d || e.delta?.text || e.candidates?.[0]?.content || e.content || e.error);
    if(e.type==='response.output_text.delta') text+=str(e.delta);
    if(e.response?.output || e.output) final=content(e.response?.output || e.output);
    for(const a of list(d?.tool_calls)){
      const id=a?.index ?? a?.id ?? 0, tool=calls.get(id)||{name:'',arguments:''};
      tool.name+=str(a?.function?.name);
      tool.arguments+=str(a?.function?.arguments);
      calls.set(id,tool);
    }
    if(e.content_block?.type==='tool_use') calls.set(e.index,{name:e.content_block.name,arguments:''});
    if(e.delta?.partial_json && calls.has(e.index)) calls.get(e.index).arguments+=str(e.delta.partial_json);
    for(const item of [...list(e.item),...list(e.output),...list(e.response?.output),...list(e.content)]){
      if(['function_call','tool_use'].includes(item?.type)) calls.set(item.call_id || item.id || item.name,item);
    }
  }
  return {role:'assistant',content:str(t.reply)||text||final,tool_calls:[...calls.values()]};
}

export function Conversation({r,body,messages,trace,mode}) {
  const system=body?.system || body?.instructions || body?.systemInstruction;
  const items=trace?[responseParts(trace)]:[...(system?[{role:'system',content:system}]:[]),...list(messages)];
  return <>
    <div className="od-thread">
      {items.map((x,i)=>{
        const role=str(x?.role) || (x?.type?.startsWith?.('function_call')?'tool':'user');
        const ai=['assistant','model'].includes(role), user=role==='user';
        const title=ai?[r.native_label || r.native_app,r.native_model || r.model].filter(Boolean).join(' · '):user?r.username:role==='tool'?'工具':'系统';
        const tools=[...list(x?.tool_calls),...list(x?.content).filter(a=>a?.type==='tool_use')];
        const value=content(x);
        return <article key={i}>
          <div className="od-person"><LoadingIcon size={24} src={ai?r.native_icon:user?r.avatar:undefined} fallback={title}/>{title}</div>
          {value && <div className="od-text">{value}</div>}
          {tools.map((a,j)=><Raw key={j} data={a} label={'工具 · '+(str(a?.function?.name || a?.name)||'调用')}/>)}
          {!value && !tools.length && <small>无文本内容</small>}
        </article>;
      })}
      {!items.length && '无内容'}
      {!!body?.tools?.length && <Raw data={body.tools} label={'可用工具 · '+body.tools.length}/>}
    </div>
    <Raw data={trace?.response ?? body ?? messages} label={mode==='reply'?'响应原始 JSON':body?'请求原始 JSON':'原始 JSON'}/>
  </>;
}
