import { Image as ImageGlyph } from 'lucide-react';
import { GroupRail } from './GroupRail';
import { KeyCopy } from './KeyCopy';
import VideoFrames from './VideoFrames.jsx';
import KeyTestModal from './KeyTestModal';
import { GroupFactor, GroupIcon, GroupAccessBadge } from './GroupIcon';
import { ModelIcon, ModelTag } from './Models';
import { EditOutlined } from '@ant-design/icons';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert, App, Checkbox, Button, Card, Empty, Grid, Flex, Form, Input, InputNumber, Modal, Popconfirm,
  Select, Space, Switch, Table, Tag, Typography,
} from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import {
  DeleteOutlined, DollarOutlined,
  ReloadOutlined, SettingOutlined,
} from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';
import PixelPromptButton from './PixelButton';
import { keyQuotaError, rpmLimitError } from './formValidation.mjs';

const { Text } = Typography;
const routes = [['balanced','综合推荐'],['cache','缓存优先'],['speed','速度优先'],['stable','稳定优先']];
const percent = n => n == null ? '—' : (n*100).toFixed(1)+'%';
const routeSummary = x => x ? `入 ${x.sale.input_per_m} · 出 ${x.sale.output_per_m}` : '暂无可用报价';
const validationRule = (check) => ({
  validator: (_, value) => {
    const error = check(value);
    return error ? Promise.reject(new Error(error)) : Promise.resolve();
  },
});

