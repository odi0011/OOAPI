import React, { memo, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Badge, Button, Descriptions, Flex, Modal, Popover, Typography } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { HOVER_TIMING, createHoverTimer } from './hoverIntent.js';
import { fmtCredits, fmtDuration } from './shared';
import { formatDateTime, formatNumber } from './formatters.mjs';
import { Activity, Database, Image as ImageIcon, Layers } from 'lucide-react';
import CacheRing from './CacheRing';
import { formatTokens } from './logAnalytics';
import { ModelIcon } from './Models';

const labels = { success: '成功', already: '已签到', info: '提示', failed: '失败', unknown: '无记录' };
const colors = { success: 'success', already: 'success', info: 'warning', failed: 'error', unknown: 'default' };
const slowSuccess = run => run?.kind !== 'image' && (run?.status === 'success' || run?.status === 'already') && run.duration_ms > 10000;
const tone = run => slowSuccess(run) ? 'info' : (run?.status || 'unknown');
const runLabel = run => slowSuccess(run) ? '成功（响应较慢）' : labels[run.status];
const kinds = { image: '生图测试', test: '状态测试', checkin: '签到', chat: '对话测试', compact: 'Compact 探测' };
const count = 60;
const taskLabel = (run) => `${run.trigger === 'schedule' ? '定时' : '手动'}${kinds[run.kind] || '对话测试'}`;
const resultText = (run) => (run.status === 'failed' && run.message) || run.response || run.message || '—';


function resolveModel(catalog, key) {
  if (!key) return null;
  const hit = (catalog?.models || []).find((item) => item.id === key);
  return hit || { id: key };
}

function ModelValue({ app, catalog, icons, modelKey: key }) {
  const model = resolveModel(catalog, key);
  if (!model) return <span className="run-tip-value">—</span>;
  const label = model.name || model.id;
  return (
    <Tooltip title={model.id !== label ? `${label} · ${model.id}` : label}>
      <span className="run-tip-value run-model-value">
        <ModelIcon app={app} icons={icons} model={model} size={14} />
        <span className="run-model-name">{label}</span>
      </span>
    </Tooltip>
  );
}

function RunTip({ run, app, catalog, icons }) {
  if (!run) return <Typography.Text type="secondary">无记录</Typography.Text>;
  return <Flex vertical gap={8} className="run-tip" role="region" aria-label="测试摘要">
    {run.preview && <img className="run-preview" key={run.id} src={run.preview} alt="生图测试结果" onError={e=>{e.currentTarget.hidden=true}} />}
    {!(run.kind === 'image' && run.status === 'success') && <Flex align="center" className={`run-tip-result is-${tone(run)}`}>
      <span className="run-tip-result-text">{resultText(run)}</span>
    </Flex>}
    <Flex vertical gap={4} className="run-tip-meta">
      {[
        ['模型', <ModelValue key="m" {...{ app, catalog, icons }} modelKey={run.model} />],
        ['耗时', fmtDuration(run.duration_ms)],
        ['时间', run.time || '—'],
        ['任务', taskLabel(run)],
      ].map(([label, value]) => (
        <div className="run-tip-row" key={label}>
          <span className="run-tip-label">{label}</span>
          {label === '模型' ? value : <Tooltip title={value}><span className="run-tip-value">{value}</span></Tooltip>}
        </div>
      ))}
    </Flex>
  </Flex>;
}

function RunDetail({ run, name, app, catalog, icons }) {
  const result = resultText(run);
  const items = [
    ['任务', taskLabel(run)],
    ['模型', run.model ? <ModelValue {...{ app, catalog, icons }} modelKey={run.model} /> : null],
    ['耗时', fmtDuration(run.duration_ms)],
    ['Token', run.tokens != null ? formatNumber(run.tokens) : null],
    ['积分', run.credits != null ? fmtCredits(run.credits) : null],
    ['提示词', run.description && run.description !== result ? run.description : null],
    ['恢复', run.recovery],
  ].filter(([, value]) => value != null && value !== false && value !== '').map(([label, children]) => ({ key: label, label, children }));
  return <Flex vertical gap={14} className="run-detail">
    <Flex align="center" justify="space-between" gap={8} wrap>
      <Badge status={colors[tone(run)]} text={runLabel(run)} />
      <Typography.Text type="secondary">{name} · {run.time}</Typography.Text>
    </Flex>
    <div className={`run-detail-result is-${tone(run)}`}>
      <Typography.Text type="secondary" className="run-detail-label">结果</Typography.Text>
      <div className="run-detail-text">{result}</div>
    </div>
    {!!items.length && <Descriptions size="small" column={1} items={items} />}
  </Flex>;
}

