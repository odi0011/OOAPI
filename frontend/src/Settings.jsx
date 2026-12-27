import React, { useCallback, useEffect, useState } from 'react';
import { App as AntApp, AutoComplete, Button, Card, Empty, Flex, Form, Grid, InputNumber, Input, Modal, Select, Table, Tabs, Tag, Typography } from 'antd';
import { ApiOutlined, AppstoreOutlined, CalendarOutlined, ClockCircleOutlined, DollarOutlined, GlobalOutlined, HistoryOutlined, LaptopOutlined, MailOutlined, PictureOutlined, PlusOutlined, RollbackOutlined, SafetyOutlined, TeamOutlined, ThunderboltOutlined, ToolOutlined, UserAddOutlined } from '@ant-design/icons';
import { api } from './api';
import { appOptions } from './shared';
import TaskRule, { RiskFields, riskFields, ruleError, systemRule, Toggle } from './TaskRule';
import {Policy} from './Hosting';
import CommunitySettings from './CommunitySettings';
import IconSettings from './IconSettings';
import ClientIconSettings from './ClientIconSettings';
import UserPermissions from './UserPermissions';
import { RegistrationSettings, SmtpSettings } from './AuthSettings';
import { GatewaySettings, GroupSettings, PricingSettings } from './GatewayAdmin';
import { parseProxyPort, ProxyTag, REGION_PRESETS } from './proxyTags';
import { integerRangeError, positiveIntegerError, riskValueError } from './formValidation.mjs';

function Scope({ apps, children }) {
  const [scope, setScope] = useState('all');
  return <>
    <Form.Item className="scope-field" label="适用范围">
      <Select aria-label="适用范围" options={[{ value: 'all', label: '全局默认' }, ...appOptions(apps)]}
        virtual={false} value={scope} onChange={setScope} />
    </Form.Item>
    <React.Fragment key={scope}>{children(scope === 'all' ? null : scope)}</React.Fragment>
  </>;
}

function PromptList({ name, label }) {
  return <Form.List name={name}>{(fields, { add, remove }) => <Flex vertical gap={10}>
    <Flex align="center" justify="space-between">
      <Typography.Text>{label} · 随机选取</Typography.Text>
      <Button size="small" icon={<PlusOutlined aria-hidden />} onClick={() => add('')}>添加提示词</Button>
    </Flex>
    {fields.map(({ key, name: index }) => <Flex key={key} gap={8} align="start">
      <Form.Item name={index} style={{ flex:1, margin:0 }}>
        <Input.TextArea aria-label={label + (index+1)} maxLength={1000} autoSize={{minRows:2,maxRows:7}}/>
      </Form.Item>
      {fields.length > 1 && <Button type="text" danger onClick={() => remove(index)}>删除</Button>}
    </Flex>)}
  </Flex>}</Form.List>;
}

function Testing({ apps }) {
  return <Flex vertical gap={16}>
    <Toggle name="auto_test_after_add" label="添加账户后自动测试" />
    <Flex vertical>
      <PromptList name="chat_prompts" label="默认对话提示词"/>
      <Scope apps={apps}>{(id) => <Form.Item name={id ? ['test_descriptions', id] : 'test_description'}
        label={id ? '应用测试描述词' : '统一测试描述词'} tooltip="{message}、{app}、{name}">
        <Input maxLength={200} allowClear placeholder={id ? '继承全局默认' : '上游原文'} />
      </Form.Item>}</Scope>
    </Flex>
  </Flex>;
}

