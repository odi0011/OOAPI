import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert, App, Button, Card, Col, Form, Grid, InputNumber, Modal, Popconfirm, Row, Select,
  Space, Spin, Table, Tabs, Tag, Typography,
} from 'antd';
import { CalculatorOutlined, DeleteOutlined, DollarOutlined, ReloadOutlined, SaveOutlined } from '@ant-design/icons';
import { api } from './api';
import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import { GatewaySettings, GroupSettings, PricingSettings } from './GatewayAdmin';

const { Text } = Typography;

function UnifiedPricingPanel({ accounts = [], apps = [], icons = {} }) {
  const { message } = App.useApp();
  const byApp = new Map(apps.map((app) => [app.id, app]));
  const byAccount = new Map(accounts.map((a) => [a.id, byApp.get(a.app)]));
  const groupAppsFor = (g) => (g.members || []).map((m) => byAccount.get(m.account_id) || byApp.get(m.app)).filter(Boolean);
  const defaultApp = { id: 'gateway', icon: '/static/icons/odai-logo.png' };
  const previewId = useRef(0);
  const catalogId = useRef(0);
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
      const list = (res.groups || []).filter((g) => g.enabled);
      setGroups(list);
      setGroupId((id) => list.some((g) => g.id === id) ? id : list[0]?.id);
    } catch (err) {
      message.error(err.message);
    }
  }, [message]);

  const loadModels = useCallback(async (gid) => {
    if (!gid) return;
    const id = ++catalogId.current;
    setLoading(true);
    try {
      const res = await api(`/api/groups/${gid}/model-pricing`);
      if (id === catalogId.current) setModels(res.models || []);
    } catch (err) {
      if (id === catalogId.current) message.error(err.message);
    } finally {
      if (id === catalogId.current) setLoading(false);
    }
  }, [message]);

  useEffect(() => { loadGroups(); }, [loadGroups]);
  useEffect(() => { setModels([]); loadModels(groupId); }, [groupId, loadModels]);

  const previewPrice = async (record, markup, keepCurrent = false) => {
    const requestId = ++previewId.current;
    setCalculating(true);
    try {
      const calc = await api(`/api/admin/groups/${groupId}/unified-price/preview`, {
        method: 'POST',
        body: { model_id: record.model_id, target_markup_pct: markup },
      });
      if (requestId !== previewId.current) return;
      const current = keepCurrent && record.unified ? record.effective_sale : null;
      setDraft({
        sale_input_per_m: current?.input_per_m ?? calc.sale_input_per_m,
        sale_output_per_m: current?.output_per_m ?? calc.sale_output_per_m,
        sale_cache_read_per_m: current?.cache_read_per_m ?? calc.sale_cache_read_per_m,
        sale_cache_write_per_m: current?.cache_write_per_m ?? calc.sale_cache_write_per_m,
        weighted_cost: calc.weighted_cost,
        max_cost: calc.max_cost,
      });
    } catch (err) {
      if (requestId === previewId.current) message.error(err.message);
    } finally {
      if (requestId === previewId.current) setCalculating(false);
    }
  };

  const openUnifiedModal = (record) => {
    setEditModel(record);
    setDraft(null);
    setMarkupPct(20);
    previewPrice(record, 20, true);
  };

  const saveUnified = async () => {
    if (!editModel || !groupId || !draft || calculating || saving) return;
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
          aria-label="选择分组"
          style={{ width: 'min(280px, 70vw)' }}
          value={groupId}
          onChange={setGroupId}
          showSearch
          optionFilterProp="keywords"
          options={groups.map((g) => ({
            value: g.id,
            keywords: g.name,
            label: (
              <span className="entity-opt">
                <GroupIcon apps={groupAppsFor(g)} size={20} />
                <span>{g.name}</span>
                <Text type="secondary" style={{ fontSize: 11.5, flex: 'none' }}>({(g.members || []).length} 账户)</Text>
              </span>
            ),
          }))}
        />
        <Button size="small" disabled={!groupId} icon={<ReloadOutlined aria-hidden />} onClick={() => loadModels(groupId)} loading={loading}>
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
          {
            title: '模型',
            dataIndex: 'name',
            width: 210,
            render: (v, r) => {
              const app = byApp.get(r.icon_app) || defaultApp;
              return (
                <span className="entity-cell">
                  <ModelIcon app={app} model={{ id: r.model_id, name: v || r.model_id }} icons={icons} size={18} />
                  <Text code>{v || r.model_id}</Text>
                </span>
              );
            },
          },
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
                    <Button size="small" danger type="text" aria-label={`取消 ${r.model_id} 统一计价`} icon={<DeleteOutlined aria-hidden />} />
                  </Popconfirm>
                )}
              </Space>
            ),
          },
        ]}
      />

      <Modal
        open={Boolean(editModel)}
        title={
          <span className="entity-cell">
            {editModel && <ModelIcon app={byApp.get(editModel.icon_app) || defaultApp} model={{ id: editModel.model_id, name: editModel.name || editModel.model_id }} icons={icons} size={20} />}
            <span>分组统一计价 · {editModel?.model_id || ''}</span>
          </span>
        }
        onCancel={() => setEditModel(null)}
        footer={
          <Space wrap>
            <Button icon={<CalculatorOutlined />} disabled={saving} loading={calculating} onClick={() => previewPrice(editModel, markupPct)}>
              一键测算最优统一价
            </Button>
            <Button onClick={() => setEditModel(null)}>取消</Button>
            <Button type="primary" icon={<SaveOutlined />} disabled={calculating || !draft} loading={saving} onClick={saveUnified}>
              保存并启用统一计价
            </Button>
          </Space>
        }
        destroyOnHidden
      >
        {!draft && (calculating ? <Spin /> : <Alert type="warning" message="预览暂不可用，请重新测算" />)}
        {draft && (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <Alert
              type="warning"
              showIcon
              message={`成员最高成本　输入 ${draft.max_cost?.input_per_m ?? '—'} / 输出 ${draft.max_cost?.output_per_m ?? '—'}`}
              description={`加权成本　输入 ${draft.weighted_cost?.input_per_m ?? '—'} / 输出 ${draft.weighted_cost?.output_per_m ?? '—'} OD币/1M`}
            />
            <Space>
              <span>目标加价率 (%)：</span>
              <InputNumber aria-label="目标加价率 (%)" min={5} max={500} step={5} value={markupPct} onChange={(v) => setMarkupPct(Number(v || 20))} />
            </Space>
            <Row gutter={[12, 12]}>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 输入 (OD币/1M)</Text>
                <InputNumber aria-label="统一销售价 · 输入" min={0} step={0.1} style={{ width: '100%' }} value={draft.sale_input_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_input_per_m: Number(v || 0) })} />
              </Col>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 输出 (OD币/1M)</Text>
                <InputNumber aria-label="统一销售价 · 输出" min={0} step={0.1} style={{ width: '100%' }} value={draft.sale_output_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_output_per_m: Number(v || 0) })} />
              </Col>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 缓存读 (OD币/1M)</Text>
                <InputNumber aria-label="统一销售价 · 缓存读" min={0} step={0.05} style={{ width: '100%' }} value={draft.sale_cache_read_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_cache_read_per_m: Number(v || 0) })} />
              </Col>
              <Col span={12}>
                <Text type="secondary">统一销售价 · 缓存写 (OD币/1M)</Text>
                <InputNumber aria-label="统一销售价 · 缓存写" min={0} step={0.05} style={{ width: '100%' }} value={draft.sale_cache_write_per_m}
                  onChange={(v) => setDraft({ ...draft, sale_cache_write_per_m: Number(v || 0) })} />
              </Col>
            </Row>
          </Space>
        )}
      </Modal>
    </Space>
  );
}