function modelMatchesRules(mid, rules) {
  if (!Array.isArray(rules) || !rules.length) return true;
  const target = String(mid || '').toLowerCase();
  return rules.some(rule => {
    const r = String(rule || '').trim().toLowerCase();
    if (!r || r === '*') return true;
    if (!r.includes('*')) return target === r;
    const escaped = r.replace(/[.+?^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*');
    return new RegExp(`^${escaped}$`).test(target);
  });
}

function keySupportedModels(key, cards, groupApps) {
  const card = cards?.[key.group_id];
  const raw = card?.models || {};
  const apps = groupApps[key.group_id] || [];
  return Object.entries(raw)
    .filter(([id]) => modelMatchesRules(id, key.allowed_models))
    .map(([id, appId]) => ({
      id,
      name: id,
      iconApp: apps.find(a => a.id === appId) || { id: appId },
    }));
}

function KeyListSkeleton({ compact }) {
  if (compact) {
    return (
      <div className="key-sk key-sk-compact" role="status" aria-label="正在加载 API Key" aria-busy="true">
        {Array.from({ length: 3 }, (_, row) => (
          <div className="key-sk-card" key={row} aria-hidden="true">
            <i className="w45" /><i className="w80" /><i className="w60" /><i className="w70" />
          </div>
        ))}
      </div>
    );
  }
  return (
    <div className="key-sk key-sk-table" role="status" aria-label="正在加载 API Key" aria-busy="true">
      <div className="key-sk-row key-sk-head" aria-hidden="true">
        {Array.from({ length: 9 }, (_, cell) => <i key={cell} />)}
      </div>
      {Array.from({ length: 5 }, (_, row) => (
        <div className="key-sk-row" key={row} aria-hidden="true">
          {Array.from({ length: 9 }, (_, cell) => <i key={cell} />)}
        </div>
      ))}
    </div>
  );
}

export function KeysPage({ icons, isSuperadmin = false }) {
  const { message } = App.useApp();
  const [keys, setKeys] = useState([]);
  const [selected,setSelected] = useState(null);
  const [previews,setPreviews] = useState([]);
  const [groups, setGroups] = useState([]);
  const [gwInfo, setGwInfo] = useState({});
  const [loading, setLoading] = useState(true);
  const [keysLoaded, setKeysLoaded] = useState(false);

  const [createOpen, setCreateOpen] = useState(false);
  const createResolve = useRef(null);
  const [creating, setCreating] = useState(false);

  const [form] = Form.useForm();

  const [editing, setEditing] = useState(null);
  const [groupApps, setGroupApps] = useState({});
  const [groupCards, setGroupCards] = useState(null);
  const [testingKey, setTestingKey] = useState(null);
  const [testingModel, setTestingModel] = useState('');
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
      label:<Space size={6}><ModelIcon app={app} model={model} icons={icons} />{m.model_id}{m.model_id.startsWith('gpt-image-') && <ImageGlyph size={13} color="#8055d9" aria-label="生图"/>}</Space>};
  });
  const groupLabel = g => <span className="key-group"><GroupIcon size={26} apps={groupApps[g.id] || []} /><Tooltip title={g.name}><span className="key-group-name">{g.name}</span></Tooltip><GroupFactor value={g.price_factor}/><GroupAccessBadge visibility={g.visibility}/></span>;

  const [modelQuery,setModelQuery] = useState('');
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
      const extra = gRes.previews || [];
      setPreviews(extra);
      setGroupApps({...gRes.group_apps,...Object.fromEntries(extra.map(g=>[g.id,g.apps]))});
      setGroups((gRes.groups || []).filter((group) => group.enabled !== false));
      setGwInfo(gRes.gateway || {});
      setKeysLoaded(true);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    if (!groups.length) return;
    let disposed = false, busy = false, timer, attempt = 0;
    async function refreshCards() {
      if (document.hidden || busy || disposed) return;
      clearTimeout(timer);
      let delay = 60000;
      busy = true;
      try {
        const res = await api('/api/my/group-cards');
        if (!disposed) setGroupCards(res.cards || {});
        if (Object.values(res.cards || {}).some(c => c.loading)) {
          delay = Math.min(8000, 1000 * 2 ** attempt++);
        } else attempt = 0;
      } catch {
        if (!disposed) setGroupCards(prev => prev || {});
      } finally {
        busy = false;
        if (!disposed) timer = setTimeout(refreshCards, delay);
      }
    }
    refreshCards();
    document.addEventListener('visibilitychange', refreshCards);
    return () => {
      disposed = true;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', refreshCards);
    };
  }, [groups]);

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
    setModelQuery('');
    setCatalog([]);
    setPrefKey(record);
    setDraftPrefs(Object.fromEntries(Object.entries(record.model_price_prefs||{}).filter(([,v])=>v!=='price')));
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
      message.success('该 API Key 的路线偏好已保存');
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

  const railGroup = groups.find(g=>g.id===selected);
  const groupMap = Object.fromEntries(groups.map((g) => [g.id, groupLabel(g)]));
  const compact = !Grid.useBreakpoint().md;
  const initialLoading = loading && !keysLoaded;
  const visibleKeys = railGroup ? keys.filter(k=>k.group_id===railGroup.id) : keys;
  const emptyKeysText = !keys.length
    ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
        description={groups.length ? '暂无 API Key，点击右上角创建' : '暂无 API Key'} />
    : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
        description="当前分组暂无 API Key，可切换分组或点击右上角创建" />;
  const openKeyTest = (keyRow, modelId = '') => {
    setTestingModel(modelId);
    setTestingKey(keyRow);
  };
  const renderSupportedModels = (r) => {
    const card = groupCards?.[r.group_id];
    const list = keySupportedModels(r, groupCards, groupApps);
    const app = { id: 'group', short: '分组' };
    if (!groupCards || (card?.loading && !list.length)) {
      return (
        <button type="button" className="key-models-trigger" aria-label="加载支持模型，点击打开连接测试" aria-haspopup="dialog" onClick={() => openKeyTest(r)}>
          <span className="model-placeholders rail-foot-sk" aria-label="加载模型"><i /><i /></span>
        </button>
      );
    }
    if (!list.length) {
      return (
        <button type="button" className="key-models-trigger is-empty" aria-haspopup="dialog" onClick={() => openKeyTest(r)}>
          <span>点击测试 / 查看模型</span>
        </button>
      );
    }
    const shown = list.slice(0, 2);
    const rest = list.length - shown.length;
    return (
      <Tooltip title="点击查看模型参数并测试连接">
        <button
          type="button"
          className="key-models-trigger"
          aria-label={`${r.name} 支持 ${list.length} 个模型，点击打开连接测试`}
          aria-haspopup="dialog"
          onClick={() => openKeyTest(r)}
        >
          <span className="key-models-strip">
            {shown.map(model => (
              <span
                key={model.id}
                className="key-model-slot"
                role="button"
                tabIndex={0}
                aria-label={`打开 ${model.name || model.id} 连接测试`}
                onClick={e => { e.stopPropagation(); openKeyTest(r, model.id); }}
                onKeyDown={e => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    e.stopPropagation();
                    openKeyTest(r, model.id);
                  }
                }}
              >
                <ModelTag app={app} icons={icons} model={model} />
              </span>
            ))}
          </span>
          {rest > 0 && <span className="rail-more" aria-hidden="true">+{rest}</span>}
        </button>
      </Tooltip>
    );
  };
  const actions = r => (
                <Space size={4}>
                  <Button type="text" size="small" icon={<EditOutlined aria-hidden />} aria-label={`编辑 ${r.name}`}
                    onClick={() => { setEditing(r); setCreateOpen(true); }} />
                  <Tooltip title="查看分组模型计价并设置该 API Key 的路线偏好">
                    <Button type="text" size="small" aria-label="模型路线与计价" icon={<DollarOutlined aria-hidden />} onClick={() => openPricePrefs(r)} />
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
      <div className="key-layout">
      <GroupRail groups={[...groups,...previews]} {...{groupApps,icons,loading,selected,setSelected,cards:groupCards}}/>
      <Card
        size="small"
        className="key-panel" styles={{body:{paddingInline:0}}}
        title={<div className="key-heading"><span>我的 API Key</span><KeyCopy address={baseUrl} /></div>}
        extra={
          <Space wrap>
            <VideoFrames />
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
            <Tooltip title="刷新"><Button type="text" aria-label="刷新" icon={<ReloadOutlined aria-hidden />} onClick={load} loading={loading} /></Tooltip>
          </Space>
        }
      >
        <Prices key={railGroup?.id??'all'} groups={railGroup?[railGroup]:groups} cards={groupCards} apps={groupApps} icons={icons}/>
        {initialLoading ? <KeyListSkeleton compact={compact} /> : (
        <div className="key-table-wrap" aria-busy={loading ? 'true' : undefined}>
        <Table style={{marginInline:12}}
          size="small"
          rowKey="id"
          loading={loading}
          dataSource={visibleKeys}
          locale={{ emptyText: emptyKeysText }}
          scroll={compact ? undefined : { x: 'max-content' }}
          showHeader={!compact}
          pagination={{ pageSize: 15, showSizeChanger: false, hideOnSinglePage:true }}
          columns={compact ? [{ key:'mobile', render:(_,r) => <div className="key-compact">
            <div><Text strong ellipsis className="key-compact-name">{r.name}</Text>
              <Switch aria-label={`启用 ${r.name}`} checked={Boolean(r.enabled)} onChange={v=>toggleKey(r,v)} /></div>
            <div className="key-compact-key"><KeyCopy item={r} /></div>
            <div className="key-compact-meta">{groupMap[r.group_id] || r.group_name}{actions(r)}</div>
            <div className="key-compact-models">{renderSupportedModels(r)}</div>
            <div><span>{fmtOD(r.used_od)} / {r.quota_limit_od == null ? '不限' : fmtOD(r.quota_limit_od)} OD币</span>
              <span>{r.last_used_at || '未使用'}</span></div>
          </div> }] : [
            { title: '名称', dataIndex: 'name', width: 72, ellipsis: true },
            { title: 'API Key', width: 174, render: (_, r) => <KeyCopy item={r} /> },
            {
              title: '所属分组',
              dataIndex: 'group_id',
              width: 136,
              render: (v,r) => groupMap[v] || r.group_name || `#${v}`,
            },
            {
              title: '支持模型',
              key: 'supported_models',
              width: 180,
              render: (_, r) => renderSupportedModels(r),
            },
            {
              title: '已用 / 限额 (OD币)',
              width: 136,
              render: (_, r) => (
                <Text>
                  {fmtOD(r.used_od)} / {r.quota_limit_od == null ? '不限' : fmtOD(r.quota_limit_od)}
                </Text>
              ),
            },
            {
              title: '路线偏好',
              width: 78,
              render: (_, r) => {
                const cnt = Object.keys(r.model_price_prefs || {}).length;
                return cnt > 0 ? <Tag color="blue">已选 {cnt} 项</Tag> : <Tag>跟随分组</Tag>;
              },
            },
            {
              title: '启用',
              dataIndex: 'enabled',
              width: 50,
              render: (v, r) => <Switch aria-label={`启用 ${r.name}`} size="small" checked={Boolean(v)} onChange={(c) => toggleKey(r, c)} />,
            },
            { title: '最近使用', dataIndex: 'last_used_at', width: 96, render: (v) => v || '未使用' },
            {
              title: '操作',
              width: 86,
              render: (_, r) => (
                actions(r)
              ),
            },
          ]}
        />
        </div>
        )}
      </Card>
      </div>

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
            : { smart_adapt:true, group_id: railGroup?.id ?? groups[0]?.id, allowed_models:[], quota_limit_od: 0, rpm_limit: 0 }}>
          <Form.Item label="API Key 名称" name="name" rules={[{ required: true, whitespace: true, message: '请输入 API Key 名称' }]}>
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
            tooltip="优先原样调用。必要时下调最大输出，或将上游不支持的思考开关、推理档位改为模型默认档。输入超限仍需客户端处理。">
            <Switch aria-label="智能适配" />
          </Form.Item>
          <Form.Item label="OD币额度上限（0 表示不限，受个人账户余额约束）" name="quota_limit_od"
            rules={[validationRule(keyQuotaError)]}>
            <InputNumber min={0} max={1000000000} step={5} precision={6} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item label="每分钟请求限制 RPM（0 表示不限）" name="rpm_limit"
            rules={[validationRule(rpmLimitError)]}>
            <InputNumber min={0} max={100000} precision={0} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        open={Boolean(prefKey)}
        title={
          <Space>
            <SettingOutlined aria-hidden />
            <span>模型路线与计价 · {prefKey?.name}</span>
          </Space>
        }
        width={840}
        onCancel={() => setPrefKey(null)}
        onOk={savePricePrefs}
        okText="保存路线"
        okButtonProps={{disabled:catalogLoading || !catalog.length}}
        confirmLoading={savingPrefs}
        destroyOnHidden
      >
        <Flex align="center" justify="space-between" wrap gap={10} style={{marginBottom:14}}>
          <Input allowClear placeholder="搜索模型" aria-label="搜索计价模型" style={{width:210}}
            value={modelQuery} onChange={e=>setModelQuery(e.target.value)}/>
          <Text type="secondary">近 24 小时参考 · 单价为 OD币/百万 Token</Text>
        </Flex>
        <Table size="small" rowKey="model_id" loading={catalogLoading}
          dataSource={catalog.filter(r=>r.model_id.toLowerCase().includes(modelQuery.trim().toLowerCase()))}
          scroll={{x:740,y:390}} pagination={{pageSize:10,hideOnSinglePage:true,showSizeChanger:false}}
          columns={[
            {title:'模型',width:184,render:(_,r)=>{
              const app = (groupApps[prefKey?.group_id] || []).find(a => a.id === r.icon_app) || {id:r.icon_app || 'gateway'};
              return <div className="route-model">
                <ModelIcon app={app} model={{id:r.model_id,name:r.name}} icons={icons} size={19}/>
                <Tooltip title={r.model_id}><b>{r.model_id}</b></Tooltip></div>;
            }},
            {title:'调度偏好',width:154,render:(_,r)=><Select style={{width:'100%'}}
              aria-label={r.model_id+' 调度偏好'} value={draftPrefs[r.model_id] || 'default'}
              popupMatchSelectWidth={310} optionLabelProp="label"
              onChange={mode=>setDraftPrefs(prev=>{
                const next={...prev};
                if(mode==='default') delete next[r.model_id]; else next[r.model_id]=mode;
                return next;
              })}
              options={[{value:'default',label:'跟随分组'},...routes.map(([value,label])=>({value,label}))]}
              optionRender={({value,label})=>{
                const x=r.routes?.[value];
                const hint={cache:'命中 '+percent(x?.hit),price:routeSummary(x),
                  speed:x?.ms ? '首字 '+Math.round(x.ms)+' ms':'暂无测速',
                  stable:'成功 '+percent(x?.success),balanced:'兼顾稳定、速度和缓存',default:'使用分组调度规则'};
                return <Flex justify="space-between" align="center">{label}<Text type="secondary" style={{fontSize:11}}>{hint[value]}</Text></Flex>;
              }}/>},
            {title:'分组单价',width:204,render:(_,r)=>{
              if(r.unit_price_od!=null)return fmtOD(r.unit_price_od)+' OD币/次';
              const x=r.routes?.[draftPrefs[r.model_id] || 'price'];
              return <div className="route-pair"><b>{routeSummary(x)}</b>
                {x && <small>读 {x.sale.cache_read_per_m} · 写 {x.sale.cache_write_per_m}</small>}
                {r.unified && <Tag>统一价</Tag>}</div>;
            }},
            {title:'命中率 / 成功率',render:(_,r)=>{
              const x=r.routes?.[draftPrefs[r.model_id] || 'price'];
              return <div className="route-pair"><b>{percent(x?.hit)} / {percent(x?.success)}</b>
                <small>{x?.n ? `${x.n} 次 · ${x.ms ? Math.round(x.ms)+' ms':'—'}`:'暂无样本'}</small></div>;
            }},
          ]}/>
        <Text type="secondary" style={{fontSize:12}}></Text>
      </Modal>
      {testingKey && <KeyTestModal
        apiKey={testingKey}
        groupApps={groupApps[testingKey.group_id] || []}
        icons={icons}
        initialModel={testingModel}
        onClose={() => { setTestingKey(null); setTestingModel(''); }}
        onBilled={load}
      />}
    </Space>
  );
}

