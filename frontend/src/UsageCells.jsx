import {GroupIcon,GroupFactor} from './GroupIcon'
import { ArrowDownOutlined, ArrowUpOutlined } from '@ant-design/icons';
import { Database } from 'lucide-react';
import CacheRing from './CacheRing';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
const number = n => Number(n || 0).toLocaleString('zh-CN');
const duration = ms => !ms ? '—' : ms < 1000 ? ms + ' ms' : (Math.round(ms / 10) / 100).toFixed(2) + ' s';
export function Tokens({row:r}) {
  const read = r.cache_read_tokens || 0, write = r.cache_write_tokens || 0;
  const ratio = r.prompt_tokens && !r.legacy_cache_unverified ? Math.min(100, read * 100 / r.prompt_tokens) : null;
  const tone = ratio == null ? undefined : ratio < 30 ? 'bad' : ratio < 80 ? 'warn' : 'good';
  const emptyCache = r.legacy_cache_unverified || !read;
  return <Tooltip title={<div>输入 {number(r.prompt_tokens)} · 输出 {number(r.completion_tokens)}<br/>
    缓存读取 {number(read)} · 写入 {number(write)} · 命中率 {ratio == null ? '—' : ratio.toFixed(1)+'%'}
    {r.legacy_cache_unverified && <><br/>旧版未解析 DeepSeek 缓存字段，原记录为 0，实际命中未知</>}</div>}>
    <div className="log-tokens">
      <div><span><ArrowDownOutlined aria-label="输入" />{number(r.prompt_tokens)}</span>
        <span><ArrowUpOutlined aria-label="输出" />{number(r.completion_tokens)}</span></div>
      <small className="log-cache">
        <span className={'log-cache-read' + (emptyCache ? ' is-empty' : '')}>
          <Database size={12} strokeWidth={1.9} aria-hidden="true" />
          <span className="sr-only">缓存读取 </span>
          {r.legacy_cache_unverified ? '—' : number(read)}
        </span>
        <span className="log-cache-hit" data-tone={tone}>
          <CacheRing ratio={ratio} />
          <span className="sr-only">缓存命中 </span>
          {ratio == null ? '—' : ratio.toFixed(1)+'%'}
        </span>
      </small>
    </div>
  </Tooltip>;
}

export function Timing({row:r}) {
  const first = r.ttft_ms, total = r.latency_ms;
  const measured = first > 0 && first < total;
  const rate = measured && r.completion_tokens > 1 ? (r.completion_tokens-1)*1000/(total-first) : null;
  const tone = !measured ? undefined : first <= 1000 ? 'good' : first <= 3000 ? 'warn' : 'bad';
  return <div className="log-timing">
    <span>首字</span><b data-tone={tone}>{measured ? duration(first) : '—'}</b>
    <span>总耗时</span><b>{duration(total)}</b>
    <span>输出</span><b>{rate == null ? '—' : rate.toFixed(1)+' tok/s'}</b>
  </div>;
}

export function LogGroup({row:r,showSensitive}) {
    const sub = showSensitive
      ? (r.account_name || (r.account_id != null ? `#${r.account_id}` : '—'))
      : (r.account_id != null ? `#${r.account_id}` : null);
    const subTitle = showSensitive
      ? [r.account_name, r.account_id != null && `#${r.account_id}`].filter(Boolean).join(' · ')
      : (r.account_id != null ? `账户 #${r.account_id}` : undefined);
    return <div className="log-identity">
      {!!r.group_apps?.length && <GroupIcon size={25} apps={r.group_apps}/>}
      <div className="log-pair">
        <Tooltip title={r.group_name}><b>{r.group_name || '历史未留存'}</b></Tooltip>
        {(sub || r.group_factor!=null) && <Tooltip title={subTitle}><small className="log-group-meta">
          <GroupFactor value={r.group_factor}/><span className="log-account-id">{sub}</span>
        </small></Tooltip>}
      </div>
    </div>;
  };