export function AdminGroupsPage({ accounts = [], apps, catalogs, icons, gateway, onSaved }) {
  const { message } = App.useApp();
  const { md } = Grid.useBreakpoint();
  const [tab, setTab] = useState('groups');
  const [saving, setSaving] = useState(false);
  async function saveGateway(values) {
    setSaving(true);
    try {
      await api('/api/settings', { method: 'PUT', body: { gateway: values.gateway } });
      message.success('网关配置已保存');
      await onSaved?.();
    } catch (err) { message.error(err.message); }
    finally { setSaving(false); }
  }
  const sections = [
    { key: 'groups', label: '账户分组与权限', children: <GroupSettings {...{accounts, apps, catalogs, icons}} /> },
    { key: 'unified', label: '分组模型统一计价', destroyOnHidden: true, children: <UnifiedPricingPanel {...{accounts, apps, icons}} /> },
    { key: 'pricing', label: '官方标准定价库', children: <PricingSettings apps={apps} icons={icons} /> },
    { key: 'gateway', label: '统一网关配置', children: gateway ? (
      <Form layout="vertical" initialValues={{ gateway }} onFinish={saveGateway} disabled={saving}>
        <GatewaySettings />
        <Button type="primary" htmlType="submit" loading={saving}>保存网关配置</Button>
      </Form>
    ) : <Spin /> },
  ];
  return (
    <Card size="small" title="分组与定价管理">
      {!md && <Select className="settings-nav" aria-label="分组管理分类" value={tab} onChange={setTab}
        options={sections.map(({ key, label }) => ({ value: key, label }))} />}
      <Tabs activeKey={tab} onChange={setTab} items={sections} renderTabBar={md ? undefined : () => null} />
    </Card>
  );
}
