import { KeyCopy } from './KeyCopy';
import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import { EditOutlined } from '@ant-design/icons';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert, App, Checkbox, Button, Card, Grid, Form, Input, InputNumber, Modal, Popconfirm, Radio,
  Select, Space, Switch, Table, Tag, Tooltip, Typography,
} from 'antd';
import {
  DeleteOutlined, DollarOutlined,
  ReloadOutlined, SettingOutlined,
} from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';
import PixelPromptButton from './PixelButton';

const { Text } = Typography;

export function KeysPage({ icons, isSuperadmin = false }) {
  const { message } = App.useApp();
  const [keys, setKeys] = useState([]);
  const [groups, setGroups] = useState([]);
  const [gwInfo, setGwInfo] = useState({});
  const [loading, setLoading] = useState(true);

  const [createOpen, setCreateOpen] = useState(false);
  const createResolve = useRef(null);
  const [creating, setCreating] = useState(false);

  const [form] = Form.useForm();

  const [editing, setEditing] = useState(null);
  const [groupApps, setGroupApps] = useState({});
  const groupId = Form.useWatch('group_id', form);
  const [allConfirmed, setAllConfirmed] = useState(false);
  const chosen = Form.useWatch('allowed_models', form);
  const confirmScope = editing?.allowed_models?.length > 0 && groupId !== editing.group_id && !chosen?.length;
  const [directory, setDirectory] = useState(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!createOpen || !groupId) return;
    let live = true;
    setDirectory(null);
    api(`/api/groups/${groupId}/model-pricing?warm=true`).then(res => {
      if (live) setDirectory({ id: groupId, models: res.models || [] });
    }).catch(() => { if (live) setDirectory({ id: groupId, error: true }); });
    return () => { live = false; };
  }, [createOpen, groupId, retry]);
  const current = directory?.id === groupId ? directory : null;
  const modelOptions = (current?.models || []).map(m => {
    const apps = groupApps[groupId] || [];
    const app = apps.find(a => a.id === m.icon_app) || apps[0] || {id:''};
    const model = {id:m.model_id, name:m.name};
    return {value:m.model_id, keywords:[m.name,m.model_id].join(' '),
      label:<Space size={6}><ModelIcon app={app} model={model} icons={icons} />{m.model_id}</Space>};
  });
  const groupLabel = g => <span className="key-group"><GroupIcon size={26} apps={groupApps[g.id] || []} /><span title={g.name}>{g.name}</span></span>;

  const [prefKey, setPrefKey] = useState(null);
  const [catalog, setCatalog] = useState([]);
  const [catalogLoading, setCatalogLoading] = useState(false);
  const [draftPrefs, setDraftPrefs] = useState({});
  const [savingPrefs, setSavingPrefs] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [kRes, gRes] = await Promise.all([api('/api/my/keys'), api('/api/my/groups')]);
      setKeys(kRes.keys || []);
      setGroupApps(gRes.group_apps || {});
      setGroups((gRes.groups || []).filter((group) => group.enabled !== false));
      setGwInfo(gRes.gateway || {});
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
      if (editing) {
        await api(`/api/my/keys/${editing.id}`, {method:'PATCH',body:values});
      } else {
        await api('/api/my/keys', { method: 'POST', body: {...values, masked_only:true} });
      }
      setCreateOpen(false);
      createResolve.current?.('success');
      createResolve.current = null;
      form.resetFields();
      message.success(editing ? 'API Key 已更新' : 'API Key 创建成功');
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setCreating(false);
    }
  };

  const toggleKey = async (record, enabled) => {
    try {
      await api(`/api/my/keys/${record.id}`, { method: 'PATCH', body: { enabled } });
      message.success(enabled ? '已启用' : '已停用');
      load();
    } catch (err) {
      message.error(err.message);
    }
  };

  const deleteKey = async (id) => {
    try {
      await api(`/api/my/keys/${id}`, { method: 'DELETE' });
      message.success('已删除');
      load();
    } catch (err) {
      message.error(err.message);
    }
  };

  const openPricePrefs = async (record) => {
    setPrefKey(record);
    setDraftPrefs({ ...(record.model_price_prefs || {}) });
    setCatalogLoading(true);
    try {
      const res = await api(`/api/groups/${record.group_id}/model-pricing?key_id=${record.id}`);
      setCatalog(res.models || []);
    } catch (err) {
      message.error(err.message);
      setCatalog([]);
    } finally {
      setCatalogLoading(false);
    }
  };

  const savePricePrefs = async () => {
    if (!prefKey) return;
    setSavingPrefs(true);
    try {
      await api(`/api/my/keys/${prefKey.id}/price-prefs`, {
        method: 'PUT',
        body: { model_price_prefs: draftPrefs },
      });
      message.success('该 Key 的模型首选计价已保存（仅对当前 Key 生效）');
      setPrefKey(null);
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSavingPrefs(false);
    }
  };

  const openCreateFlow = () => new Promise((resolve) => {
    setEditing(null);
    createResolve.current = resolve;
    setCreateOpen(true);
  });
  const closeCreateFlow = () => {
    setCreateOpen(false);
    createResolve.current?.('cancel');
    createResolve.current = null;
  };

  const groupMap = Object.fromEntries(groups.map((g) => [g.id, groupLabel(g)]));
  const compact = !Grid.useBreakpoint().md;
  const actions = r => (
                <Space size={4}>
                  <Button type="text" size="small" icon={<EditOutlined />} aria-label={`编辑 ${r.name}`}
                    onClick={() => { setEditing(r); setCreateOpen(true); }} />
                  <Tooltip title="查看分组模型计价并设置该 Key 的个人首选价">
                    <Button type="text" size="small" aria-label="模型计价" icon={<DollarOutlined />} onClick={() => openPricePrefs(r)} />
                  </Tooltip>
                  <Popconfirm title="确认删除此 API Key？" onConfirm={() => deleteKey(r.id)}>
                    <Button size="small" aria-label={`删除 ${r.name}`} danger type="text" icon={<DeleteOutlined aria-hidden />} />
                  </Popconfirm>
                </Space>
  );
  const baseUrl = (gwInfo.public_base_url || window.location.origin).replace(/\/$/, '') + (gwInfo.api_prefix || '/v1');

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      {!loading && !groups.length && <Alert type="info" showIcon
        message={isSuperadmin ? '请先在「分组管理」创建并启用分组，再创建 API Key。' : '暂无可用分组，请联系管理员分配分组。'} />}
      <Card
        size="small"
        className="key-panel"
        title={<div className="key-heading"><span>我的 API Key</span><KeyCopy address={baseUrl} /></div>}
        extra={
          <Space wrap>
            <PixelPromptButton
              label="创建 API Key"
              busyLabel="正在准备…"
              successLabel="已创建 API Key"
              readyLabel="再次创建"
              busyStatus="正在准备创建 API Key"
              successStatus="API Key 已创建"
              disabled={groups.length === 0}
              onAction={openCreateFlow}
            />
            <Tooltip title="刷新"><Button type="text" aria-label="刷新" icon={<ReloadOutlined />} onClick={load} loading={loading} /></Tooltip>
          </Space>
        }
      >
        <Table
          size="small"
          rowKey="id"
          loading={loading}
          dataSource={keys}
          scroll={compact ? undefined : { x: 'max-content' }}
          showHeader={!compact}
          pagination={{ pageSize: 15, showSizeChanger: false, hideOnSinglePage:true }}
          columns={compact ? [{ key:'mobile', render:(_,r) => <div className="key-compact">
            <div><Text strong ellipsis>{r.name}</Text>
              <Switch aria-label={`启用 ${r.name}`} checked={Boolean(r.enabled)} onChange={v=>toggleKey(r,v)} /></div>
            <KeyCopy item={r} />
            <div>{groupMap[r.group_id] || r.group_name}{actions(r)}</div>
            <div><span>{fmtOD(r.used_od)} / {r.quota_limit_od == null ? '不限' : fmtOD(r.quota_limit_od)} OD币</span>
              <span>{r.last_used_at || '未使用'}</span></div>
          </div> }] : [
            { title: '名称', dataIndex: 'name', width: 150 },
            { title: 'API Key', width: 242, render: (_, r) => <KeyCopy item={r} /> },
            {
              title: '所属分组',
              dataIndex: 'group_id',
              width: 184,
              render: (v,r) => groupMap[v] || r.group_name || `#${v}`,
            },
            {
              title: '已用 / 限额 (OD币)',
              width: 205,
              render: (_, r) => (
                <Text>
                  {fmtOD(r.used_od)} / {r.quota_limit_od == null ? '不限' : fmtOD(r.quota_limit_od)}
                </Text>
              ),
            },
            {
              title: '个人首选价',
              width: 110,
              render: (_, r) => {
                const cnt = Object.keys(r.model_price_prefs || {}).length;
                return cnt > 0 ? <Tag color="blue">已选 {cnt} 项</Tag> : <Tag>默认最优价</Tag>;
              },
            },
            {
              title: '启用',
              dataIndex: 'enabled',
              width: 70,
              render: (v, r) => <Switch aria-label={`启用 ${r.name}`} size="small" checked={Boolean(v)} onChange={(c) => toggleKey(r, c)} />,
            },
            { title: '最近使用', dataIndex: 'last_used_at', width: 155, render: (v) => v || '未使用' },
            {
              title: '操作',
              width: 128,
              render: (_, r) => (
                actions(r)
              ),
            },
          ]}
        />
      </Card>

      <Modal
        open={createOpen}
        title={editing ? '编辑 API Key' : '创建 API Key'}
        centered
        okButtonProps={{disabled: !current?.models || (confirmScope && !allConfirmed)}}
        onCancel={closeCreateFlow}
        onOk={() => form.submit()}
        confirmLoading={creating}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" onFinish={handleCreate} clearOnDestroy
          initialValues={editing ? { ...editing, quota_limit_od:editing.quota_limit_od ?? 0, rpm_limit:editing.rpm_limit ?? 0 }
            : { smart_adapt:false, group_id: groups[0]?.id, allowed_models:[], quota_limit_od: 0, rpm_limit: 0 }}>
          <Form.Item label="Key 名称" name="name" rules={[{ required: true, whitespace: true, message: '请输入名称' }]}>
            <Input placeholder="例如：开发机 / Cursor" maxLength={60} />
          </Form.Item>
          <Form.Item label="绑定分组" name="group_id" rules={[{required:true,message:'请选择分组'}]}>
            <Select className="key-group-select" classNames={{ popup: { root: "key-group-menu" } }} showSearch optionFilterProp="keywords" options={groups.map(g => ({value:g.id, keywords:g.name, label:groupLabel(g)}))}
              onChange={id => { setAllConfirmed(false); setDirectory(null); form.setFieldValue('allowed_models', id === editing?.group_id ? editing.allowed_models : []); }} />
          </Form.Item>
          <Form.Item label="允许模型" name="allowed_models"
            extra={current?.error ? <Button type="link" onClick={() => setRetry(n=>n+1)}>加载失败，重试</Button> : null}>
            <Select mode="multiple" allowClear showSearch optionFilterProp="keywords" options={modelOptions}
              loading={!!groupId && !current} disabled={!current?.models} placeholder="分组内全部允许模型"
              notFoundContent="暂无匹配模型" />
          </Form.Item>
          {confirmScope && <Form.Item><Checkbox checked={allConfirmed} onChange={e => setAllConfirmed(e.target.checked)}>
            允许新分组的全部模型
          </Checkbox></Form.Item>}
          <Form.Item label="智能适配" name="smart_adapt" valuePropName="checked"
            tooltip="仅在没有合适的原样候选时，下调最大输出词元数。输入超限仍需客户端处理。">
            <Switch aria-label="智能适配" />
          </Form.Item>
          <Form.Item label="OD币额度上限（0 表示不限，受个人账户余额约束）" name="quota_limit_od">
            <InputNumber min={0} max={1000000000} step={5} precision={6} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item label="每分钟请求限制 RPM（0 表示不限）" name="rpm_limit">
            <InputNumber min={0} max={100000} precision={0} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        open={Boolean(prefKey)}
        title={
          <Space>
            <SettingOutlined />
            <span>模型计价与首选设置 · {prefKey?.name}</span>
          </Space>
        }
        width={840}
        onCancel={() => setPrefKey(null)}
        onOk={savePricePrefs}
        okText="保存该 Key 首选价"
        confirmLoading={savingPrefs}
        destroyOnHidden
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="默认优先选用该分组内最低销售价；你可以为当前 Key 手动指定某模型的首选价（不影响系统默认）。若管理员开启了「分组统一计价」，则锁定单一价格不可切换。"
        />
        <Table
          size="small"
          rowKey="model_id"
          loading={catalogLoading}
          dataSource={catalog}
          scroll={{ x: 'max-content', y: 380 }}
          pagination={false}
          columns={[
            { title: '模型', dataIndex: 'name', width: 170, render: (v, r) => <Text code>{v || r.model_id}</Text> },
            {
              title: '生效销售价 (OD币 / 1M Tokens)',
              width: 240,
              render: (_, r) => {
                const s = r.effective_sale || {};
                return (
                  <Space direction="vertical" size={0}>
                    <Text strong style={{ fontSize: 12 }}>
                      入 {s.input_per_m} / 出 {s.output_per_m}
                    </Text>
                    <Text type="secondary" style={{ fontSize: 11 }}>
                      缓存读 {s.cache_read_per_m} / 写 {s.cache_write_per_m}
                    </Text>
                  </Space>
                );
              },
            },
            {
              title: '选择该 Key 的首选计价',
              render: (_, r) => {
                if (r.unified) {
                  return <Tag color="gold">分组统一计价（管理员已锁定）</Tag>;
                }
                const opts = r.options || [];
                if (opts.length <= 1) {
                  return <Tag color="green">唯一最优价</Tag>;
                }
                const cur = draftPrefs[r.model_id] || 0;
                return (
                  <Radio.Group
                    size="small"
                    value={cur}
                    onChange={(e) => {
                      const val = e.target.value;
                      setDraftPrefs((prev) => {
                        const next = { ...prev };
                        if (!val) delete next[r.model_id];
                        else next[r.model_id] = val;
                        return next;
                      });
                    }}
                  >
                    <Space direction="vertical" size={4}>
                      <Radio value={0}>系统默认最优（最低价）</Radio>
                      {opts.map((o) => (
                        <Radio key={o.option_id} value={o.option_id}>
                          <Text style={{ fontSize: 12 }}>
                            {o.label}：入 {o.sale?.input_per_m} / 出 {o.sale?.output_per_m}
                            {isSuperadmin && o.account_name ? ` [${o.account_name}]` : ''}
                          </Text>
                        </Radio>
                      ))}
                    </Space>
                  </Radio.Group>
                );
              },
            },
          ]}
        />
      </Modal>
    </Space>
  );
}
