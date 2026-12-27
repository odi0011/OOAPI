import LoadingIcon from './LoadingIcon';
import React from 'react';
import { Badge, Flex, Tag, Typography } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';

export const DEFAULT_PROMPT = 'ciallo~';

export function fmtOD(value) {
  return Number(value ?? 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 8 });
}

export function fmtTime(value) {
  return value?.slice(0, 16) || '—';
}

export function fmtClock(epoch) {
  return new Date(epoch * 1000).toLocaleTimeString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false });
}

export function fmtDuration(ms) {
  if (ms == null) return '—';
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
}

export function fmtCredits(value) {
  const number = Number(value);
  if (value == null || !Number.isFinite(number)) return null;
  return Number(number.toPrecision(4)).toLocaleString('zh-CN', { maximumFractionDigits: 6 });
}

export function fmtFactor(value) {
  const number = Number(value);
  if (value == null || !Number.isFinite(number)) return '—';
  return `${number}×`;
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
