import LoadingIcon from './LoadingIcon';
import React from 'react';
import { Badge, Flex, Tag, Typography } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import {
  formatAmount,
  formatClock,
  formatCredits,
  formatDateTime,
  formatDuration,
  formatFactor,
} from './formatters.mjs';

export const DEFAULT_PROMPT = 'ciallo~';

export function fmtOD(value) {
  return formatAmount(value == null ? 0 : value, { minimumFractionDigits: 2, maximumFractionDigits: 8 });
}

export function fmtTime(value) {
  return formatDateTime(value, { seconds: false });
}

export function fmtClock(epoch) {
  return formatClock(epoch);
}

export function fmtDuration(ms) {
  return formatDuration(ms);
}

export function fmtCredits(value) {
  return formatCredits(value);
}

export function fmtFactor(value) {
  return formatFactor(value);
}

export function factorClass(value) {
  const number = Number(value);
  if (value == null || !Number.isFinite(number)) return 'factor-neutral';
  if (number < 0.5) return 'factor-success';
  if (number < 1) return 'factor-warning';
  if (number > 1) return 'factor-danger';
  return 'factor-neutral';
}

export function AppIcon({ app, size = 24 }) {
  return <LoadingIcon className="app-icon" src={app.icon} size={size} fallback={app.short || app.id} />;
}

export function Region({ app }) {
  if (!app.region) return null;
  const color = { 国际: 'blue', 中转: 'purple' }[app.region];
  return <Tag className="region" color={color} bordered={false}>{app.region}</Tag>;
}

export function AppLabel({ app, size = 22 }) {
  return (
    <Flex component="span" align="center" gap={7} className="app-label">
      <AppIcon app={app} size={size} />
      <Typography.Text ellipsis>{app.short}</Typography.Text>
      <Region app={app} />
    </Flex>
  );
}

export function appOptions(apps) {
  return apps.map((app) => ({
    value: app.id, label: <AppLabel app={app} />, title: [app.short, app.region].filter(Boolean).join(' '),
  }));
}

export function runState(run) {
  if (!run) return ['default', '未运行'];
  if (run.status === 'failed') return ['error', '失败'];
  if (run.status === 'info') {
    const labels = { INACTIVE: '暂无活动', COOLDOWN: '冷却中', UNSUPPORTED: '暂不支持' };
    return ['warning', labels[run.result] || '提示'];
  }
  if (['success', 'already'].includes(run.status)) return ['success', run.kind === 'checkin' ? '已签到' : '成功'];
  return ['default', run.status || '未知'];
}

export function RunBadge({ run, prefix }) {
  const [status, label] = runState(run);
  return (
    <Tooltip title={run && `${fmtTime(run.created_at)} · ${run.message || label}`}>
      <Badge status={status} text={prefix ? `${prefix}${label}` : label} />
    </Tooltip>
  );
}
