import { useCallback, useEffect, useState } from 'react';
import {
  App, Button, Card, Col, Flex, Form, Input, InputNumber, Modal, Popconfirm, Row, Select, Space,
  Switch, Table, Tabs, Tag, Typography,
} from 'antd';
import { DeleteOutlined, PlusOutlined, ReloadOutlined, StopOutlined } from '@ant-design/icons';
import { api } from './api';
import LoadingIcon from './LoadingIcon';
import { fmtOD } from './shared';
import {
  dateTimeError, redeemAmountError, redeemCountError, redeemCustomCodeError,
  redeemMaxUsesError, redeemPrefixError,
} from './formValidation.mjs';

const { Text } = Typography;
const validationRule = (check) => ({
  validator: (_, value) => {
    const error = check(value);
    return error ? Promise.reject(new Error(error)) : Promise.resolve();
  },
});

export function AdminRedeemPage() {
  const { message, modal } = App.useApp();
  const [codes, setCodes] = useState([]);
  const [logs, setLogs] = useState([]);
  const [batches, setBatches] = useState([]);
  const [batchFilter, setBatchFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [selectedIds, setSelectedIds] = useState([]);
  const [loading, setLoading] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [form] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const params = new URLSearchParams();
      if (batchFilter) params.set('batch_label', batchFilter);
      if (statusFilter) params.set('status', statusFilter);
      const query = params.toString();
      const data = await api(`/api/admin/redeem-codes${query ? `?${query}` : ''}`);
      setCodes(data.codes || []);
      setLogs(data.logs || []);
      setBatches(data.batches || []);
      setSelectedIds([]);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [batchFilter, statusFilter, message]);

  useEffect(() => { load(); }, [load]);

  const handleCreate = async (values) => {
    setCreating(true);
    try {
      const res = await api('/api/admin/redeem-codes', { method: 'POST', body: values });
      message.success(`已生成 ${(res.codes || []).length} 个兑换码`);
      setCreateOpen(false);
      form.resetFields();
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setCreating(false);
    }
  };

  const toggleEnabled = async (record, enabled) => {
    try {
      await api(`/api/admin/redeem-codes/${record.id}`, { method: 'PATCH', body: { enabled } });
      message.success(enabled ? '已启用兑换码' : '已停用兑换码');
      load();
    } catch (err) {
      message.error(err.message);
    }
  };

  const handleDelete = async (id) => {
    try {
      await api(`/api/admin/redeem-codes/${id}`, { method: 'DELETE' });
      message.success('已删除');
      load();
    } catch (err) {
      message.error(err.message);
    }
  };

  const runBatch = async (action) => {
    try {
      const res = await api('/api/admin/redeem-codes/batch-action', {
        method: 'POST',
        body: { ids: selectedIds, action },
      });
      const results = res.results || [];
      const failed = results.filter((item) => !item.ok);
      const label = action === 'delete' ? '删除' : '禁用';
      if (failed.length) {
        message.warning(`批量${label}完成：成功 ${results.length - failed.length} 项，失败 ${failed.length} 项`);
      } else {
        message.success(`已批量${label} ${results.length} 个兑换码`);
      }
      load();
      return res;
    } catch (err) {
      message.error(err.message);
      throw err;
    }
  };

  const confirmBatch = (action) => {
    if (!selectedIds.length) return;
    const label = action === 'delete' ? '删除' : '禁用';
    modal.confirm({
      title: `确认批量${label} ${selectedIds.length} 个兑换码？`,
      content: action === 'delete'
        ? '仅未使用的兑换码会被删除，已使用的兑换码将逐项返回失败。'
        : '已使用的兑换码不可禁用，将逐项返回失败。',
      okText: `确认${label}`,
      cancelText: '取消',
      okButtonProps: action === 'delete' ? { danger: true } : undefined,
      onOk: () => runBatch(action),
    });
  };

  return (
    <Card
      size="small"
      title="兑换码管理（超管）"
      extra={
        <Space>
          <Button size="small" type="primary" icon={<PlusOutlined aria-hidden />} onClick={() => setCreateOpen(true)}>
            生成兑换码
          </Button>
          <Button size="small" icon={<ReloadOutlined aria-hidden />} onClick={load} loading={loading}>
            刷新
          </Button>
        </Space>
      }
    >
      <Tabs
        items={[
          {
            key: 'codes',
            label: `兑换码列表 (${codes.length})`,
            children: (
              <Flex vertical gap={10}>
                <Flex gap={8} wrap align="center">
                  <Select
                    size="small"
                    aria-label="按批次筛选"
                    style={{ minWidth: 160 }}
                    value={batchFilter || '__all__'}
                    onChange={(value) => setBatchFilter(value === '__all__' ? '' : value)}
                    options={[
                      { value: '__all__', label: '全部批次' },
                      ...batches.filter((item) => item.batch_label).map((item) => ({
                        value: item.batch_label,
                        label: `${item.batch_label} (${item.total})`,
                      })),
                    ]}
                  />
                  <Select
                    size="small"
                    aria-label="按状态筛选"
                    style={{ width: 130 }}
                    value={statusFilter || 'all'}
                    onChange={setStatusFilter}
                    options={[
                      { value: 'all', label: '全部状态' },
                      { value: 'unused', label: '未使用' },
                      { value: 'used', label: '已使用' },
                      { value: 'expired', label: '已过期' },
                      { value: 'disabled', label: '已停用' },
                    ]}
                  />
                  <Button
                    size="small"
                    danger
                    icon={<StopOutlined aria-hidden />}
                    disabled={!selectedIds.length}
                    onClick={() => confirmBatch('disable')}
                  >
                    批量禁用
                  </Button>
                  <Button
                    size="small"
                    danger
                    type="primary"
                    icon={<DeleteOutlined aria-hidden />}
                    disabled={!selectedIds.length}
                    onClick={() => confirmBatch('delete')}
                  >
                    批量删除
                  </Button>
                </Flex>
                {batches.some((item) => item.batch_label) && (
                  <Flex wrap gap={6}>
                    {batches.filter((item) => item.batch_label).map((item) => (
                      <Tag key={item.batch_label}>
                        {item.batch_label} · 总 {item.total} / 已用 {item.used} / 未用 {item.unused} / 过期 {item.expired} / 面额 {fmtOD(item.total_amount_od)}
                      </Tag>
                    ))}
                  </Flex>
                )}
                <Table
                  size="small"
                  rowKey="id"
                  loading={loading}
                  dataSource={codes}
                  rowSelection={{
                    selectedRowKeys: selectedIds,
                    onChange: (keys) => setSelectedIds(keys),
                  }}
                  scroll={{ x: 'max-content' }}
                  pagination={{ pageSize: 15, showSizeChanger: false }}
                  columns={[
                    { title: '兑换码', dataIndex: 'code', render: (v) => <Text code copyable>{v}</Text> },
                    { title: '批次', dataIndex: 'batch_label', render: (v) => v || '未分组' },
                    { title: '面额 (OD币)', dataIndex: 'amount_od', render: (v) => <Tag color="gold">{fmtOD(v)}</Tag> },
                    {
                      title: '使用进度',
                      render: (_, r) => (
                        <Tag color={r.used_count >= r.max_uses ? 'default' : 'green'}>
                          {r.used_count} / {r.max_uses}
                        </Tag>
                      ),
                    },
                    {
                      title: '启用',
                      dataIndex: 'enabled',
                      render: (v, r) => <Switch aria-label={`启用兑换码 ${r.id}`} size="small" checked={Boolean(v)} onChange={(checked) => toggleEnabled(r, checked)} />,
                    },
                    { title: '过期时间', dataIndex: 'expires_at', render: (v) => v || '永不过期' },
                    { title: '备注', dataIndex: 'note', ellipsis: true, render: (v) => v || '-' },
                    { title: '创建时间', dataIndex: 'created_at', width: 160 },
                    {
                      title: '操作',
                      width: 80,
                      render: (_, r) => (
                        <Popconfirm title="确认删除该兑换码？" onConfirm={() => handleDelete(r.id)}>
                          <Button size="small" danger type="text" aria-label={`删除兑换码 ${r.id}`} icon={<DeleteOutlined aria-hidden />} />
                        </Popconfirm>
                      ),
                    },
                  ]}
                />
              </Flex>
            ),
          },
          {
            key: 'logs',
            label: `全站兑换记录 (${logs.length})`,
            children: (
              <Table
                size="small"
                rowKey="id"
                loading={loading}
                dataSource={logs}
                scroll={{ x: 'max-content' }}
                pagination={{ pageSize: 20, showSizeChanger: false }}
                columns={[
                  { title: '时间', dataIndex: 'created_at', width: 165 },
                  {
                    title: '用户',
                    dataIndex: 'username',
                    width: 145,
                    render: (v, r) => (
                      <span className="entity-cell">
                        <LoadingIcon className="facet-avatar" src={r.avatar} fallback={v || '—'} size={20} />
                        <span className="entity-text">{v || '—'}</span>
                      </span>
                    ),
                  },
                  { title: '名称', dataIndex: 'code_name', render: v=>v || '—' },
                  { title: '兑换码', dataIndex: 'code', render: (v) => <Text code>{v}</Text> },
                  { title: '面额', dataIndex: 'amount_od', render: (v) => <Tag color="gold">+{fmtOD(v)}</Tag> },
                  { title: '兑换前', dataIndex: 'balance_before', render: fmtOD },
                  { title: '兑换后', dataIndex: 'balance_after', render: (v) => <Text strong>{fmtOD(v)}</Text> },
                  { title: 'IP', dataIndex: 'ip', render: (v) => v || '-' },
                ]}
              />
            ),
          },
        ]}
      />

      <Modal
        open={createOpen}
        title="生成 OD币兑换码"
        onCancel={() => setCreateOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={creating}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" onFinish={handleCreate} clearOnDestroy
          initialValues={{ amount_od: 10, max_uses: 1, count: 1, prefix: 'OD' }}>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item label="单次面额 (OD币)" name="amount_od" rules={[validationRule(redeemAmountError)]}>
                <InputNumber min={0.000001} max={10000000} precision={6} step={1} style={{ width: '100%' }} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="生成张数 (1–100)" name="count" rules={[validationRule(redeemCountError)]}>
                <InputNumber min={1} max={100} precision={0} style={{ width: '100%' }} />
              </Form.Item>
            </Col>
          </Row>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item label="每码最大使用次数" name="max_uses" rules={[validationRule(redeemMaxUsesError)]}>
                <InputNumber min={1} max={100000} precision={0} style={{ width: '100%' }} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="自定义前缀（批量）" name="prefix">
                <Input placeholder="OD" maxLength={8} />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item label="自定义完整兑换码（仅生成 1 张时有效，留空自动随机）" name="code" dependencies={['count']}
            rules={[validationRule((value) => redeemCustomCodeError(value, form.getFieldValue('count')))]}>
            <Input placeholder="留空自动生成" maxLength={48} />
          </Form.Item>
          <Form.Item label="批次名（可选）" name="batch_label">
            <Input placeholder="例如 双十二活动 / 渠道A" maxLength={80} />
          </Form.Item>
          <Form.Item label="过期时间（留空永不过期，格式 YYYY-MM-DD HH:MM:SS）" name="expires_at"
            rules={[validationRule((value) => dateTimeError(value, '过期时间'))]}>
            <Input placeholder="例如 2027-01-01 00:00:00" />
          </Form.Item>
          <Form.Item label="备注" name="note">
            <Input placeholder="用途说明" maxLength={120} />
          </Form.Item>
        </Form>
      </Modal>
    </Card>
  );
}
