import { useCallback, useEffect, useState } from 'react';
import {
  App, Button, Card, Flex, Input, Segmented, Table, Tabs, Tag, Typography,
} from 'antd';
import { ReloadOutlined, SearchOutlined } from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';

const { Text } = Typography;

const CATEGORY_LABELS = {
  auth: { label: '登录注册', color: 'blue' },
  usage: { label: '调用记录', color: 'green' },
  access: { label: '访问记录', color: 'cyan' },
  redeem: { label: '兑换记录', color: 'gold' },
  mutate: { label: '修改记录', color: 'purple' },
};

const SOURCE_LABELS = {
  optimal: { label: '最优价', color: 'green' },
  key_preferred: { label: 'Key首选', color: 'blue' },
  unified: { label: '分组统一价', color: 'gold' },
};

const MODE_LABELS = {
  standard: { label: '普通计费', color: 'default' },
  cost: { label: '成本计费', color: 'geekblue' },
};

export function LogsPage({ isAdminView = false, isSuperadmin = false }) {
  const { message } = App.useApp();
  const [category, setCategory] = useState('all');
  const [q, setQ] = useState('');
  const [loading, setLoading] = useState(false);
  const [auditLogs, setAuditLogs] = useState([]);
  const [usageLogs, setUsageLogs] = useState([]);
  const [activeTab, setActiveTab] = useState('usage');

  const showSensitive = isAdminView && isSuperadmin;

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const endpoint = isAdminView ? '/api/admin/logs' : '/api/logs/my';
      const params = new URLSearchParams({ category, limit: isAdminView ? '150' : '100' });
      if (q.trim()) params.set('q', q.trim());
      const data = await api(`${endpoint}?${params.toString()}`);
      setAuditLogs(data.audit_logs || []);
      setUsageLogs(data.usage_logs || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [isAdminView, category, q, message]);

  useEffect(() => { load(); }, [load]);

  const usageColumns = [
    { title: '时间', dataIndex: 'created_at', width: 160 },
    ...(isAdminView ? [{ title: '用户', dataIndex: 'username', width: 110, render: (v) => v || '-' }] : []),
    { title: '模型', dataIndex: 'model', width: 180, ellipsis: true, render: (v) => <Text code>{v}</Text> },
    { title: '协议', dataIndex: 'protocol', width: 85, render: (v) => <Tag>{v}</Tag> },
    {
      title: 'Tokens (入/出/缓存)',
      width: 170,
      render: (_, r) => (
        <Text style={{ fontSize: 12 }}>
          {r.prompt_tokens || 0} / {r.completion_tokens || 0}
          {(r.cache_read_tokens || r.cache_write_tokens) ? ` (读${r.cache_read_tokens || 0}/写${r.cache_write_tokens || 0})` : ''}
        </Text>
      ),
    },
    {
      title: '销售扣费 (OD币)',
      dataIndex: 'cost_od',
      width: 130,
      render: (v) => <Text strong>{fmtOD(v)}</Text>,
    },
    ...(showSensitive ? [
      {
        title: '上游成本 (OD币)',
        dataIndex: 'upstream_cost_od',
        width: 130,
        render: (v) => <Text type="secondary">{fmtOD(v)}</Text>,
      },
      {
        title: '毛利 (OD币)',
        dataIndex: 'profit_od',
        width: 120,
        render: (v) => {
          const n = Number(v || 0);
          return <Text type={n >= 0 ? 'success' : 'danger'}>{n >= 0 ? '+' : ''}{fmtOD(n)}</Text>;
        },
      },
      { title: '上游账户', dataIndex: 'account_name', width: 120, ellipsis: true, render: (v, r) => v || (r.account_id ? `#${r.account_id}` : '-') },
    ] : []),
    {
      title: '计价来源',
      dataIndex: 'pricing_source',
      width: 105,
      render: (v) => {
        const m = SOURCE_LABELS[v] || { label: v || '最优价', color: 'default' };
        return <Tag color={m.color}>{m.label}</Tag>;
      },
    },
    {
      title: '计费模式',
      dataIndex: 'billing_mode',
      width: 95,
      render: (v) => {
        const m = MODE_LABELS[v] || { label: v || '普通计费', color: 'default' };
        return <Tag color={m.color}>{m.label}</Tag>;
      },
    },
    { title: '耗时', dataIndex: 'latency_ms', width: 85, render: (v) => `${v || 0}ms` },
    {
      title: '状态',
      dataIndex: 'status_code',
      width: 80,
      render: (v) => <Tag color={v >= 200 && v < 300 ? 'success' : 'error'}>{v}</Tag>,
    },
  ];

  const auditColumns = [
    { title: '时间', dataIndex: 'created_at', width: 160 },
    ...(isAdminView ? [{ title: '用户', dataIndex: 'username', width: 110, render: (v) => v || '-' }] : []),
    {
      title: '分类',
      dataIndex: 'category',
      width: 100,
      render: (v) => {
        const m = CATEGORY_LABELS[v] || { label: v, color: 'default' };
        return <Tag color={m.color}>{m.label}</Tag>;
      },
    },
    { title: '动作', dataIndex: 'action', width: 150, render: (v) => <Text code>{v}</Text> },
    { title: '摘要', dataIndex: 'summary', ellipsis: true },
    ...(showSensitive ? [{ title: 'IP', dataIndex: 'ip', width: 130, render: (v) => v || '-' }] : []),
  ];

  return (
    <Card
      size="small"
      title={isAdminView ? '全局日志记录（全站用户 · 含成本与毛利）' : '我的日志记录'}
    >
      <Flex wrap gap={8} style={{ marginBottom: 12 }}>
          <Input
            size="small"
            allowClear
            prefix={<SearchOutlined />}
            placeholder="搜索动作或摘要"
            aria-label="搜索动作或摘要"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            onPressEnter={load}
            style={{ width: 180 }}
          />
          <Button size="small" icon={<ReloadOutlined />} onClick={load} loading={loading}>
            刷新
          </Button>
      </Flex>
      <Flex justify="space-between" align="center" wrap="wrap" gap={12} style={{ marginBottom: 12 }}>
        <Segmented
          aria-label="日志分类"
          className="log-categories"
          size="small"
          value={category}
          onChange={(val) => {
            setCategory(val);
            if (val === 'usage') setActiveTab('usage');
            else if (val !== 'all') setActiveTab('audit');
          }}
          options={[
            { label: '全部', value: 'all' },
            { label: '调用记录', value: 'usage' },
            { label: '登录注册', value: 'auth' },
            { label: '兑换记录', value: 'redeem' },
            { label: '修改记录', value: 'mutate' },
            { label: '访问记录', value: 'access' },
          ]}
        />
      </Flex>

      <Tabs
        activeKey={activeTab}
        onChange={setActiveTab}
        items={[
          {
            key: 'usage',
            label: `API 调用记录 (${usageLogs.length})`,
            children: (
              <Table
                size="small"
                rowKey="id"
                loading={loading}
                dataSource={usageLogs}
                columns={usageColumns}
                scroll={{ x: 'max-content' }}
                pagination={{ pageSize: 20, showSizeChanger: false }}
              />
            ),
          },
          {
            key: 'audit',
            label: `操作审计日志 (${auditLogs.length})`,
            children: (
              <Table
                size="small"
                rowKey="id"
                loading={loading}
                dataSource={auditLogs}
                columns={auditColumns}
                scroll={{ x: 'max-content' }}
                pagination={{ pageSize: 20, showSizeChanger: false }}
              />
            ),
          },
        ]}
      />
    </Card>
  );
}