function Prices({groups,cards,apps,icons}){
  const rail=useRef(null);
  useEffect(()=>{
    const el=rail.current;
    if(!el)return;
    function wheel(e){
      if(e.ctrlKey||Math.abs(e.deltaX)>=Math.abs(e.deltaY))return;
      const before=el.scrollLeft;
      el.scrollLeft+=e.deltaY;
      if(el.scrollLeft!==before)e.preventDefault();
    }
    el.addEventListener('wheel',wheel,{passive:false});
    const reduce=matchMedia('(prefers-reduced-motion: reduce)');
    let direction=1, pauseUntil=performance.now()+1400;
    const timer=setInterval(()=>{
      if(document.hidden||reduce.matches||el.matches(':hover,:focus-within,:active')||performance.now()<pauseUntil)return;
      const max=el.scrollWidth-el.clientWidth;
      if(max<1)return;
      el.scrollLeft+=direction;
      if(el.scrollLeft>=max-0.5||el.scrollLeft<=0.5){
        direction=el.scrollLeft>0.5?-1:1;
        pauseUntil=performance.now()+1400;
      }
    },40);
    return ()=>{clearInterval(timer);el.removeEventListener('wheel',wheel)};
  },[Boolean(cards),groups.length,Object.values(cards||{}).some(c=>Object.keys(c.prices||{}).length)]);
  const byId=new Map();
  for(const g of groups){
    const c=cards?.[g.id];
    for(const [id,quote] of Object.entries(c?.prices||{})){
      if(!byId.has(id))byId.set(id,[]);
      byId.get(id).push({...quote,group:g.name,app:apps[g.id]?.find(a=>a.id===c.models[id])||{id:c.models[id]}});
    }
  }
  const line=q=>q.unit_price_od!=null?fmtOD(q.unit_price_od)+' OD币/次':'入 '+q.sale.input_per_m+' · 出 '+q.sale.output_per_m;
  if(!byId.size)return null;
  return <div ref={rail} className="key-prices" tabIndex={0} aria-label="分组报价，每百万 Token 或每次，单位 OD币">
    {[...byId].map(([id,list])=>{
      list.sort((a,b)=>(a.unit_price_od??a.sale.input_per_m)-(b.unit_price_od??b.sale.input_per_m));
      const q=list[0],mixed=list.some(x=>line(x)!==line(q)||JSON.stringify(x.sale)!==JSON.stringify(q.sale));
      return <Tooltip key={id} trigger={['hover','focus','click']} title={<div style={{maxHeight:300,overflowY:'auto'}}>
        {list.map(x=><div key={x.group}><b>{x.group} <GroupFactor value={x.factor}/></b><div>{line(x)}</div>
          {x.sale&&<small>缓存读 {x.sale.cache_read_per_m} · 写 {x.sale.cache_write_per_m||x.sale.input_per_m} OD币/百万</small>}</div>)}
      </div>}>
        <button type="button" className="key-price"><b><ModelIcon app={q.app} model={{id,name:id}} icons={icons} size={17}/>{id}</b>
          <span>{line(q)+(q.sale?' OD币/百万':'')+(mixed?' 起':'')}{q.market?.source==='fallback'?' · 兜底':''}</span></button>
      </Tooltip>
    })}
  </div>
}
