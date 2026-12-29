import React, {useMemo, useState} from 'react';
import LoadingIcon from './LoadingIcon';
import { clientIcon, clients as clientCatalogMap } from './clientIcons';
import { formatNumber } from './formatters.mjs';
import {
  buildConversationTimeline,
  formatCharCount,
  parseInlineTokens,
  parseMarkdownBlocks,
  summarizeToolGroup,
} from './traceConversation.mjs';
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
