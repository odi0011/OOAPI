import React, { useState } from 'react';
import { App as AntApp, Button, Checkbox, Flex, Form, Grid, Input, Modal, Select, Tabs, Typography } from 'antd';
import { ApiOutlined, AppstoreOutlined, CalendarOutlined, ClockCircleOutlined, DollarOutlined, GlobalOutlined, MailOutlined, PictureOutlined, SafetyOutlined, TeamOutlined, ThunderboltOutlined, ToolOutlined, UserAddOutlined } from '@ant-design/icons';
import { api } from './api';
import { appOptions, DEFAULT_PROMPT } from './shared';
import TaskRule, { RiskFields, ruleError, systemRule, Toggle } from './TaskRule';
import IconSettings from './IconSettings';
import UserPermissions from './UserPermissions';
import { RegistrationSettings, SmtpSettings } from './AuthSettings';
import { GatewaySettings, GroupSettings, PricingSettings } from './GatewayAdmin';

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

function Testing({ apps }) {
  return <Flex vertical gap={16}>
    <Toggle name="auto_test_after_add" label="添加账户后自动测试" />
    <Flex vertical>
      <Form.Item name="chat_prompt" label="默认测试提示词">
        <Input.TextArea maxLength={1000} rows={3} placeholder={DEFAULT_PROMPT} />
      </Form.Item>
      <Scope apps={apps}>{(id) => <Form.Item name={id ? ['test_descriptions', id] : 'test_description'}
        label={id ? '应用测试描述词' : '统一测试描述词'} tooltip="{message}、{app}、{name}">
        <Input maxLength={200} allowClear placeholder={id ? '继承全局默认' : '上游原文'} />
      </Form.Item>}</Scope>
    </Flex>
  </Flex>;
}

function Proxy({ apps }) {
  const direct = Form.useWatch('direct_apps', { preserve: true }) || [];
  const form = Form.useFormInstance();
  return <Scope apps={apps}>{(id) => {
    const global = apps.find((item) => item.id === id)?.region === '国际';
    return id ? <>
      {!global && <Form.Item><Checkbox checked={direct.includes(id)} onChange={(e) =>
        form.setFieldValue('direct_apps', e.target.checked ? [...direct, id] : direct.filter((v) => v !== id))}>始终直连</Checkbox></Form.Item>}
      <Form.Item name={['app_proxies', id]} label="应用代理" tooltip="每行一个地址，失败重试时轮换">
        <Input.TextArea disabled={direct.includes(id)} rows={5} placeholder={global ? '继承国际版代理' : '继承默认代理'} spellCheck={false} />
      </Form.Item>
    </> : <>
      <Form.Item name="international_proxy" label="国际版代理" tooltip="自动识别国际版应用及官方国际域名。每行一个地址，失败重试时轮换。">
        <Input.TextArea rows={3} placeholder="http://127.0.0.1:10809" spellCheck={false} />
      </Form.Item>
      <Form.Item name="default_proxy" label="国内应用与中转站默认代理" tooltip="每行一个 HTTP、HTTPS 或 SOCKS5 地址">
        <Input.TextArea rows={3} placeholder="留空直连" spellCheck={false} />
      </Form.Item>
    </>;
  }}</Scope>;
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

export default function Settings({ data, catalogs, onClose, onSaved, tools, user, canManageUsers }) {
  const { settings, scheduler, apps, accounts } = data;
  const { message } = AntApp.useApp();
  const [form] = Form.useForm();
  const [tab, setTab] = useState('checkin');
  const [saving, setSaving] = useState(false);
  const { md } = Grid.useBreakpoint();
  async function save() {
    if (saving) return;
    const values = form.getFieldsValue(true);
    for (const kind of ['checkin', 'test']) {
      const problem = ruleError(systemRule(values, kind));
      if (problem) { setTab(kind); message.error(problem); return; }
    }
    setSaving(true);
    try {
      await api('/api/settings', { method: 'PUT', body: values });
      message.success('设置已保存');
      onSaved();
    } catch (err) { message.error(err.message); }
    finally { setSaving(false); }
  }
  const sections = [
    { key: 'checkin', label: '定时签到', icon: <CalendarOutlined aria-hidden />, children: <TaskRule kind="checkin" /> },
    { key: 'test', label: '定时测试', icon: <ClockCircleOutlined aria-hidden />, children: <TaskRule kind="test" /> },
    { key: 'general', label: '测试设置', icon: <ThunderboltOutlined aria-hidden />, children: <Testing apps={apps} /> },
    { key: 'icons', label: '模型图标', icon: <PictureOutlined aria-hidden />, children: <Form.Item name="model_icons" noStyle>
      <IconSettings {...{ accounts, apps, catalogs }} />
    </Form.Item> },
    { key: 'proxy', label: '代理设置', icon: <GlobalOutlined aria-hidden />, children: <Proxy apps={apps} /> },
    { key: 'risk', label: '风控设置', icon: <SafetyOutlined aria-hidden />, children: <Risk apps={apps} /> },
    { key: 'groups', label: '账户分组', icon: <AppstoreOutlined aria-hidden />, children: <GroupSettings accounts={accounts} /> },
    { key: 'pricing', label: '模型定价', icon: <DollarOutlined aria-hidden />, children: <PricingSettings /> },
    { key: 'gateway', label: '网关配置', icon: <ApiOutlined aria-hidden />, children: <GatewaySettings /> },
    { key: 'auth', label: '登录与注册', icon: <UserAddOutlined aria-hidden />, children: <RegistrationSettings /> },
    { key: 'smtp', label: 'SMTP 邮件', icon: <MailOutlined aria-hidden />, children: <SmtpSettings hasPassword={Boolean(settings.smtp?.has_password)} /> },
    { key: 'tools', label: '筛选与批量操作', icon: <ToolOutlined aria-hidden />, children: tools },
    ...(canManageUsers ? [{ key: 'users', label: '用户与权限', icon: <TeamOutlined aria-hidden />, children: <UserPermissions currentUserId={user?.id} /> }] : []),
  ];
  return <Modal title="设置" open centered className="panel-modal settings" width={860}
    onCancel={onClose} closable={!saving} maskClosable={!saving} keyboard={!saving} footer={
      <Flex align="center" gap={10}>
        <Typography.Text type="secondary" ellipsis className="scheduler-state">{scheduler.alive ? '调度运行中' : '调度已停止'}</Typography.Text>
        <Button onClick={onClose} disabled={saving}>取消</Button>
        <Button type="primary" onClick={save} loading={saving}>保存设置</Button>
      </Flex>
    }>
    <Form form={form} initialValues={settings} layout="vertical" requiredMark={false} disabled={saving}>
      {!md && <Select className="settings-nav" value={tab} aria-label="设置分类" onChange={setTab}
        options={sections.map(({ key, label, icon }) => ({ value: key, label: <Flex align="center" gap={8}>{icon}{label}</Flex> }))} />}
      <Tabs tabPosition={md ? 'left' : 'top'} activeKey={tab} onChange={setTab} items={sections}
        renderTabBar={md ? undefined : () => null} />
    </Form>
  </Modal>;
}
