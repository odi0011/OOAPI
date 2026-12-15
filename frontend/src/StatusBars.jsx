import React, { memo, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Badge, Button, Descriptions, Flex, Popover, Tooltip, Typography } from 'antd';
import { fmtDuration } from './shared';

const labels = { success: '成功', already: '已签到', info: '提示', failed: '失败', unknown: '无记录' };
const colors = { success: 'success', already: 'success', info: 'warning', failed: 'error', unknown: 'default' };
const kinds = { test: '状态测试', checkin: '签到', chat: '对话测试' };
const count = 60;

function RunInfo({ run }) {
  if (!run) return <Typography.Text type="secondary">无记录</Typography.Text>;
  const result = run.response || run.message;
  const items = [
    ['任务', `${run.trigger === 'schedule' ? '定时' : '手动'}${kinds[run.kind] || '对话测试'}`],
    ['模型', run.model], ['结果', result],
    ['提示词', run.description && run.description !== result ? run.description : null], ['恢复', run.recovery],
    ['耗时', fmtDuration(run.duration_ms)], ['Token', run.tokens?.toLocaleString()], ['积分', run.credits],
  ].filter(([, value]) => value != null && value !== false && value !== '');
  return (
    <Flex vertical gap={6} className="run-info">
      <Flex justify="space-between" align="center" gap={8}>
        <Typography.Text strong>{run.time}</Typography.Text>
        <Badge status={colors[run.status]} text={labels[run.status]} />
      </Flex>
      <Descriptions size="small" column={1} items={items.map(([label, children]) => ({ key: label, label, children }))} />
    </Flex>
  );
}

// A single keyboard stop and a single movable popover for the entire strip.
function StatusBars({ name, row }) {
  const [cursor, setCursor] = useState(null);
  const strip = useRef(null);
  const popover = useRef(null);
  const open = cursor != null && !!row;
  const close = () => setCursor(null);

  // The anchor moves between grid columns without changing size, so ResizeObserver alone is insufficient.
  useLayoutEffect(() => {
    if (open) popover.current?.forceAlign();
  }, [cursor, open]);

  useEffect(() => {
    if (!open) return;
    const outside = (event) => {
      if (!strip.current?.contains(event.target) && !popover.current?.popupElement?.contains(event.target)) close();
    };
    const escape = (event) => { if (event.key === 'Escape') close(); };
    window.addEventListener('blur', close);
    const scroll = (event) => { if (!popover.current?.popupElement?.contains(event.target)) close(); };
    document.addEventListener('scroll', scroll, true);
    document.addEventListener('visibilitychange', close);
    document.addEventListener('pointerdown', outside, true);
    document.addEventListener('keydown', escape);
    return () => {
      window.removeEventListener('blur', close);
      document.removeEventListener('scroll', scroll, true);
      document.removeEventListener('visibilitychange', close);
      document.removeEventListener('pointerdown', outside, true);
      document.removeEventListener('keydown', escape);
    };
  }, [open]);

  if (!row?.runs) return <Typography.Text type="secondary">状态记录暂不可用</Typography.Text>;
  const runs = row.runs.slice(-count);
  const slots = [...Array(count - runs.length).fill(null), ...runs];
  const ok = runs.filter((r) => r.status === 'success' || r.status === 'already').length;
  const failed = runs.filter((r) => r.status === 'failed').length;
  const total = ok + failed;
  const uptime = total ? `${Number((ok * 100 / total).toFixed(2))}%` : '—';
  const index = open ? cursor : count - 1;
  const run = slots[index];
  function point(event) {
    const bounds = event.currentTarget.getBoundingClientRect();
    const x = event.clientX - bounds.left;
    if (x < 0 || x >= bounds.width || event.clientY < bounds.top || event.clientY > bounds.bottom) return close();
    const item = event.target.dataset.index;
    setCursor(item == null || event.pointerType === 'touch' ? Math.floor(x * count / bounds.width) : Number(item));
  }
  function changeRun(event) {
    const last = count - 1;
    const moves = { ArrowLeft: Math.max(index - 1, 0), ArrowRight: Math.min(index + 1, last), Home: 0, End: last };
    if (event.key in moves) {
      event.preventDefault();
      setCursor(moves[event.key]);
    }
  }
  return (
    <Flex vertical gap={9} className="account-status-bars">
      <Flex justify="space-between" align="center" className="status-label">
        <Typography.Text type="secondary">近 {count} 次状态</Typography.Text>
        <Tooltip trigger={['hover', 'focus', 'click']}
          title={`仅统计对话测试：成功 ${ok} 次，失败 ${failed} 次，其他 ${runs.length - total} 次。`}>
          <Button type="text" size="small" className="uptime-help">
            <Typography.Text type="secondary">可用率</Typography.Text><Typography.Text strong>{uptime}</Typography.Text>
          </Button>
        </Tooltip>
      </Flex>
      <div className="status-bars" ref={strip} data-account={row.id} data-uptime={uptime}
        style={{ gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))` }}
        role="slider" tabIndex={0} aria-label={`${name} 账户状态，左右键查看每次执行`}
        aria-valuemin={1} aria-valuemax={count} aria-valuenow={index + 1}
        aria-valuetext={run ? `${run.time} ${kinds[run.kind]} ${labels[run.status]}` : '无记录'} onKeyDown={changeRun}
        onFocus={(e) => { if (e.currentTarget.matches(':focus-visible')) setCursor(index); }} onBlur={close}
        onPointerEnter={point} onPointerMove={point} onPointerDown={point} onPointerCancel={close}
        onPointerLeave={(e) => { if (e.pointerType !== 'touch') close(); }}>
        {slots.map((item, i) => (
          <span className={`status-bar ${item?.status || 'unknown'}${open && index === i ? ' current' : ''}`} key={i}
            data-run={item?.id} data-index={i} aria-hidden="true" />
        ))}
        <Popover ref={popover} open={open} trigger={[]} transitionName="" fresh
          autoAdjustOverflow={{ shiftX: true }} align={{ htmlRegion: 'visible' }}
          classNames={{ root: 'run-popover' }} content={<RunInfo run={run} />}>
          <span className="run-anchor" aria-hidden="true" style={{ gridColumn: `${index + 1} / span 1` }} />
        </Popover>
      </div>
    </Flex>
  );
}

export default memo(StatusBars);
