import React, {useMemo, useState} from 'react';
import LoadingIcon from './LoadingIcon';
import { ModelIcon } from './Models';
import { clientIcon, clients as clientCatalogMap } from './clientIcons';
import { formatNumber } from './formatters.mjs';
import {
  buildConversationTimeline,
  formatCharCount,
  parseInlineTokens,
  parseMarkdownBlocks,
  summarizeToolGroup,
} from './traceConversation.mjs';
import {
  formatCompactTokens,
  formatExactTokens,
  parseRouteSnapshot,
} from './traceRoute.mjs';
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

function FoldIcon({ name, className = 'od-ico' }) {
  const props = {
    className,
    viewBox: '0 0 16 16',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: '1.6',
    strokeLinecap: 'round',
    strokeLinejoin: 'round',
    'aria-hidden': 'true',
  };
  if (name === 'chevron') return <svg {...props}><path d="M6 3.75 10.25 8 6 12.25" /></svg>;
  if (name === 'terminal') return <svg {...props}><path d="m3.5 5 3 3-3 3M8 11h4.5" /></svg>;
  if (name === 'file') return <svg {...props}><path d="M4.5 2.5h5l3 3v8h-8z" /><path d="M9.5 2.5v3h3" /></svg>;
  if (name === 'edit') return <svg {...props}><path d="m10.5 2.75 2.75 2.75-7 7H3.5v-2.75z" /></svg>;
  if (name === 'search') return <svg {...props}><circle cx="7" cy="7" r="4.25" /><path d="m10.2 10.2 3.3 3.3" /></svg>;
  if (name === 'globe') return <svg {...props}><circle cx="8" cy="8" r="5.5" /><path d="M2.7 8h10.6M8 2.5c1.6 1.5 2.4 3.4 2.4 5.5S9.6 12 8 13.5C6.4 12 5.6 10.1 5.6 8S6.4 4 8 2.5Z" /></svg>;
  if (name === 'bot') return <svg {...props}><rect x="2.75" y="4.5" width="10.5" height="8" rx="2" /><path d="M8 2.25v2.25M6 8.5h.01M10 8.5h.01" /></svg>;
  if (name === 'system') return <svg {...props}><path d="M3 4.5h10M3 8h7M3 11.5h10" /></svg>;
  if (name === 'thought') return <svg {...props}><path d="M8 2.5a4.25 4.25 0 0 0-2.25 7.85c.4.25.65.68.65 1.15v.25h3.2v-.25c0-.47.25-.9.65-1.15A4.25 4.25 0 0 0 8 2.5ZM6.5 13.75h3" /></svg>;
  return <svg {...props}><path d="M9.8 3.2a3.3 3.3 0 0 0-4.3 4.3L2.8 10.2a1.2 1.2 0 1 0 1.7 1.7l2.7-2.7a3.3 3.3 0 0 0 4.3-4.3L9.9 6.5 8.5 5.1Z" /></svg>;
}

function InlineText({ text }) {
  const tokens = useMemo(() => parseInlineTokens(text), [text]);
  return tokens.map((tok, idx) => {
    if (tok.type === 'code') return <code key={idx} className="od-md-code">{tok.value}</code>;
    if (tok.type === 'strong') return <strong key={idx}>{tok.value}</strong>;
    if (tok.type === 'em') return <em key={idx}>{tok.value}</em>;
    if (tok.type === 'del') return <del key={idx}>{tok.value}</del>;
    if (tok.type === 'link') {
      return <a key={idx} href={tok.href} target="_blank" rel="noopener noreferrer">{tok.label}</a>;
    }
    return <React.Fragment key={idx}>{tok.value}</React.Fragment>;
  });
}

