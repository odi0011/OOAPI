import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Card, Col, Form, Input, Row, Space, Statistic, Table, Tag, Typography, message,
} from 'antd';
import { GiftOutlined, ReloadOutlined } from '@ant-design/icons';
import { api } from './api';

const { Text } = Typography;

export function RedeemPage({ onBalanceChanged }) {
  const [balance, setBalance] = useState(0);
  const [logs, setLogs] = useState([]);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [lastResult, setLastResult] = useState(null);
  const [form] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api('/api/redeem/my-logs');
      setBalance(Number(data.balance_od || 0));
      setLogs(data.logs || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const handleRedeem = async (values) => {
    const code = (values.code || '').trim();
    if (!code) return;
    setSubmitting(true);
    setLastResult(null);
    try {
      const res = await api('/api/redeem', { method: 'POST', body: { code } });
      setLastResult(res);
      setBalance(Number(res.balance_after || 0));
      form.resetFields();
      message.success(`兑换成功！获得 ${res.amount_od} OD币`);
      onBalanceChanged?.(res.balance_after);
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Row gutter={[16, 16]}>
        <Col xs={24} md={8}>
          <Card size="small">
            <Statistic title="当前 OD币余额" value={balance} precision={4} suffix="OD币" />
          </Card>
        </Col>
        <Col xs={24} md={16}>
          <Card size="small" title={<Space><GiftOutlined /><span>使用兑换码充值 OD币</span></Space>}>
            <Form form={form} layout="inline" onFinish={handleRedeem} style={{ width: '100%', gap: 8 }}>
              <Form.Item
                name="code"
                rules={[{ required: true, message: '请输入兑换码' }]}
                style={{ flex: 1, minWidth: 220 }}
              >
                <Input placeholder="例如：OD-XXXX-XXXX-XXXX" allowClear />
              </Form.Item>
              <Form.Item>
                <Button type="primary" htmlType="submit" icon={<GiftOutlined />} loading={submitting}>
                  立即兑换
                </Button>
              </Form.Item>
            </Form>
            {lastResult && (
              <Alert
                type="success"
                showIcon
                style={{ marginTop: 12 }}
                message={`兑换码 ${lastResult.code} 兑换成功：+${lastResult.amount_od} OD币，当前余额 ${Number(lastResult.balance_after).toFixed(4)} OD币`}
              />
            )}
          </Card>
        </Col>
      </Row>

      <Card
        size="small"
        title="我的兑换记录"
        extra={<Button size="small" icon={<ReloadOutlined />} onClick={load} loading={loading}>刷新</Button>}
      >
        <Table
          size="small"
          rowKey="id"
          loading={loading}
          dataSource={logs}
          pagination={{ pageSize: 15, showSizeChanger: false }}
          columns={[
            { title: '时间', dataIndex: 'created_at', width: 170 },
            { title: '兑换码', dataIndex: 'code', render: (v) => <Text code copyable>{v}</Text> },
            { title: '面额', dataIndex: 'amount_od', render: (v) => <Tag color="gold">+{Number(v).toFixed(4)} OD币</Tag> },
            { title: '兑换前余额', dataIndex: 'balance_before', render: (v) => Number(v || 0).toFixed(4) },
            { title: '兑换后余额', dataIndex: 'balance_after', render: (v) => <Text strong>{Number(v || 0).toFixed(4)}</Text> },
          ]}
        />
      </Card>
    </Space>
  );
}
