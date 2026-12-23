import React, { useState } from 'react';
import { Collapse, Descriptions, Empty, Flex, Segmented, Table, Typography } from 'antd';
import { fmtCredits, fmtDuration, fmtTime, RunBadge } from './shared';

const labels = {
  checked_in: '已签到', active: '活动开启', activity_name: '活动', today_credit: '今日积分',
  total_credits: '累计积分', streak_days: '连续签到', is_streak_day: '连签日',
  next_streak_day: '下次连签', credit: '本次积分', credits: '积分', claimed_credits: '已领积分',
  claimable_credits: '可领积分', claimable_count: '可领活动', claimed_count: '已领活动',
  campaign_count: '活动数', active_count: '生效活动', other_count: '其他活动',
  extra_credits: '额外积分', enable: '活动开启', did_checked_in: '先前已签',
  claimed_keys: '已领活动', failures: '失败', code: '错误码', submitted: '已提交',
  daily_status: '每日签到状态', daily_checked_in: '每日签到已签',
  daily_reward_credits: '每日签到奖励', daily_streak_days: '每日连签', daily_error: '每日签到错误',
  credits_total: '积分合计', total_reward_credits: '累计签到积分', quota_awarded: '获得额度', checkin_date: '签到日期',
  total_checkins: '累计签到次数', total_checkin_quota: '累计签到额度', quota: '余额',
  balance: '余额', username: '用户名', email: '邮箱', protocol: '签到协议',
  reward_range: '奖励范围', reward_amount: '奖励额度', new_balance: '签到后余额',
  newBalance: '签到后余额', checked_in_at: '签到时间', checkedInAt: '签到时间',
  risk_events: '重试记录', attempts: '尝试次数', cooldown_until: '冷却截止',
  cooldown_reason: '冷却原因', recovery: '恢复建议', description: '描述词',
  raw_message: '上游原文', metrics: '指标', model: '模型', prompt: '提示词',
  response: '响应', error: '错误', mode: '测试模式', endpoint: '接口', tokens: 'Token', duration_ms: '耗时 (ms)',
};
const kinds = { all: '全部', checkin: '签到', test: '测试' };
const columns = [
  { title: '活动', dataIndex: 'id' }, { title: '类型', dataIndex: 'action' },
  { title: '状态', dataIndex: 'status', render: (s, row) => `${s}${row.active === false ? ' · 已结束' : ''}` },
  { title: '积分', dataIndex: 'amount' }, { title: '时间', dataIndex: 'window' },
];

function display(key, value) {
  if (key === 'mode') return value === 'image' ? '生图测试' : value === 'compact' ? 'Compact 探测' : '常规请求';
  if (key === 'metrics') return [
    value.requests != null && `请求 ${value.requests} 次`, value.tokens != null && `${value.tokens} tokens`,
    value.latency_ms != null && fmtDuration(value.latency_ms), value.credits != null && `${fmtCredits(value.credits)} 积分`,
  ].filter(Boolean).join(' · ');
  if (key === 'risk_events' && Array.isArray(value)) return value.map((item) =>
    `第 ${item.attempt} 次 ${item.result || ''} 等待 ${item.wait_sec ?? '—'}s ${item.message || ''}`).join('\n');
  if (Array.isArray(value)) return value.map((v) => display('', v)).join('、');
  if (typeof value === 'boolean') return value ? '是' : '否';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

function RunDetails({ run }) {
  const { campaigns, ...details } = run.details || {};
  const items = Object.entries(details).filter(([key, value]) =>
    !(key === 'description' && (value === details.prompt || value === run.message)) &&
    key !== 'chat_id' && !key.startsWith('_') && value != null && value !== '' && !(Array.isArray(value) && !value.length)
  ).map(([key, value]) => ({ key, label: labels[key] || key, children: display(key, value) }));
  if (run.message && run.message !== details.response && run.message !== details.error) {
    items.unshift({ key: 'run-message', label: '结果', children: run.message });
  }
  return <Flex vertical gap={12}>
    <Descriptions size="small" column={1} items={items} />
    {Array.isArray(campaigns) && campaigns.length > 0 && <Table size="small" pagination={false} columns={columns}
      scroll={{ x: 500 }} dataSource={campaigns.map((item, key) => ({ ...item, key }))} />}
  </Flex>;
}

export default function RunHistory({ runs }) {
  const [filter, setFilter] = useState('all');
  const rows = runs.filter((r) => filter === 'all' || filter === r.kind || (filter === 'test' && ['chat', 'compact', 'image'].includes(r.kind)));
  return <Flex vertical gap={16}>
    <Segmented block value={filter} onChange={setFilter} options={Object.entries(kinds).map(([value, label]) => ({ value, label }))} />
    {rows.length ? <Collapse size="small" expandIconPosition="end" items={rows.map((run) => ({
      key: String(run.id),
      className: run.status === 'failed' ? 'run-failed-item' : undefined,
      label: <Flex vertical gap={3} className="history-row">
        <Flex justify="space-between" align="center" wrap gap={6}>
          <Flex align="center" gap={8}><Typography.Text strong>{{ image: '生图测试', chat: '对话测试', compact: 'Compact 探测' }[run.kind] || kinds[run.kind]}</Typography.Text><RunBadge run={run} /></Flex>
          <Typography.Text type="secondary">{fmtTime(run.created_at)}</Typography.Text>
        </Flex>
        <Typography.Text type="secondary" ellipsis>{run.message}</Typography.Text>
      </Flex>,
      children: <RunDetails run={run} />,
    }))} /> : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无记录" />}
  </Flex>;
}