// A single keyboard stop and a single movable hover tip for the entire strip.
export function DailyUsage({ usage = {}, showDetails = true }) {
  const { calls=0, input=0, output=0, read=0, write=0 } = usage;
  const ratio = input ? Math.min(100, 100 * read / input) : null;
  const hit = ratio == null ? '—' : ratio.toFixed(1)+'%';
  const tone = ratio == null ? undefined : ratio < 30 ? 'bad' : ratio < 80 ? 'warn' : 'good';
  const detail = `今日调用 ${formatTokens(calls)} 次 · 总 Token ${formatTokens(input+output)} · 输入 ${formatTokens(input)} · 输出 ${formatTokens(output)} · 缓存读取 ${formatTokens(read)} · 写入 ${formatTokens(write)} · 命中率 ${hit}`;
  const metrics = (
    <span role={showDetails ? undefined : 'group'} tabIndex={showDetails ? 0 : undefined} aria-label={detail} className="daily-usage">
      <span><Activity size={13} aria-hidden="true"/>{formatTokens(calls,true)}次</span>
      <span><Layers size={13} aria-hidden="true"/>{formatTokens(input+output,true)}</span>
      <span className="log-cache-read"><Database size={12} aria-hidden="true"/>{formatTokens(read+write,true)}</span>
      <span data-tone={tone}><CacheRing ratio={ratio}/>{hit}</span>
    </span>
  );
  return showDetails ? <Tooltip title={detail} trigger={['hover','focus','click']}>{metrics}</Tooltip> : metrics;
}

const periodColors = { '5h': '#ea870f', '1d': '#1684e8', '7d': '#8754db', '30d': '#009d81' };

export function QuotaRing({ period }) {
  const { seconds, remaining, reset_at } = period;
  const label = seconds % 86400 === 0 ? seconds / 86400 + 'd'
    : seconds % 3600 === 0 ? seconds / 3600 + 'h'
    : seconds % 60 === 0 ? seconds / 60 + 'm' : seconds + 's';
  const color = periodColors[label] || '#537195';
  const reset = reset_at ? '，重置于 ' + formatDateTime(reset_at) : '';
  const title = label + ' 剩余 ' + Number(remaining.toFixed(2)) + '%' + reset;
  return <Tooltip title={title} trigger={['hover', 'focus', 'click']}>
    <span className="quota-period" tabIndex={0} aria-label={title}>
      <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true">
        <circle cx="8" cy="8" r="6.5" fill="none" stroke="#dce3ee" strokeWidth="2.5" />
        <circle cx="8" cy="8" r="6.5" fill="none" stroke={color} strokeWidth="2.5"
          pathLength="100" strokeDasharray={remaining + ' 100'} transform="rotate(-90 8 8)" />
      </svg>
      {label}
    </span>
  </Tooltip>;
}