function MarkdownView({ text }) {
  const blocks = useMemo(() => parseMarkdownBlocks(text), [text]);
  return (
    <div className="od-md">
      {blocks.map((block, idx) => {
        if (block.type === 'heading') {
          const Tag = block.level === 1 ? 'h2' : block.level === 2 ? 'h3' : 'h4';
          return <Tag key={idx}><InlineText text={block.text} /></Tag>;
        }
        if (block.type === 'code') {
          return (
            <div key={idx} className="od-md-pre-wrap">
              {block.lang && <div className="od-md-pre-lang">{block.lang}</div>}
              <pre className="od-md-pre"><code>{block.code}</code></pre>
            </div>
          );
        }
        if (block.type === 'ul') {
          return (
            <ul key={idx}>
              {block.items.map((item, j) => <li key={j}><InlineText text={item} /></li>)}
            </ul>
          );
        }
        if (block.type === 'ol') {
          return (
            <ol key={idx}>
              {block.items.map((item, j) => <li key={j}><InlineText text={item} /></li>)}
            </ol>
          );
        }
        if (block.type === 'blockquote') {
          return (
            <blockquote key={idx}>
              {block.lines.map((line, j) => <p key={j}><InlineText text={line} /></p>)}
            </blockquote>
          );
        }
        if (block.type === 'table') {
          return (
            <div key={idx} className="od-md-table-wrap">
              <table>
                <thead>
                  <tr>{block.headers.map((h, j) => <th key={j}><InlineText text={h} /></th>)}</tr>
                </thead>
                <tbody>
                  {block.rows.map((row, rIdx) => (
                    <tr key={rIdx}>{row.map((cell, cIdx) => <td key={cIdx}><InlineText text={cell} /></td>)}</tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        if (block.type === 'hr') return <hr key={idx} />;
        const lines = String(block.text || '').split('\n');
        return (
          <p key={idx}>
            {lines.map((line, j) => (
              <React.Fragment key={j}>
                {j > 0 && <br />}
                <InlineText text={line} />
              </React.Fragment>
            ))}
          </p>
        );
      })}
    </div>
  );
}

function SystemGroupFold({ entry }) {
  const [open, setOpen] = useState(false);
  const [openIdx, setOpenIdx] = useState({});
  const title = entry.items.length === 1
    ? entry.items[0].label
    : `系统提示词与上下文 · ${entry.items.length} 项`;
  return (
    <div className="od-fold od-sys-group">
      <button type="button" className="od-fold-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <FoldIcon name="chevron" className={`od-chev${open ? ' is-open' : ''}`} />
        <FoldIcon name="system" />
        <span className="od-fold-title">{title}</span>
        <span className="od-fold-meta">{formatCharCount(entry.totalChars)}</span>
      </button>
      {open && (
        <div className="od-fold-body">
          {entry.items.length === 1 ? (
            <pre className="od-code-pane">{entry.items[0].text}</pre>
          ) : (
            <div className="od-step-list">
              {entry.items.map((item, idx) => {
                const expanded = Boolean(openIdx[idx]);
                const preview = item.text.replace(/\s+/g, ' ').slice(0, 72);
                return (
                  <div key={idx} className="od-step-item">
                    <button
                      type="button"
                      className="od-step-btn"
                      aria-expanded={expanded}
                      onClick={() => setOpenIdx((prev) => ({ ...prev, [idx]: !prev[idx] }))}
                    >
                      <FoldIcon name="chevron" className={`od-chev${expanded ? ' is-open' : ''}`} />
                      <span className="od-step-verb">{item.label}</span>
                      <span className="od-step-target">{preview}</span>
                      <span className="od-step-meta">{formatCharCount(item.chars)}</span>
                    </button>
                    {expanded && <pre className="od-code-pane">{item.text}</pre>}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function ThinkingFold({ entry }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="od-fold od-thinking">
      <button type="button" className="od-fold-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <FoldIcon name="chevron" className={`od-chev${open ? ' is-open' : ''}`} />
        <FoldIcon name="thought" />
        <span className="od-fold-title">思考过程</span>
        <span className="od-fold-meta">{formatCharCount(entry.chars)}</span>
      </button>
      {open && (
        <div className="od-thinking-body">{entry.text}</div>
      )}
    </div>
  );
}

function ToolStepRow({ step }) {
  const [open, setOpen] = useState(false);
  const metaText = step.outputLines > 1
    ? `${step.outputLines} 行`
    : step.outputChars > 0
      ? formatCharCount(step.outputChars)
      : '';
  return (
    <div className="od-step-item">
      <button type="button" className="od-step-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <FoldIcon name="chevron" className={`od-chev${open ? ' is-open' : ''}`} />
        <FoldIcon name={step.icon} />
        <span className="od-step-verb">{step.verb}</span>
        {step.target && <span className="od-step-target">{step.target}</span>}
        {step.isError && <span className="od-step-err">错误</span>}
        {metaText && <span className="od-step-meta">{metaText}</span>}
      </button>
      {open && (
        <div className="od-tool-detail">
          {step.argsText && (
            <div className="od-tool-block">
              <div className="od-tool-label">参数 · {step.name}</div>
              <pre className="od-code-pane is-args">{step.argsText}</pre>
            </div>
          )}
          {step.outputText && (
            <div className="od-tool-block">
              <div className="od-tool-label">
                输出{step.outputLines > 1 ? ` · ${step.outputLines} 行` : ''}
                {step.isError && <span className="od-step-err">错误</span>}
              </div>
              <pre className="od-code-pane">{step.outputText}</pre>
            </div>
          )}
          {!step.argsText && !step.outputText && <div className="od-tool-empty">无参数与输出</div>}
        </div>
      )}
    </div>
  );
}

function ToolGroupFold({ steps }) {
  const [open, setOpen] = useState(false);
  const summary = summarizeToolGroup(steps);
  if (steps.length === 1 && summary.count === 1) {
    return (
      <div className="od-fold od-tool-single">
        <ToolStepRow step={steps[0]} />
      </div>
    );
  }
  const subParts = [
    summary.breakdown,
    summary.reminderCount > 0 ? `含 ${summary.reminderCount} 条上下文注入` : '',
  ].filter(Boolean).join(' · ');
  return (
    <div className="od-fold od-tool-group">
      <button type="button" className="od-fold-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <FoldIcon name="chevron" className={`od-chev${open ? ' is-open' : ''}`} />
        <FoldIcon name="terminal" />
        <span className="od-fold-title">已执行 {summary.count} 项操作</span>
        {subParts && <span className="od-fold-sub">{subParts}</span>}
        {summary.errors > 0 && <span className="od-step-err">{summary.errors} 错误</span>}
      </button>
      {open && (
        <div className="od-fold-body">
          <div className="od-step-list">
            {steps.map((step, idx) => <ToolStepRow key={step.id || idx} step={step} />)}
          </div>
        </div>
      )}
    </div>
  );
}

function UserBubble({ entry }) {
  const [expanded, setExpanded] = useState(false);
  const longText = entry.lines > 8 || entry.chars > 480;
  const shown = !longText || expanded
    ? entry.text
    : `${entry.text.split('\n').slice(0, 6).join('\n').slice(0, 420)}…`;
  return (
    <div className="od-turn od-turn-user">
      <div className="od-msg-user">
        {shown && <div className="od-user-text">{shown}</div>}
        {!!entry.attachments?.length && (
          <div className="od-attach-row">
            {entry.attachments.map((label, idx) => <span key={idx} className="od-attach-pill">{label}</span>)}
          </div>
        )}
        {longText && (
          <button type="button" className="od-expand-inline" onClick={() => setExpanded((v) => !v)}>
            {expanded ? '收起' : `展开全部（${entry.lines} 行）`}
          </button>
        )}
      </div>
    </div>
  );
}

function AssistantMessage({ entry }) {
  return (
    <div className="od-turn od-turn-assistant">
      {entry.text && <MarkdownView text={entry.text} />}
      {!!entry.attachments?.length && (
        <div className="od-attach-row">
          {entry.attachments.map((label, idx) => <span key={idx} className="od-attach-pill">{label}</span>)}
        </div>
      )}
    </div>
  );
}

export function Conversation({r,body,messages,trace,mode}) {
  const { entries, toolsCount } = useMemo(
    () => buildConversationTimeline({ body, messages, trace, mode }),
    [body, messages, trace, mode],
  );
  return <>
    <div className="od-thread">
      {entries.map((entry, idx) => {
        if (entry.kind === 'system_group') return <SystemGroupFold key={idx} entry={entry} />;
        if (entry.kind === 'thinking') return <ThinkingFold key={idx} entry={entry} />;
        if (entry.kind === 'tool_group') return <ToolGroupFold key={idx} steps={entry.steps} />;
        if (entry.kind === 'user') return <UserBubble key={idx} entry={entry} />;
        if (entry.kind === 'assistant') return <AssistantMessage key={idx} entry={entry} />;
        return null;
      })}
      {!entries.length && <div className="od-thread-empty">无对话内容</div>}
    </div>
    <div className="od-thread-foot">
      {toolsCount > 0 && <Raw data={body.tools} label={`可用工具 · ${toolsCount}`} />}
      <Raw data={trace?.response ?? body ?? messages} label={mode==='reply'?'响应原始 JSON':body?'请求原始 JSON':'原始 JSON'} />
    </div>
  </>;
}

function RouteAppChip({ app, account, accountName }) {
  const showAccount = account != null && account !== '' && account !== '—';
  const label = app?.label || (showAccount ? `账户 #${account}` : '路由');
  return (
    <span className="od-rt-app">
      {app?.icon ? (
        <LoadingIcon size={16} src={app.icon} fallback={label} />
      ) : (
        <span className="od-rt-app-dot" aria-hidden="true" />
      )}
      <span className="od-rt-app-name">{label}</span>
      {showAccount && <span className="od-rt-aid">#{account}</span>}
      {accountName && <span className="od-rt-aname">{accountName}</span>}
    </span>
  );
}

function RouteModelChip({ model, app, icons }) {
  if (!model) return null;
  return (
    <span className="od-rt-model">
      <ModelIcon app={{ id: app?.id, icon: app?.icon }} model={{ id: model }} icons={icons} />
      <span>{model}</span>
    </span>
  );
}

export function RouteTimeline({ r }) {
  const route = r?.price_snapshot?.route;
  const parsed = useMemo(() => parseRouteSnapshot(route, r), [route, r]);
  if (!route || !parsed.totalSteps) return null;

  const win = parsed.winningAttempt;
  const matchAccName = (aid) => (
    r.account_name && r.account_id != null && String(aid) === String(r.account_id) ? r.account_name : ''
  );

  return (
    <div className="od-rt">
      <div className="od-rt-summary">
        <div className="od-rt-flow">
          {r.model && (
            <RouteModelChip model={r.model} app={{ id: r.native_app, icon: r.native_icon }} icons={r.model_icons} />
          )}
          <span className="od-rt-arrow" aria-hidden="true">→</span>
          {win ? (
            <>
              <RouteAppChip app={win.app} account={win.account} accountName={matchAccName(win.account)} />
              {win.model && win.model !== r.model && (
                <RouteModelChip model={win.model} app={win.app} icons={r.model_icons} />
              )}
            </>
          ) : (
            <span className="od-rt-pill is-err">未命中可用路由</span>
          )}
        </div>
        <div className="od-rt-badges">
          {parsed.strategy && <span className="od-rt-pill is-brand">{parsed.strategy}</span>}
          {parsed.policies.map((pol, idx) => <span key={idx} className="od-rt-pill is-brand">{pol}</span>)}
          {parsed.candidates.length > 0 && <span className="od-rt-pill">候选 {parsed.candidates.length}</span>}
          {parsed.skips.length > 0 && <span className="od-rt-pill is-warn">跳过 {parsed.skips.length}</span>}
          {parsed.failedAttempts > 0 && <span className="od-rt-pill is-err">失败重试 {parsed.failedAttempts}</span>}
        </div>
      </div>

      {(parsed.attempts.length > 0 || parsed.errors.length > 0) && (
        <div className="od-rt-section">
          <div className="od-rt-sec-title">调度执行</div>
          <div className="od-rt-timeline">
            {parsed.attempts.map((a) => {
              const ok = a.status === 'ok';
              const plan = a.outputPlan;
              const estIn = plan && Number(plan.estimated_input) > 0 ? Number(plan.estimated_input) : 0;
              const inLimit = plan && Number(plan.input_limit) > 0 ? Number(plan.input_limit) : 0;
              const inPct = estIn && inLimit ? Math.min(100, (estIn / inLimit) * 100) : 0;
              const barTone = inPct >= 90 ? 'is-err' : inPct >= 75 ? 'is-warn' : '';
              const clamped = plan && plan.effective != null && plan.requested != null && plan.effective < plan.requested;

              const kvItems = [];
              if (a.effort) kvItems.push(['推理强度', a.effort]);
              if (a.thinking) kvItems.push(['思考配置', a.thinking]);
              if (plan && plan.requested != null) {
                kvItems.push([
                  '输出预算',
                  clamped
                    ? `${formatExactTokens(plan.requested)} → ${formatExactTokens(plan.effective)}`
                    : formatExactTokens(plan.effective ?? plan.requested),
                  clamped ? (plan.reason || '已裁剪') : (plan.reason === '原样' ? '原样' : plan.reason || ''),
                  clamped ? 'is-warn' : '',
                ]);
              } else if (a.maxTokens) {
                kvItems.push(['输出上限', a.maxTokens]);
              }
              if (plan?.maximum) {
                kvItems.push(['目录上限', formatExactTokens(plan.maximum)]);
              } else if (a.catalogMax && a.catalogMax !== '未知') {
                kvItems.push(['目录上限', a.catalogMax]);
              }
              if (a.toolsCount > 0 || a.toolResultsCount > 0) {
                const toolText = [
                  a.toolsCount > 0 ? `${a.toolsCount} 工具` : '',
                  a.toolResultsCount > 0 ? `${a.toolResultsCount} 回传` : '',
                  a.toolChoice || '',
                ].filter(Boolean).join(' · ');
                kvItems.push(['工具声明', toolText]);
              }
              if (a.parallelTools) kvItems.push(['并行调用', a.parallelTools]);
              if (plan?.shared) {
                kvItems.push(['共享窗口', `${formatCompactTokens(plan.shared)}（剩余 ${formatCompactTokens(plan.remaining)}）`]);
              }

              return (
                <div key={a.index} className={`od-rt-node ${ok ? 'is-ok' : 'is-err'}`}>
                  <span className="od-rt-dot" aria-hidden="true" />
                  <div className={`od-rt-card ${ok ? 'is-ok' : 'is-err'}`}>
                    <div className="od-rt-card-head">
                      <span className="od-rt-step-idx">
                        {a.index === 1 ? '第 1 次调度' : `故障切换 · 第 ${a.index} 次`}
                      </span>
                      <RouteAppChip app={a.app} account={a.account} accountName={matchAccName(a.account)} />
                      <RouteModelChip model={a.model} app={a.app} icons={r.model_icons} />
                      <span className={`od-rt-status ${ok ? 'is-ok' : 'is-err'}`}>
                        {ok ? `命中 · ${r.status_code || 200}` : (a.errorLabel || '调用失败')}
                      </span>
                    </div>

                    {kvItems.length > 0 && (
                      <div className="od-rt-kv">
                        {kvItems.map(([k, v, tag, tone]) => (
                          <div key={k} className="od-rt-kv-item">
                            <small>{k}</small>
                            <div>
                              <span>{v}</span>
                              {tag && <em className={tone || ''}>{tag}</em>}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}

                    {estIn > 0 && inLimit > 0 && (
                      <div className="od-rt-meter">
                        <div className="od-rt-meter-head">
                          <span>估算上下文占用</span>
                          <b>
                            {formatCompactTokens(estIn)} / {formatCompactTokens(inLimit)}
                            <small> ({inPct.toFixed(1)}%)</small>
                          </b>
                        </div>
                        <div className="od-rt-meter-track">
                          <div className={`od-rt-meter-fill ${barTone}`} style={{ width: `${Math.max(2, inPct)}%` }} />
                        </div>
                      </div>
                    )}

                    {!ok && (a.errorDetail || a.upstreamReqId || a.errorCode) && (
                      <div className="od-rt-err-note">
                        {a.errorCode && <code>{a.errorCode}</code>}
                        {a.errorDetail && <span>{a.errorDetail}</span>}
                        {a.upstreamReqId && <span>上游请求号 {a.upstreamReqId}</span>}
                      </div>
                    )}
                  </div>
                </div>
              );
            })}

            {parsed.errors.map((err, idx) => (
              <div key={`err-${idx}`} className="od-rt-node is-err">
                <span className="od-rt-dot" aria-hidden="true" />
                <div className="od-rt-card is-err">
                  <div className="od-rt-card-head">
                    <RouteAppChip app={err.app} account={err.account} accountName={matchAccName(err.account)} />
                    <RouteModelChip model={err.model} app={err.app} icons={r.model_icons} />
                    <span className="od-rt-status is-err">{err.label}</span>
                  </div>
                  {err.detail && <div className="od-rt-err-note">{err.detail}</div>}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {(parsed.candidates.length > 0 || parsed.skips.length > 0) && (
        <div className="od-rt-section">
          <div className="od-rt-sec-title">
            候选队列与筛选
            <span>{parsed.candidates.length} 候选{parsed.skips.length > 0 ? ` · ${parsed.skips.length} 跳过` : ''}</span>
          </div>

          {parsed.candidates.length > 0 && (
            <div className="od-rt-cands">
              {parsed.candidates.map((c, idx) => (
                <div key={`${c.rank}-${c.account}-${c.model}-${idx}`} className={`od-rt-cand is-${c.status}`}>
                  <span className="od-rt-rank">#{c.rank}</span>
                  <RouteAppChip app={c.app} account={c.account} accountName={matchAccName(c.account)} />
                  <RouteModelChip model={c.model} app={c.app} icons={r.model_icons} />
                  {c.status === 'selected' && <span className="od-rt-pill is-ok">已选用</span>}
                  {c.status === 'failed' && <span className="od-rt-pill is-err">{c.failLabel || '失败'}</span>}
                </div>
              ))}
            </div>
          )}

          {parsed.skips.length > 0 && (
            <div className="od-rt-skips">
              {parsed.skips.map((sk, idx) => (
                <div key={idx} className="od-rt-skip">
                  <span className={`od-rt-pill is-${sk.tone}`}>{sk.tag}</span>
                  <RouteAppChip app={sk.app} account={sk.account} accountName={matchAccName(sk.account)} />
                  <RouteModelChip model={sk.model} app={sk.app} icons={r.model_icons} />
                  <span className="od-rt-skip-msg">{sk.headline}</span>
                  {sk.remainingText && <span className="od-rt-skip-rem">{sk.remainingText}</span>}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {parsed.variant && (
        <div className="od-rt-section">
          <div className="od-rt-sec-title">变体策略</div>
          <div className="od-rt-variant">
            <div className="od-rt-kv">
              <div className="od-rt-kv-item">
                <small>模型映射</small>
                <div><span>{parsed.variant.alias} → {parsed.variant.base}</span></div>
              </div>
              {parsed.variant.template && (
                <div className="od-rt-kv-item">
                  <small>模板 / 通道</small>
                  <div><span>{parsed.variant.template}{parsed.variant.channel ? ` · ${parsed.variant.channel}` : ''}</span></div>
                </div>
              )}
              {parsed.variant.actionLabel && (
                <div className="od-rt-kv-item">
                  <small>会话动作</small>
                  <div>
                    <span>{parsed.variant.actionLabel}</span>
                    {parsed.variant.turn > 0 && <em>第 {parsed.variant.turn} 轮</em>}
                  </div>
                </div>
              )}
              {(parsed.variant.templateSwitches > 0 || parsed.variant.dedupRemoved > 0 || parsed.variant.compactionRecoveries > 0) && (
                <div className="od-rt-kv-item">
                  <small>周期状态</small>
                  <div>
                    <span>
                      {[
                        parsed.variant.templateSwitches > 0 ? `切换 ${parsed.variant.templateSwitches} 次` : '',
                        parsed.variant.dedupRemoved > 0 ? `去重 ${parsed.variant.dedupRemoved} 条` : '',
                        parsed.variant.compactionRecoveries > 0 ? `压缩恢复 ${parsed.variant.compactionRecoveries} 次` : '',
                      ].filter(Boolean).join(' · ')}
                    </span>
                  </div>
                </div>
              )}
            </div>
            {parsed.variant.skills.length > 0 && (
              <div className="od-rt-skills">
                <small>激活技能</small>
                <div className="od-rt-skill-tags">
                  {parsed.variant.skills.map((sk) => <span key={sk} className="od-rt-pill is-brand">{sk}</span>)}
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {parsed.notes.length > 0 && (
        <div className="od-rt-notes">
          {parsed.notes.map((n, idx) => (
            <div key={idx} className="od-rt-note-row">
              <RouteAppChip app={n.app} account={n.account} accountName={matchAccName(n.account)} />
              <span>{n.text}</span>
            </div>
          ))}
        </div>
      )}

      <Raw data={route} label="调度原始 JSON" />
    </div>
  );
}