function ProxyPool({ value = [], onChange }) {
  const { message } = AntApp.useApp();
  const [region, setRegion] = useState('');
  const [url, setUrl] = useState('');
  const [note, setNote] = useState('');
  const [editingId, setEditingId] = useState('');

  const list = Array.isArray(value) ? value : [];

  function resetDraft() {
    setRegion('');
    setUrl('');
    setNote('');
    setEditingId('');
  }

  function startEdit(item) {
    setEditingId(item.id);
    setRegion(item.region || '');
    setUrl(item.url || '');
    setNote(item.note || '');
  }

  function submitDraft() {
    const cleanUrl = url.trim();
    const cleanRegion = region.trim() || '节点';
    const cleanNote = note.trim();
    if (!cleanUrl) {
      message.warning('请填写代理地址');
      return;
    }
    if (!/^(https?|socks5h?|socks4):\/\/[^\s/]+/i.test(cleanUrl)) {
      message.error('代理地址需以 http://、https:// 或 socks5:// 开头');
      return;
    }
    const port = parseProxyPort(cleanUrl);
    if (editingId) {
      onChange?.(list.map((item) => (
        item.id === editingId ? { ...item, region: cleanRegion, url: cleanUrl, port, note: cleanNote } : item
      )));
      message.success('已更新代理，请点击右下角保存设置');
    } else {
      const id = `px_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
      onChange?.([...list, { id, region: cleanRegion, url: cleanUrl, port, note: cleanNote }]);
    }
    resetDraft();
  }

  function removeProxy(id) {
    onChange?.(list.filter((item) => item.id !== id));
    if (editingId === id) resetDraft();
  }

  return (
    <Flex vertical gap={16}>
      <Typography.Text type="secondary">
        在此集中管理多个代理节点；各账户在编辑或添加时按需选择，不选则默认直连。点击标签可修改，点 × 可移除。
      </Typography.Text>
      {list.length ? (
        <Flex wrap gap={8} align="center" role="list" aria-label="已配置代理列表">
          {list.map((item) => (
            <span key={item.id} role="listitem">
              <ProxyTag
                proxy={item}
                closable
                onClick={() => startEdit(item)}
                onClose={(e) => { e.preventDefault(); removeProxy(item.id); }}
                style={editingId === item.id ? { outline: '2px solid var(--ant-color-primary)' } : undefined}
              />
            </span>
          ))}
        </Flex>
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂未添加代理节点（所有账户默认直连）" />
      )}
      <Flex vertical gap={10}>
        <Flex gap={8} wrap>
          <AutoComplete
            style={{ width: 140 }}
            value={region}
            onChange={setRegion}
            placeholder="地区（如 美国）"
            aria-label="代理地区"
            options={REGION_PRESETS.map((r) => ({ value: r }))}
          />
          <Input
            style={{ flex: 1, minWidth: 220 }}
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            onPressEnter={submitDraft}
            placeholder="代理地址，如 http://127.0.0.1:10809 或 socks5://..."
            aria-label="代理地址"
            spellCheck={false}
          />
        </Flex>
        <Flex gap={8} wrap align="center">
          <Input
            style={{ flex: 1, minWidth: 180 }}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            onPressEnter={submitDraft}
            placeholder="备注（可选，例如 洛杉矶 VLESS）"
            aria-label="代理备注"
            maxLength={120}
          />
          {editingId && <Button onClick={resetDraft}>取消编辑</Button>}
          <Button type="primary" icon={<PlusOutlined aria-hidden />} onClick={submitDraft}>
            {editingId ? '更新代理' : '添加代理'}
          </Button>
        </Flex>
      </Flex>
    </Flex>
  );
}

function Risk({ apps }) {
  const defaults = Form.useWatch('risk', { preserve: true });
  return <Scope apps={apps}>{(id) => <Flex vertical gap={14}>
    {id ? <Form.Item name={['app_risk', id, 'enabled']} label="风控开关" normalize={(v) => v ?? null}>
      <Select allowClear placeholder="继承全局" options={[{ value: true, label: '开启' }, { value: false, label: '关闭' }]} />
    </Form.Item> : <Toggle name={['risk', 'enabled']} label="启用风控" />}
    <RiskFields path={id ? ['app_risk', id] : ['risk']} defaults={id ? defaults : null} />
  </Flex>}</Scope>;
}

function SettingsHistory({ canRollback, onRolledBack }) {
  const { message, modal } = AntApp.useApp();
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(false);
  const [rollingId, setRollingId] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api('/api/settings/history');
      setItems(res.history || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => { load(); }, [load]);

  const rollback = (record) => {
    modal.confirm({
      title: `确认回滚到历史记录 #${record.id}？`,
      content: '将恢复该条记录保存前的系统设置；密钥字段保持当前值，不会被脱敏占位覆盖。',
      okText: '确认回滚',
      cancelText: '取消',
      okButtonProps: { danger: true },
      onOk: async () => {
        setRollingId(record.id);
        try {
          const res = await api(`/api/settings/history/${record.id}/rollback`, { method: 'POST' });
          message.success('设置已回滚');
          await load();
          onRolledBack?.(res.settings);
        } catch (err) {
          message.error(err.message);
          throw err;
        } finally {
          setRollingId(null);
        }
      },
    });
  };

  const columns = [
    { title: '#', dataIndex: 'id', width: 56 },
    { title: '时间', dataIndex: 'created_at', width: 165 },
    { title: '操作人', dataIndex: 'actor', width: 130, render: (value, row) => value || row.actor_id || '-' },
    {
      title: '变更字段',
      dataIndex: 'changed_fields',
      render: (fields) => ((fields || []).length
        ? <Flex wrap gap={4}>{fields.map((field) => <Tag key={field}>{field}</Tag>)}</Flex>
        : <Typography.Text type="secondary">无字段变化</Typography.Text>),
    },
    { title: '类型', dataIndex: 'action', width: 84, render: (value) => (value === 'rollback' ? '回滚' : '保存') },
    ...(canRollback ? [{
      title: '操作',
      width: 92,
      render: (_, row) => (
        <Button size="small" icon={<RollbackOutlined aria-hidden />} loading={rollingId === row.id} onClick={() => rollback(row)}>
          回滚
        </Button>
      ),
    }] : []),
  ];

  return <Flex vertical gap={10}>
    <Typography.Text type="secondary">
      每次保存系统设置都会保留脱敏快照（仅保留最近 50 条）；回滚不会覆盖当前密钥字段。
    </Typography.Text>
    <Flex><Button size="small" onClick={load} loading={loading}>刷新历史</Button></Flex>
    <Table
      size="small"
      rowKey="id"
      loading={loading}
      dataSource={items}
      columns={columns}
      pagination={{ pageSize: 10, showSizeChanger: false }}
      scroll={{ x: 'max-content' }}
    />
  </Flex>;
}

