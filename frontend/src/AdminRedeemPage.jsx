import { useCallback, useEffect, useState } from 'react';
import {
  App, Button, Card, Col, Form, Input, InputNumber, Modal, Popconfirm, Row, Space,
  Switch, Table, Tabs, Tag, Typography,
} from 'antd';
import { DeleteOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons';
import { api } from './api';
import LoadingIcon from './LoadingIcon';
import { fmtOD } from './shared';

const { Text } = Typography;

export function AdminRedeemPage() {
  const { message } = App.useApp();
  const [codes, setCodes] = useState([]);
  const [logs, setLogs] = useState([]);
  const [loading, setLoading] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [form] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api('/api/admin/redeem-codes');
      setCodes(data.codes || []);
      setLogs(data.logs || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [message]);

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
              <Table
                size="small"
                rowKey="id"
                loading={loading}
                dataSource={codes}
                scroll={{ x: 'max-content' }}
                pagination={{ pageSize: 15, showSizeChanger: false }}
                columns={[
                  { title: '兑换码', dataIndex: 'code', render: (v) => <Text code copyable>{v}</Text> },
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
              <Form.Item label="单次面额 (OD币)" name="amount_od" rules={[{ required: true }]}>
                <InputNumber min={0.000001} max={10000000} precision={6} step={1} style={{ width: '100%' }} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="生成张数 (1–100)" name="count" rules={[{ required: true }]}>
                <InputNumber min={1} max={100} precision={0} style={{ width: '100%' }} />
              </Form.Item>
            </Col>
          </Row>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item label="每码最大使用次数" name="max_uses" rules={[{ required: true }]}>
                <InputNumber min={1} max={100000} precision={0} style={{ width: '100%' }} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="自定义前缀（批量）" name="prefix">
                <Input placeholder="OD" maxLength={8} />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item label="自定义完整兑换码（仅生成 1 张时有效，留空自动随机）" name="code"
            rules={[{ pattern: /^[a-zA-Z0-9_-]{12,48}$/, message: '请输入 12–48 位字母、数字、横线或下划线' }]}>
            <Input placeholder="留空自动生成" maxLength={48} />
          </Form.Item>
          <Form.Item label="过期时间（留空永不过期，格式 YYYY-MM-DD HH:MM:SS）" name="expires_at">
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