function StatusBars({ usage, name, row, app, catalog, icons }) {
  const [hover, setHover] = useState(null);
  const [detail, setDetail] = useState(null);
  const strip = useRef(null);
  const popover = useRef(null);
  const hoverOpenTimer = useRef(null);
  const hoverCloseTimer = useRef(null);
  if (!hoverOpenTimer.current) hoverOpenTimer.current = createHoverTimer();
  if (!hoverCloseTimer.current) hoverCloseTimer.current = createHoverTimer();
  const hoverRef = useRef(hover);
  hoverRef.current = hover;
  const pendingIndex = useRef(null);
  const open = hover != null && !!row;

  const closeHover = () => {
    pendingIndex.current = null;
    hoverOpenTimer.current?.cancel();
    hoverCloseTimer.current?.cancel();
    setHover(null);
  };
  const showHover = (index) => {
    pendingIndex.current = null;
    hoverOpenTimer.current?.cancel();
    hoverCloseTimer.current?.cancel();
    setHover(index);
  };

  // The anchor moves between grid columns without changing size, so ResizeObserver alone is insufficient.
  useLayoutEffect(() => {
    if (open) popover.current?.forceAlign();
  }, [hover, open]);

  useEffect(() => {
    if (!open) return undefined;
    const outside = (event) => {
      if (!strip.current?.contains(event.target) && !popover.current?.popupElement?.contains(event.target)) closeHover();
    };
    const escape = (event) => {
      if (event.key !== 'Escape' && event.key !== 'Esc') return;
      event.preventDefault();
      closeHover();
      strip.current?.focus?.({ preventScroll: true });
    };
    window.addEventListener('blur', closeHover);
    const scroll = (event) => { if (!popover.current?.popupElement?.contains(event.target)) closeHover(); };
    document.addEventListener('scroll', scroll, true);
    document.addEventListener('visibilitychange', closeHover);
    document.addEventListener('pointerdown', outside, true);
    document.addEventListener('keydown', escape);
    return () => {
      window.removeEventListener('blur', closeHover);
      document.removeEventListener('scroll', scroll, true);
      document.removeEventListener('visibilitychange', closeHover);
      document.removeEventListener('pointerdown', outside, true);
      document.removeEventListener('keydown', escape);
    };
  }, [open]);

  useEffect(() => () => {
    hoverOpenTimer.current?.dispose();
    hoverCloseTimer.current?.dispose();
  }, []);

  if (!row?.runs) return <Typography.Text type="secondary">状态记录暂不可用</Typography.Text>;
  const runs = row.runs.slice(-count);
  const slots = [...Array(count - runs.length).fill(null), ...runs];
  const chats = runs.filter(r => r.kind !== 'image');
  const ok = chats.filter((r) => r.status === 'success' || r.status === 'already').length;
  const failed = chats.filter((r) => r.status === 'failed').length;
  const total = ok + failed;
  const uptime = total ? `${Number((ok * 100 / total).toFixed(2))}%` : '—';
  const activeIndex = hover ?? count - 1;
  const activeRun = slots[activeIndex];
  const quotaValues = catalog?.balance?.values || {};
  const imageRemaining = quotaValues.image_gen_remaining;
  const imageResetAt = quotaValues.image_gen_reset_after;
  const hasImageQuota = Number.isInteger(imageRemaining) && imageRemaining >= 0;
  let imageResetText = '';
  if (typeof imageResetAt === 'string' && imageResetAt) {
    const resetTime = Date.parse(imageResetAt);
    if (Number.isFinite(resetTime)) imageResetText = formatDateTime(resetTime);
  }
  const imageQuotaTitle = hasImageQuota
    ? `生图剩余 ${imageRemaining} 次${imageResetText ? ` · 重置于 ${imageResetText}` : ''}`
    : '';

  function indexAt(event) {
    const bounds = event.currentTarget.getBoundingClientRect();
    const x = event.clientX - bounds.left;
    if (x < 0 || x >= bounds.width || event.clientY < bounds.top || event.clientY > bounds.bottom) return null;
    const item = event.target?.dataset?.index;
    return item == null || event.pointerType === 'touch' ? Math.floor(x * count / bounds.width) : Number(item);
  }

  function pointerEnter(event) {
    if (event.pointerType === 'touch') return;
    const index = indexAt(event);
    if (index == null || index < 0 || index >= count) return;
    hoverCloseTimer.current?.cancel();
    if (hoverRef.current != null) {
      showHover(index);
      return;
    }
    pendingIndex.current = index;
    if (hoverOpenTimer.current?.isPending()) return;
    hoverOpenTimer.current?.schedule(HOVER_TIMING.hoverCardDelay, () => {
      const target = pendingIndex.current;
      pendingIndex.current = null;
      if (target == null) return;
      setHover(target);
    });
  }

  function pointerMove(event) {
    if (event.pointerType === 'touch') return;
    const index = indexAt(event);
    if (index == null || index < 0 || index >= count) return;
    if (hoverRef.current != null) {
      hoverCloseTimer.current?.cancel();
      setHover(index);
      return;
    }
    pendingIndex.current = index;
  }

  function pointerLeave(event) {
    if (event.pointerType === 'touch') return;
    pendingIndex.current = null;
    hoverOpenTimer.current?.cancel();
    if (hoverRef.current == null) return;
    hoverCloseTimer.current?.schedule(HOVER_TIMING.hoverCardLeave, () => {
      setHover(null);
    });
  }

  function openDetail(event) {
    const dataIndex = event.target?.dataset?.index;
    const index = dataIndex != null ? Number(dataIndex) : indexAt(event);
    if (index == null || index < 0 || index >= count) return;
    const run = slots[index];
    if (!run) return;
    closeHover();
    setDetail(run);
  }

  function changeRun(event) {
    const last = count - 1;
    const moves = { ArrowLeft: Math.max(activeIndex - 1, 0), ArrowRight: Math.min(activeIndex + 1, last), Home: 0, End: last };
    if (event.key === 'Escape') {
      event.preventDefault();
      closeHover();
      strip.current?.focus?.({ preventScroll: true });
    } else if (event.key in moves) {
      event.preventDefault();
      showHover(moves[event.key]);
    } else if (event.key === 'Enter' || event.key === ' ') {
      if (!slots[activeIndex]) return;
      event.preventDefault();
      closeHover();
      setDetail(slots[activeIndex]);
    }
  }

  return (
    <Flex vertical gap={9} className="account-status-bars">
      <Flex justify="space-between" align="center" className="status-label">
        <DailyUsage usage={usage}/>
        {app?.id === 'openai' ? (
          <Flex align="center" gap={8} className="quota-periods">
            {hasImageQuota && (
              <Tooltip title={imageQuotaTitle} trigger={['hover', 'focus', 'click']}>
                <span className={`quota-period image-quota${imageRemaining === 0 ? ' is-empty' : ''}`}
                  tabIndex={0} aria-label={imageQuotaTitle}>
                  <ImageIcon size={14} aria-hidden="true" />{imageRemaining}次
                </span>
              </Tooltip>
            )}
            {catalog?.balance?.values?.windows?.map((period, index) =>
              <QuotaRing key={period.seconds + '-' + index} period={period} />)}
          </Flex>
        ) : <Tooltip trigger={['hover', 'focus', 'click']}
          title={`仅统计对话测试：成功 ${ok} 次（其中超过 10 秒 ${runs.filter(slowSuccess).length} 次），失败 ${failed} 次，其他 ${chats.length - total} 次。`}>
          <Button type="text" size="small" className="uptime-help">
            <Typography.Text type="secondary">可用率</Typography.Text><Typography.Text strong>{uptime}</Typography.Text>
          </Button>
        </Tooltip>}
      </Flex>
      <div className="status-bars" ref={strip} data-account={row.id} data-uptime={uptime}
        style={{ gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))` }}
        role="slider" tabIndex={0} aria-label={`${name} 账户状态，左右键查看，回车打开详情`}
        aria-haspopup="dialog" aria-expanded={open} aria-valuemin={1} aria-valuemax={count} aria-valuenow={activeIndex + 1}
        aria-valuetext={activeRun ? `${activeRun.time} ${kinds[activeRun.kind] || '任务'} ${runLabel(activeRun)}` : '无记录'}
        onKeyDown={changeRun}
        onFocus={(event) => { if (event.currentTarget.matches(':focus-visible')) showHover(activeIndex); }}
        onBlur={closeHover}
        onPointerEnter={pointerEnter} onPointerMove={pointerMove} onPointerLeave={pointerLeave}
        onPointerCancel={closeHover} onClick={openDetail}>
        {slots.map((item, index) => (
          <span className={`status-bar ${tone(item)}${item?.kind === 'image' ? ' image-bar' : ''}${open && activeIndex === index ? ' current' : ''}`}
            key={index} data-run={item?.id} data-index={index} aria-hidden="true" />
        ))}
        <Popover ref={popover} open={open} trigger={[]} transitionName="" fresh placement="top"
          autoAdjustOverflow={{ shiftX: true }} align={{ htmlRegion: 'visible' }}
          classNames={{ root: 'run-popover' }} content={<RunTip run={activeRun} app={app} catalog={catalog} icons={icons} />}>
          <span className="run-anchor" aria-hidden="true" style={{ gridColumn: `${activeIndex + 1} / span 1` }} />
        </Popover>
      </div>
      <Modal open={!!detail} centered className="panel-modal run-detail-modal" width={600}
        title={<Flex align="center" gap={8}><Typography.Text strong>测试详情</Typography.Text>
          {detail && <Badge status={colors[tone(detail)]} text={runLabel(detail)} />}</Flex>}
        onCancel={() => setDetail(null)}
        footer={<Flex justify="flex-end"><Button onClick={() => setDetail(null)}>关闭</Button></Flex>}>
        {detail && <RunDetail run={detail} name={name} app={app} catalog={catalog} icons={icons} />}
      </Modal>
    </Flex>
  );
}

export default memo(StatusBars);
