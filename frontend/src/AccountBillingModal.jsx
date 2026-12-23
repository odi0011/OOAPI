import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Col, Divider, Form, InputNumber, Modal, Radio, Row,
  Space, Switch, Table, Tag, Typography, message,
} from 'antd';
import { CalculatorOutlined, SaveOutlined } from '@ant-design/icons';
import { api } from './api';
import { ModelIcon } from './Models';
import { AppIcon } from './shared';

const { Text } = Typography;

export function AccountBillingModal({ account, app, icons = {}, open, onClose }) {
  const [form] = Form.useForm();
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [preview, setPreview] = useState([]);
  const [overrides, setOverrides] = useState({});
  const imageMode = Form.useWatch('image_mode', form);
  const mode = Form.useWatch('mode', form) || 'standard';

  const load = useCallback(async () => {
    if (!account?.id || !open) return;
    setLoading(true);
    try {
      const data = await api(`/api/accounts/${account.id}/billing`);
      const cfg = data.billing || {};
      form.setFieldsValue({
        image_mode: cfg.image_mode || 'official',
        image_per_call: cfg.image_per_call ?? 0,
        mode: cfg.mode || 'standard',
        account_cost_od: cfg.account_cost_od ?? 0,
        initial_credits: cfg.initial_credits ?? 0,
        tokens_per_credit: cfg.tokens_per_credit ?? 100000,
        output_weight: cfg.output_weight ?? 3,
        cache_read_weight: cfg.cache_read_weight ?? 0.1,
        cache_write_weight: cfg.cache_write_weight ?? 1.25,
        sale_markup_pct: cfg.sale_markup_pct ?? 20,
        auto_optimal_cap_market: cfg.auto_optimal_cap_market !== false,
      });
      setOverrides(cfg.model_overrides || {});
      setPreview(data.preview || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [account?.id, open, form]);

  useEffect(() => { load(); }, [load]);

  const buildPayload = () => ({
    ...form.getFieldsValue(),
    model_overrides: overrides,
  });

  const runPreview = async (nextOverrides) => {
    if (!account?.id) return;
    setPreviewing(true);
    try {
      const payload = { ...form.getFieldsValue(), model_overrides: nextOverrides ?? overrides };
      const res = await api(`/api/accounts/${account.id}/billing/preview`, { method: 'POST', body: payload });
      setPreview(res.preview || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setPreviewing(false);
    }
  };

  const handleSave = async () => {
    if (!account?.id) return;
    setSaving(true);
    try {
      const res = await api(`/api/accounts/${account.id}/billing`, { method: 'PUT', body: buildPayload() });
      setPreview(res.preview || []);
      message.success('账户计费规则已保存');
      onClose?.();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(false);
    }
  };

  const updateModelMultiplier = (modelId, value) => {
    const next = { ...overrides };
    if (value == null || value === '' || Number(value) <= 0) {
      delete next[modelId];
    } else {
      next[modelId] = { ...(next[modelId] || {}), credit_multiplier: Number(value) };
    }
    setOverrides(next);
  };

  return (
    <Modal
      open={open}
      title={
        <span className="entity-cell">
          {app && <AppIcon app={app} size={22} />}
          <span>计费规则设置 · {account?.name || ''}</span>
        </span>
      }
      onCancel={onClose}
      width={880}
      footer={
        <Space>
          <Button icon={<CalculatorOutlined />} loading={previewing} onClick={() => runPreview()}>
            重新测算成本与最优销售价
          </Button>
          <Button onClick={onClose}>取消</Button>
          <Button type="primary" icon={<SaveOutlined />} loading={saving} onClick={handleSave}>
            保存计费规则
          </Button>
        </Space>
      }
      destroyOnHidden
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="成本价用于核算回本底线，对外 API 自动按「最优销售价」计费；成本与毛利仅超级管理员可见。"
      />

      <Form form={form} layout="vertical" disabled={loading}>
        <Form.Item label="计费模式" name="mode">
          <Radio.Group optionType="button" buttonStyle="solid">
            <Radio.Button value="standard">普通计费（按模型标准市场价）</Radio.Button>
            <Radio.Button value="cost">成本计费（按账户成本与初始积分回本）</Radio.Button>
          </Radio.Group>
        </Form.Item>

        {mode === 'cost' && (
          <>
            <Row gutter={12}>
              <Col xs={12} sm={8}>
                <Form.Item label="账户成本 (OD币)" name="account_cost_od">
                  <InputNumber min={0} step={1} style={{ width: '100%' }} />
                </Form.Item>
              </Col>
              <Col xs={12} sm={8}>
                <Form.Item label="初始积分" name="initial_credits">
                  <InputNumber min={0} step={100} style={{ width: '100%' }} />
                </Form.Item>
              </Col>
              <Col xs={24} sm={8}>
                <Form.Item label="每积分约合 Tokens" name="tokens_per_credit">
                  <InputNumber min={1} step={10000} style={{ width: '100%' }} />
                </Form.Item>
              </Col>
            </Row>
            <Row gutter={12}>
              <Col xs={8}>
                <Form.Item label="输出权重 (相对输入)" name="output_weight">
                  <InputNumber min={0} step={0.5} style={{ width: '100%' }} />
                </Form.Item>
              </Col>
              <Col xs={8}>
                <Form.Item label="缓存命中读取权重" name="cache_read_weight">
                  <InputNumber min={0} step={0.05} style={{ width: '100%' }} />
                </Form.Item>
              </Col>
              <Col xs={8}>
                <Form.Item label="缓存写入权重" name="cache_write_weight">
                  <InputNumber min={0} step={0.05} style={{ width: '100%' }} />
                </Form.Item>
              </Col>
            </Row>
          </>
        )}

        <Row gutter={12} align="middle">
          <Col xs={12} sm={8}>
            <Form.Item label="销售目标加价率 (%)" name="sale_markup_pct">
              <InputNumber min={0} max={500} step={5} style={{ width: '100%' }} />
            </Form.Item>
          </Col>
          <Col xs={12} sm={16}>
            <Form.Item
              label="自动贴合市场价竞争上限（保持 ≥5% 安全毛利且低于市场价）"
              name="auto_optimal_cap_market"
              valuePropName="checked"
            >
              <Switch />
            </Form.Item>
          </Col>
        </Row>
        {account?.app === 'openai' && <Row gutter={16}>
          <Col xs={24} sm={12}><Form.Item label="生图计费" name="image_mode">
            <Radio.Group optionType="button" buttonStyle="solid" options={[
              {label:'按官价',value:'official'}, {label:'按成功次数',value:'per_call'}]} />
          </Form.Item></Col>
          {imageMode === 'per_call' && <Col xs={24} sm={12}>
            <Form.Item name="image_per_call" label="单次价格（OD币）">
              <InputNumber min={0.000001} precision={6} style={{width:'100%'}} />
            </Form.Item></Col>}
        </Row>}
      </Form>

      <Divider orientation="left" plain style={{ margin: '8px 0 12px' }}>
        模型级回本成本与最优销售价预览（OD币 / 1M Tokens）
      </Divider>

      <Table
        size="small"
        rowKey="model_id"
        loading={loading || previewing}
        dataSource={preview}
        scroll={{ x: 'max-content', y: 260 }}
        pagination={false}
        columns={[
          {
            title: '模型',
            dataIndex: 'name',
            width: 210,
            ellipsis: true,
            render: (v, r) => (
              <span className="entity-cell">
                <ModelIcon app={app || { id: account?.app || 'gateway', icon: '/static/icons/odai-logo.png' }} model={{ id: r.model_id, name: v || r.model_id }} icons={icons} size={18} />
                <Text code>{v || r.model_id}</Text>
              </span>
            ),
          },
          ...(mode === 'cost' ? [{
            title: '积分倍率',
            width: 110,
            render: (_, r) => (
              <InputNumber
                size="small"
                min={0.01}
                step={0.25}
                value={overrides[r.model_id]?.credit_multiplier ?? r.credit_multiplier}
                onChange={(val) => updateModelMultiplier(r.model_id, val)}
                style={{ width: 88 }}
              />
            ),
          }] : []),
          {
            title: '回本成本 (入 / 出 / 缓读 / 缓写)',
            width: 240,
            render: (_, r) => (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {r.cost?.input_per_m} / {r.cost?.output_per_m} / {r.cost?.cache_read_per_m} / {r.cost?.cache_write_per_m}
              </Text>
            ),
          },
          {
            title: '最优销售价 (入 / 出 / 缓读 / 缓写)',
            width: 240,
            render: (_, r) => (
              <Text strong style={{ fontSize: 12 }}>
                {r.sale?.input_per_m} / {r.sale?.output_per_m} / {r.sale?.cache_read_per_m} / {r.sale?.cache_write_per_m}
              </Text>
            ),
          },
          {
            title: '毛利率',
            dataIndex: 'margin_pct',
            width: 85,
            render: (v) => <Tag color={Number(v) >= 5 ? 'green' : 'orange'}>{Number(v || 0).toFixed(1)}%</Tag>,
          },
        ]}
      />
    </Modal>
  );
}