export default function Settings({ data, catalogs, onClose, onSaved, tools, user, canManageUsers, embedded = false }) {
  const { settings, scheduler, apps, accounts } = data;
  const { message } = AntApp.useApp();
  const [form] = Form.useForm();
  const [tab, setTab] = useState('checkin');
  const [saving, setSaving] = useState(false);
  const { md } = Grid.useBreakpoint();
  function handleRolledBack(restored) {
    if (!restored) return;
    const next = { ...restored };
    delete next.image_models;
    form.setFieldsValue(next);
    onSaved?.();
  }
  async function save() {
    if (saving || ['game','hosting','history'].includes(tab)) return;
    const values = form.getFieldsValue(true);
    for (const kind of ['checkin', 'test']) {
      const problem = ruleError(systemRule(values, kind));
      if (problem) { setTab(kind); message.error(problem); return; }
    }
    for (const [key,section] of [['chat_prompts','test'],['image_prompts','image']]) {
      if (!values[key]?.length || values[key].some(v=>!v?.trim())) {
        setTab(section); message.error('请填写空白提示词或删除该项'); return;
      }
    }
    const image = values.image_rule;
    const intervalError = positiveIntegerError(image?.interval, '生图间隔（分钟）', 10080);
    if (!image?.prompt?.trim() || intervalError || !image.model) {
      setTab('image'); message.error(intervalError || '请检查生图模型、间隔和提示词'); return;
    }
    const checkRisk = (risk) => {
      for (const [key, label, min, max] of riskFields) {
        const problem = riskValueError(risk?.[key], label, min, max, { integer: key === 'max_retries' });
        if (problem) return problem;
      }
      return '';
    };
    const riskProblem = checkRisk(values.risk) || Object.entries(values.app_risk || {})
      .map(([appId, risk]) => [appId, checkRisk(risk)])
      .find(([, problem]) => problem);
    if (riskProblem) {
      setTab('risk');
      message.error(Array.isArray(riskProblem) ? `${riskProblem[0]}：${riskProblem[1]}` : riskProblem);
      return;
    }
    const avatarError = integerRangeError(values.auth?.avatar_choice_count, '头像展示数量', 1, 24, { allowEmpty: false });
    if (avatarError) { setTab('auth'); message.error(avatarError); return; }
    const portError = integerRangeError(values.smtp?.port, 'SMTP 端口', 1, 65535, { allowEmpty: false });
    if (portError) { setTab('smtp'); message.error(portError); return; }
    delete values.image_models;
    setSaving(true);
    try {
      await api('/api/settings', { method: 'PUT', body: values });
      message.success('设置已保存');
      onSaved();
    } catch (err) { message.error(err.message); }
    finally { setSaving(false); }
  }
  const sections = [
    ...(user?.role === 'superadmin' ? [{ key: 'game', label: '游戏设置', icon: <AppstoreOutlined aria-hidden />, children: <CommunitySettings key={user.id} actorId={user.id} /> }] : []),
    {key:'hosting',label:'托管设置',icon:<AppstoreOutlined aria-hidden />,children:<Policy apps={data.apps}/>},
    { key: 'checkin', label: '定时签到', icon: <CalendarOutlined aria-hidden />, children: <TaskRule kind="checkin" /> },
    { key: 'test', label: '对话测试', icon: <ClockCircleOutlined aria-hidden />, children: <Flex vertical gap={16}><TaskRule kind="test" /><Testing apps={apps} /></Flex> },
    { key: 'image', label: '生图测试', icon: <PictureOutlined aria-hidden />, children: <Flex vertical gap={16}>
      <Toggle name={['image_rule','enabled']} label="定时生图" />
      <Flex gap={16} wrap>
        <Form.Item label="间隔（分钟）" name={['image_rule','interval']}>
          <InputNumber min={1} max={10080} precision={0} style={{width:150}}/>
        </Form.Item>
        <Form.Item label="生图模型" name={['image_rule','model']} style={{flex:'1 1 200px'}}>
          <Select options={Object.entries(settings.image_models || {}).map(([value,label])=>({value,label}))}/>
        </Form.Item>
      </Flex>
      <PromptList name="image_prompts" label="默认生图提示词"/>
    </Flex> },
    { key: 'icons', label: '模型图标', icon: <PictureOutlined aria-hidden />, children: <Form.Item name="model_icons" noStyle>
      <IconSettings {...{ accounts, apps, catalogs }} />
    </Form.Item> },
    { key: 'client-icons', label: '客户端图标', icon: <LaptopOutlined aria-hidden />, children: <Form.Item name="client_icons" noStyle>
      <ClientIconSettings />
    </Form.Item> },
    { key: 'proxy', label: '代理设置', icon: <GlobalOutlined aria-hidden />, children: <Form.Item name="proxies" noStyle>
      <ProxyPool />
    </Form.Item> },
    { key: 'risk', label: '风控设置', icon: <SafetyOutlined aria-hidden />, children: <Risk apps={apps} /> },
    { key: 'auth', label: '登录与注册', icon: <UserAddOutlined aria-hidden />, children: <RegistrationSettings oauthStatus={settings.auth?.oauth} publicBaseUrl={settings.gateway?.public_base_url} /> },
    { key: 'smtp', label: 'SMTP 邮件', icon: <MailOutlined aria-hidden />, children: <SmtpSettings hasPassword={Boolean(settings.smtp?.has_password)} /> },
    { key: 'tools', label: '筛选与批量操作', icon: <ToolOutlined aria-hidden />, children: tools },
    {
      key: 'history',
      label: '变更历史',
      icon: <HistoryOutlined aria-hidden />,
      children: <SettingsHistory
        canRollback={user?.role === 'superadmin'}
        onRolledBack={handleRolledBack}
      />,
    },
    ...(!embedded ? [
      { key: 'groups', label: '账户分组', icon: <AppstoreOutlined aria-hidden />, children: <GroupSettings {...{accounts, apps, catalogs}} icons={settings.model_icons} /> },
      { key: 'pricing', label: '模型定价', icon: <DollarOutlined aria-hidden />, children: <PricingSettings apps={apps} icons={settings.model_icons} /> },
      { key: 'gateway', label: '网关配置', icon: <ApiOutlined aria-hidden />, children: <GatewaySettings /> },
      ...(canManageUsers ? [{ key: 'users', label: '用户与权限', icon: <TeamOutlined aria-hidden />, children: <UserPermissions currentUserId={user?.id} /> }] : []),
    ] : []),
  ];
  const body = (
    <Form form={form} initialValues={settings} layout="vertical" requiredMark={false} disabled={saving}>
      {!md && <Select className="settings-nav" value={tab} aria-label="设置分类" onChange={setTab}
        options={sections.map(({ key, label, icon }) => ({ value: key, label: <Flex align="center" gap={8}>{icon}{label}</Flex> }))} />}
      <Tabs tabPosition={md ? 'left' : 'top'} activeKey={tab} onChange={setTab} items={sections}
        renderTabBar={md ? undefined : () => null} />
    </Form>
  );
  if (embedded) {
    return (
      <Card
        size="small"
        title="系统设置（超管）"
        extra={
          <Flex align="center" gap={12}>
            <Typography.Text type="secondary">{scheduler.alive ? '调度运行中' : '调度已停止'}</Typography.Text>
            <Button type="primary" hidden={['game','hosting','history'].includes(tab)} onClick={save} loading={saving}>保存设置</Button>
          </Flex>
        }
      >
        {body}
      </Card>
    );
  }
  return <Modal title="设置" open centered className="panel-modal settings" width={860}
    onCancel={onClose} closable={!saving} maskClosable={!saving} keyboard={!saving} footer={
      <Flex align="center" gap={10}>
        <Typography.Text type="secondary" ellipsis className="scheduler-state">{scheduler.alive ? '调度运行中' : '调度已停止'}</Typography.Text>
        <Button onClick={onClose} disabled={saving}>取消</Button>
        <Button type="primary" hidden={['game','hosting','history'].includes(tab)} onClick={save} loading={saving}>保存设置</Button>
      </Flex>
    }>
    {body}
  </Modal>;
}
