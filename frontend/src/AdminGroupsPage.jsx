import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Card, Col, InputNumber, Modal, Popconfirm, Row, Select,
  Space, Table, Tabs, Tag, Typography, message,
} from 'antd';
import { CalculatorOutlined, DeleteOutlined, DollarOutlined, ReloadOutlined, SaveOutlined } from '@ant-design/icons';
import { api } from './api';
import { GatewaySettings, GroupSettings, PricingSettings } from './GatewayAdmin';

const { Text } = Typography;

function UnifiedPricingPanel() {
  const [groups, setGroups] = useState([]);
  const [groupId, setGroupId] = useState(null);
  const [models, setModels] = useState([]);
  const [loading, setLoading] = useState(false);

  const [editModel, setEditModel] = useState(null);
  const [markupPct, setMarkupPct] = useState(20);
  const [draft, setDraft] = useState(null);
  const [calculating, setCalculating] = useState(false);
  const [saving, setSaving] = useState(false);

  const loadGroups = useCallback(async () => {
    try {
      const res = await api('/api/groups');
      const list = res.groups || [];
      setGroups(list);
      if (list.length > 0 && !groupId) setGroupId(list[0].id);
    } catch (err) {
      message.error(err.message);
    }
  }, [groupId]);

  const loadModels = useCallback(async (gid) => {
    if (!gid) return;
    setLoading(true);
    try {
      const res = await api(`/api/groups/${gid}/model-pricing`);
      setModels(res.models || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { loadGroups(); }, [loadGroups]);
  useEffect(() => { if (groupId) loadModels(groupId); }, [groupId, loadModels]);

  const openUnifiedModal = async (record) => {
    setEditModel(record);
    setMarkupPct(20);
    setCalculating(true);
    try {
      const calc = await api(`/api/admin/groups/${groupId}/unified-price/preview`, {
        method: 'POST',
        body: { model_id: record.model_id, target_markup_pct: 20 },
      });
      setDraft({
        sale_input_per_m: record.unified ? record.effective_sale?.input_per_m : calc.sale_input_per_m,
        sale_output_per_m: record.unified ? record.effective_sale?.output_per_m : calc.sale_output_per_m,
        sale_cache_read_per_m: record.unified ? record.effective_sale?.cache_read_per_m : calc.sale_cache_read_per_m,
        sale_cache_write_per_m: record.unified ? record.effective_sale?.cache_write_per_m : calc.sale_cache_write_per_m,
        weighted_cost: calc.weighted_cost,
        max_cost: calc.max_cost,
      });
    } catch (err) {
      message.error(err.message);
      setDraft(null);
    } finally {
      setCalculating(false);
    }
  };

  const recalcOptimal = async () => {
    if (!editModel || !groupId) return;
    setCalculating(true);
    try {
      const calc = await api(`/api/admin/groups/${groupId}/unified-price/preview`, {
        method: 'POST',
        body: { model_id: editModel.model_id, target_markup_pct: markupPct },
      });
      setDraft({
        sale_input_per_m: calc.sale_input_per_m,
        sale_output_per_m: calc.sale_output_per_m,
        sale_cache_read_per_m: calc.sale_cache_read_per_m,
        sale_cache_write_per_m: calc.sale_cache_write_per_m,
        weighted_cost: calc.weighted_cost,
        max_cost: calc.max_cost,
      });
    } catch (err) {
      message.error(err.message);
    } finally {
      setCalculating(false);
    }
  };

  const saveUnified = async () => {
    if (!editModel || !groupId || !draft) return;
    setSaving(true);
    try {
      await api(`/api/admin/groups/${groupId}/unified-price/${encodeURIComponent(editModel.model_id)}`, {
        method: 'PUT',
        body: { ...draft, enabled: true, auto_computed: false },
      });
      message.success(`已开启 ${editModel.model_id} 的分组统一计价`);
      setEditModel(null);
      loadModels(groupId);
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(false);
    }
  };

  const removeUnified = async (modelId) => {
    try {
      await api(`/api/admin/groups/${groupId}/unified-price/${encodeURIComponent(modelId)}`, { method: 'DELETE' });
      message.success('已取消统一计价，恢复多账户多价自选');
      loadModels(groupId);
    } catch (err) {
      message.error(err.message);
    }
  };

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message="开启分组统一计价后，用户只看到一个统一价格且不能选择其他价；后台调度器会自动在成员账户间优先选用真实成本最低且健康的账户，保障毛利最大化。"
      />
      <Space wrap>
        <span>选择分组：</span>
        <Select
          style={{ width: 240 }}
          value={groupId}
          onChange={setGroupId}
          options={groups.map((g) => ({ value: g.id, label: `${g.name} (${(g.members || []).length} 账户)` }))}
        />
        <Button size="small" icon={<ReloadOutlined />} onClick={() => loadModels(groupId)} loading={loading}>
          刷新模型计价
        </Button>
      </Space>

      <Table
        size="small"
        rowKey="model_id"
        loading={loading}
        dataSource={models}
        scroll={{ x: 'max-content' }}
        pagination={{ pageSize: 15, showSizeChanger: false }}
        columns={[
          { title: '模型', dataIndex: 'name', width: 180, render: (v, r) => <Text code>{v || r.model_id}</Text> },
          {
            title: '计价状态',
            width: 120,
            render: (_, r) => r.unified ? <Tag color="gold">已统一计价</Tag> : <Tag color="green">多价自选 ({(r.options || []).length}档)</Tag>,
          },
          {
            title: '对外生效销售价 (入/出/缓读/缓写)',
            width: 260,
            render: (_, r) => {
              const s = r.effective_sale || {};
              return <Text strong style={{ fontSize: 12 }}>{s.input_per_m} / {s.output_per_m} / {s.cache_read_per_m} / {s.cache_write_per_m}</Text>;
            },
          },
          {
            title: '操作',
            width: 200,
            render: (_, r) => (
              <Space size={4}>
                <Button size="small" type="primary" ghost icon={<DollarOutlined />} onClick={() => openUnifiedModal(r)}>
                  {r.unified ? '调整统一价' : '设为统一价'}
                </Button>
                {r.unified && (
                  <Popconfirm title="取消该模型统一计价？" onConfirm={() => removeUnified(r.model_id)}>
                    <Button size="small" danger type="text" icon={<DeleteOutlined />} />
                  </Popconfirm>
                )}
              </Space>
            ),
          },
        ]}
      />

      <Modal
        open={Boolean(editModel)}
        title={`分组统一计价 · ${editModel?.model_id || ''}`}
        onCancel={() => setEditModel(null)}
        footer={
          <Space>
            <Button icon={<CalculatorOutlined />} loading={calculating} onClick={recalcOptimal}>
              一键测算最优统一价
            </Button>
            <Button onClick={() => setEditModel(null)}>取消</Button>
            <Button type="primary" icon={<SaveOutlined />} loading={saving} onClick={saveUnified}>
              保存并启用统一计价
            </Button>
          </Space>
        }
        destroyOnHidden
      >
        {draft && (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <Alert
              type="warning"
              showIcon
              message={`回本参考（成员最高成本）：入 ${draft.max_cost?.input_per_m} / 出 ${draft.max_cost?.output_per_m}；加权成本：入 ${draft.weighted_cost?.input_per_m} / 出 ${draft.weighted_cost?.output_per_m}`}
            />
            <Space>
              <span>目标加价率 (%)：</span>
              <InputNumber min={5} max={500} step={5} value={markupPct} onChange={(v) => setMarkupPct(Number(v || 20))} />
            </Space>
            <Row gutter={[12, 12]}>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 输入 (OD币/1M)</Text>
                <InputNumber min={0} step={0.1} style={{ width: '100%' }} value={draft.sale_input_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_input_per_m: Number(v || 0) })} />
              </Col>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 输出 (OD币/1M)</Text>
                <InputNumber min={0} step={0.1} style={{ width: '100%' }} value={draft.sale_output_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_output_per_m: Number(v || 0) })} />
              </Col>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 缓存读 (OD币/1M)</Text>
                <InputNumber min={0} step={0.05} style={{ width: '100%' }} value={draft.sale_cache_read_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_cache_read_per_m: Number(v || 0) })} />
              </Col>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 缓存写 (OD币/1M)</Text>
                <InputNumber min={0} step={0.05} style={{ width: '100%' }} value={draft.sale_cache_write_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_cache_write_per_m: Number(v || 0) })} />
              </Col>
            </Row>
          </Space>
        )}
      </Modal>
    </Space>
  );
}

export function AdminGroupsPage({ accounts = [] }) {
  return (
    <Card size="small" title="分组与定价管理（超管）">
      <Tabs
        items={[
          { key: 'groups', label: '账户分组与权限', children: <GroupSettings accounts={accounts} /> },
          { key: 'unified', label: '分组模型统一计价', children: <UnifiedPricingPanel /> },
          { key: 'pricing', label: '官方标准定价库', children: <PricingSettings /> },
          { key: 'gateway', label: '统一网关配置', children: <GatewaySettings /> },
        ]}
      />
    </Card>
  );
}
