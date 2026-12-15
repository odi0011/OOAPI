import React, { useEffect, useRef, useState } from 'react';
import {
  Alert, App as AntApp, Button, Checkbox, Col, Collapse, Flex, Form, Grid, Image, Input, Modal, Row, Segmented, Select, Spin, Tag, Typography,
} from 'antd';
import { LoginOutlined, ExportOutlined } from '@ant-design/icons';
import { AppIcon, AppLabel, appOptions } from './shared';
import { api } from './api';

const required = (message) => [{ required: true, whitespace: true, message }];
const rule = (check) => ({ validator: async (_, value) => {
  const message = check(value?.trim() || '');
  if (message) throw new Error(message);
} });
const cleanEmail = (input) => input.replace(/[\u200b-\u200d\ufeff]/g, '').replace(/＠/g, '@').replace(/[。．]/g, '.');
const domainPart = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i;
function emailError(value) {
  const [local, domain, extra] = value.split('@');
  if (!domain || extra != null || !/^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}$/i.test(local) ||
    local.startsWith('.') || local.endsWith('.') || local.includes('..') || !domain.includes('.') ||
    /\.\d+$/.test(domain) || !domain.split('.').every((part) => domainPart.test(part))) {
    return '请输入有效的邮箱地址，例如 name@example.com';
  }
}
function siteError(value) {
  const address = /^https?:\/\//i.test(value) ? value : `https://${value}`;
  const host = address.split('/')[2];
  const error = '请输入有效的站点地址，例如 https://example.com';
  if (!host || host.includes('@') || host.endsWith(':') || /[\s\\?#\x00-\x1f\x7f]/.test(value) || value.length > 500) return error;
  try {
    const { hostname, port } = new URL(address);
    if (port === '0' || (/^[\d.]+(:\d+)?$/.test(host) && hostname !== host.split(':')[0])) return error;
    if (hostname !== 'localhost' && !hostname.startsWith('[') && (!hostname.includes('.') ||
      !hostname.split('.').every((part) => domainPart.test(part)))) return error;
  } catch { return error; }
}
function keyError(value) {
  const key = value.replace(/^Bearer\s+/i, '');
  if (value && (!/^[!-~]{8,512}$/.test(key) || key.includes('*') || key.includes('...'))) {
    return '请输入完整的 API Key，不能包含空格或遮挡符号';
  }
}
function SiteField() {
  return <Form.Item name="base_url" label="站点地址" validateFirst rules={[...required('请输入站点地址'), rule(siteError)]}>
    <Input placeholder="https://example.com" autoComplete="off" spellCheck={false} inputMode="url" />
  </Form.Item>;
}

function ProxyFields() {
  const mode = Form.useWatch('proxy_mode') || 'default';
  return <>
    <Form.Item label="代理策略" name="proxy_mode" tooltip="超管可为该账户单独覆盖全局/应用代理设置">
      <Segmented block aria-label="账户代理策略" options={[
        { value: 'default', label: '跟随系统默认' },
        { value: 'direct', label: '强制直连' },
        { value: 'custom', label: '独立代理' },
      ]} />
    </Form.Item>
    {mode === 'custom' && (
      <Form.Item label="独立代理地址" name="proxy_url"
        rules={required('请填写独立代理地址')}
        extra="支持 http://、https://、socks5://，多条换行将按顺序回退">
        <Input.TextArea autoSize={{ minRows: 2, maxRows: 4 }} autoComplete="off" spellCheck={false}
          placeholder="http://127.0.0.1:10809" />
      </Form.Item>
    )}
  </>;
}

function ManualFields({ app, account }) {
  return <>
    <Form.Item label="账户名称" name="name" rules={required('请输入账户名称')}>
      <Input maxLength={60} autoComplete="off" />
    </Form.Item>
    <Form.Item label="凭据" name="credential" rules={account ? [] : required('请输入凭据')}>
      <Input.TextArea autoSize={{ minRows: 3, maxRows: 6 }} autoComplete="off" spellCheck={false}
        placeholder={account ? '留空不修改' : app.credential_placeholder} />
    </Form.Item>
    {app.device_id && <Form.Item label="设备 ID" name="device_id"><Input placeholder="可选" /></Form.Item>}
    <ProxyFields />
    <Collapse size="small" items={[{
      key: 'headers', label: '附加请求头', children: <Form.Item name="headers" noStyle>
        <Input.TextArea aria-label="附加请求头" rows={3} autoComplete="off" spellCheck={false} placeholder='{"Header": "value"}' />
      </Form.Item>,
    }]} />
  </>;
}

function RelayKeyFields({ app, account }) {
  return <>
    <SiteField />
    <Form.Item name="api_key" label={account ? 'API Key（留空不修改）' : 'API Key'}
      dependencies={['base_url']} validateFirst rules={[
        ...(!account ? required('请输入 API Key') : []), rule(keyError),
        ({ getFieldValue }) => rule((value) => account && !value &&
          getFieldValue('base_url')?.trim().replace(/\/+$/, '') !== account.profile.base_url && '修改站点地址时请重新填写 API Key'),
      ]}>
      <Input.Password placeholder={account ? '留空不修改' : 'sk-...'} autoComplete="off" spellCheck={false} />
    </Form.Item>
    <Form.Item name="name" label="账户名称" rules={required('请输入账户名称')}>
      <Input maxLength={60} autoComplete="off" placeholder={app.short} />
    </Form.Item>
    <ProxyFields />
  </>;
}

function RelayFields({ app }) {
  const sub = app.id === 'sub2api';
  const label = sub ? '邮箱' : '用户名或邮箱';
  return <>
    <SiteField />
    <Form.Item name="username" label={label} normalize={sub ? cleanEmail : undefined} validateFirst
      rules={[...required(`请输入${label}`), { max: 200, message: `${label}最多 200 个字符` }, ...(sub ? [rule(emailError)] : [])]}>
      <Input autoComplete="username" inputMode={sub ? 'email' : 'text'} spellCheck={false} autoCapitalize="none"
        placeholder={sub ? 'name@example.com' : undefined} />
    </Form.Item>
    <Form.Item name="password" label="密码" rules={[...required('请输入密码'), { max: 500, message: '密码最多 500 个字符' }]}>
      <Input.Password autoComplete="current-password" />
    </Form.Item>
  </>;
}

function manualPayload(values, account, app) {
  const body = { name: values.name.trim() };
  if (!account) body.app = app.id;
  if (values.credential?.trim()) body.credential = values.credential.trim();
  if (values.device_id?.trim()) body.device_id = values.device_id.trim();
  if (values.headers?.trim()) {
    let headers;
    try { headers = JSON.parse(values.headers); } catch { throw new Error('请求头格式错误'); }
    if (!headers || typeof headers !== 'object' || Array.isArray(headers)) throw new Error('请求头应为 JSON 对象');
    body.extra_headers = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k, String(v)]));
  }
  if (!body.credential && (body.extra_headers || body.device_id)) throw new Error('修改设备 ID 或请求头时请填写凭据');
  if (values.proxy_mode) body.proxy_mode = values.proxy_mode;
  if (values.proxy_mode === 'custom') body.proxy_url = (values.proxy_url || '').trim();
  return body;
}

export default function AccountEditor({ apps, account, initialApp, onClose, onSaved }) {
  const { message } = AntApp.useApp();
  const startingApp = apps.find((item) => item.id === (account?.app || (initialApp === 'all' ? apps[0]?.id : initialApp))) || apps[0];
  const [appId, setAppId] = useState(startingApp?.id);
  const [mode, setMode] = useState(() => account
    ? (startingApp?.login_mode === 'relay' ? 'relay-key' : 'manual')
    : (startingApp?.login_mode === 'relay' ? 'relay-key' : startingApp?.login_mode === 'manual' ? 'manual' : 'login'));
  const [busy, setBusy] = useState(false);
  const [session, setSession] = useState(null);
  const [error, setError] = useState('');
  const [keyChoice, setKeyChoice] = useState(null);
  const [keySubmitting, setKeySubmitting] = useState(false);
  const [keyError, setKeyError] = useState('');
  const [form] = Form.useForm();
  const { sm } = Grid.useBreakpoint();
  const app = apps.find((item) => item.id === appId) || startingApp;
  const relay = app?.login_mode === 'relay';
  const manualOnly = app?.login_mode === 'manual';
  const manual = mode === 'manual' || manualOnly;
  const relayKey = relay && mode === 'relay-key';
  const finished = useRef(false);
  const carried = useRef(null);
  const savedRef = useRef(onSaved);
  savedRef.current = onSaved;

  function chooseApp(id) {
    if (id === appId) return;
    const next = apps.find((item) => item.id === id);
    form.resetFields();
    setAppId(id);
    setMode(next?.login_mode === 'relay' ? 'relay-key' : next?.login_mode === 'manual' ? 'manual' : 'login');
    if (next?.default_base_url) form.setFieldValue('base_url', next.default_base_url);
    setSession(null);
    setError('');
  }

  function switchMode(next) {
    const { name, base_url } = form.getFieldsValue();
    carried.current = { name, base_url };
    form.resetFields();
    setMode(next);
    setError('');
  }

  useEffect(() => {
    if (!carried.current) return;
    form.setFieldsValue(carried.current);
    carried.current = null;
  }, [mode, form]);

  function finish(result) {
    if (finished.current) return;
    const updated = result.updated ?? !!account;
    if (result.account?.key_sync_error) message.warning(`登录成功，${result.account.key_sync_error}。可在账户详情中重试。`);
    else if (result.mode === 'relay' && !result.keys?.length) message.info('登录成功，站点没有可用 Key。创建后可在账户详情中同步。');
    if (!account && result.keys?.length) {
      setKeyChoice({
        account: result.account,
        keys: result.keys,
        selected: result.keys.filter((item) => item.bound).map((item) => item.id),
        updated,
      });
      return;
    }
    finished.current = true;
    savedRef.current(result.account, updated);
  }

  function finishKeyChoice(saveSelection) {
    if (!keyChoice || keySubmitting) return;
    if (!saveSelection) {
      finished.current = true;
      savedRef.current(keyChoice.account, keyChoice.updated);
      return;
    }
    setKeySubmitting(true);
    setKeyError('');
    api(`/api/accounts/${keyChoice.account.id}/relay-keys`, {
      method: 'POST', body: { key_ids: keyChoice.selected },
    }).then((result) => {
      finished.current = true;
      savedRef.current(result.account, keyChoice.updated);
    }).catch((err) => setKeyError(err.message)).finally(() => setKeySubmitting(false));
  }

  useEffect(() => {
    if (!session?.id || session.status !== 'pending') return;
    let stopped = false;
    let timer;
    async function poll() {
      try {
        const { login } = await api(`/api/login/${session.id}`);
        if (stopped) return;
        if (login.status === 'success') finish(login);
        else if (login.status === 'pending') timer = setTimeout(poll, 1800);
        else setSession(login);
      } catch (err) {
        if (stopped) return;
        if (/过期|不存在/.test(err.message)) setSession({ ...session, status: 'error', message: err.message });
        else timer = setTimeout(poll, 2500);
      }
    }
    timer = setTimeout(poll, 1500);
    return () => { stopped = true; clearTimeout(timer); };
  }, [session?.id, session?.status]);

  function cancel() {
    if (busy) return;
    if (!session) { onClose(); return; }
    if (session.id) api(`/api/login/${session.id}/cancel`, { method: 'POST' }).catch(() => {});
    setSession(null);
    setError('');
    form.resetFields();
  }

  async function submit(values) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      if (manual) {
        const result = await api(account ? `/api/accounts/${account.id}` : '/api/accounts', {
          method: account ? 'PATCH' : 'POST', body: manualPayload(values, account, app),
        });
        finish(result);
      } else if (relayKey) {
        const body = {
          name: values.name.trim(),
          base_url: values.base_url.trim(),
          proxy_mode: values.proxy_mode || 'default',
        };
        if (body.proxy_mode === 'custom') body.proxy_url = (values.proxy_url || '').trim();
        if (!account) body.app = app.id;
        if (values.api_key?.trim()) body.api_key = values.api_key.trim();
        const result = await api(account ? `/api/accounts/${account.id}` : '/api/accounts', {
          method: account ? 'PATCH' : 'POST', body,
        });
        finish(result);
      } else if (relay) {
        const result = await api('/api/login/relay', { method: 'POST', body: {
          app: app.id, username: values.username.trim(), base_url: values.base_url.trim(), password: values.password,
        } });
        finish(result.login);
      } else {
        const callback = session?.status === 'pending' && session.mode === 'callback';
        const { login } = await api(callback ? `/api/login/${session.id}/callback` : '/api/login/start', {
          method: 'POST', body: callback ? { callback_url: values.callback_url.trim() } : { app: app.id },
        });
        if (login.status === 'success') finish(login);
        else setSession(login);
      }
    } catch (err) {
      if (err.field && Object.hasOwn(values, err.field)) {
        form.setFields([{ name: err.field, errors: [err.message] }]);
        requestAnimationFrame(() => form.scrollToField(err.field, { focus: true }));
      } else setError(err.message);
    }
    finally { setBusy(false); }
  }

  if (keyChoice) {
    return (
      <Modal open centered className="panel-modal" width={500} title="选择绑定 API Key"
        onCancel={() => finishKeyChoice(false)} closable={!keySubmitting} keyboard={!keySubmitting}
        footer={
          <Flex justify="space-between" gap={8}>
            <Button onClick={() => finishKeyChoice(false)} disabled={keySubmitting}>使用默认</Button>
            <Button type="primary" loading={keySubmitting} onClick={() => finishKeyChoice(true)}>完成绑定</Button>
          </Flex>
        }>
        <Flex vertical gap={12}>
          <Alert type={keyChoice.account.key_sync_error ? 'warning' : 'success'} showIcon
            message={keyChoice.account.key_sync_error ? '同步失败，显示上次保存的 Key' : `登录成功，已获取 ${keyChoice.keys.length} 个可用 Key`} />
          <Typography.Text type="secondary">可多选，未勾选时默认绑定第一个。关闭窗口保留当前绑定。</Typography.Text>
          <Flex vertical gap={8} className="relay-key-list">
            {keyChoice.keys.map((item) => (
              <Checkbox key={item.id} checked={keyChoice.selected.includes(item.id)}
                onChange={(event) => setKeyChoice((prev) => ({
                  ...prev,
                  selected: event.target.checked
                    ? [...prev.selected, item.id]
                    : prev.selected.filter((id) => id !== item.id),
                }))}>
                <Flex component="span" align="center" gap={8} wrap>
                  <span>{item.name}</span>
                  {item.group && item.group !== item.name && <Typography.Text type="secondary">{item.group}</Typography.Text>}
                  <Tag bordered={false}>{item.hint}</Tag>
                  {item.multiplier != null && <span className="model-factor">{item.multiplier}×</span>}
                </Flex>
              </Checkbox>
            ))}
          </Flex>
          {keyError && <Alert type="error" showIcon message={keyError} />}
        </Flex>
      </Modal>
    );
  }

  const primary = account ? '保存' : manual ? '添加账户' : relayKey ? '验证并添加' : relay ? '登录并导入' :
    session?.status === 'error' ? '重试' : session ? '导入' : '一键登录';
  const waiting = session?.status === 'pending';
  const manualToggle = !account && !manualOnly && (!relay || mode !== 'relay-password');
  return (
    <Modal open centered className="panel-modal" title={session ? <AppLabel app={app} /> : account ? '编辑账户' : '添加账户'}
      width={session ? 420 : 620} onCancel={cancel} closable={!busy} maskClosable={!busy}
      footer={
        <Flex align="center" justify="space-between" gap={8}>
          {account || session ? <Button onClick={cancel} disabled={busy}>{session ? '返回' : '取消'}</Button> :
            manualToggle ? <Button type="text" disabled={busy} onClick={() => switchMode(mode === 'manual'
              ? (relay ? 'relay-key' : 'login') : 'manual')}>
              {mode === 'manual' ? (relay ? '返回 API Key' : '返回登录') : (relay ? '使用 JSON 凭据' : '手动填写凭据')}
            </Button> : <span />}
          {(!waiting || session.mode === 'callback') && <Button type="primary" loading={busy} onClick={form.submit}
            icon={primary === '一键登录' && sm ? <LoginOutlined aria-hidden /> : undefined}>{primary}</Button>}
        </Flex>
      }>
      <Form layout="vertical" form={form}
        initialValues={{
          name: account?.name,
          base_url: account?.profile?.base_url || startingApp?.default_base_url || '',
          proxy_mode: account?.profile?.proxy_mode || 'default',
          proxy_url: account?.profile?.proxy_url || '',
        }}
        onFinish={submit} scrollToFirstError={{ focus: true }} onValuesChange={() => setError('')}
        disabled={busy} preserve={false} requiredMark={false} autoComplete="off">
        {session ? waiting ? <>
          <Flex vertical align="center" gap={12} className="authorization">
            <Image preview={false} src={`/api/login/${session.id}/qr.svg`} alt="授权二维码" width={180} height={180} />
            {session.user_code && (
              <Typography.Text copyable={{ text: session.user_code }}>授权码：{session.user_code}</Typography.Text>
            )}
            <Button href={session.auth_url} target="_blank" rel="noopener noreferrer" icon={<ExportOutlined aria-hidden />}>打开授权页</Button>
            <Flex align="center" gap={8} role="status"><Spin size="small" />等待授权</Flex>
          </Flex>
          {session.mode === 'callback' && <Form.Item name="callback_url" label="回调链接" tooltip={session.callback_hint}
            rules={required('请粘贴回调链接')}><Input placeholder="http://127.0.0.1:17388/authorize?..." /></Form.Item>}
        </> : <Alert type="error" message={session.message || '登录失败'} showIcon /> : <>
          {account ? <Form.Item label="应用"><AppLabel app={app} /></Form.Item> : manual || relay ? (
            <Form.Item>
              <Select value={appId} aria-label="选择应用" options={appOptions(apps)} showSearch
                filterOption={(input, option) => String(option?.value || '').toLowerCase().includes(input.toLowerCase())
                  || apps.find((x) => x.id === option?.value)?.name.toLowerCase().includes(input.toLowerCase())}
                virtual={false} onChange={chooseApp} />
            </Form.Item>
          ) :
            <Row gutter={[8, 8]} role="group" aria-label="选择应用" className="app-picker">
              {apps.map((item) => (
                <Col key={item.id} xs={12} sm={8}>
                  <Button block className="app-choice" aria-pressed={app.id === item.id}
                    color={app.id === item.id ? 'primary' : 'default'} variant="outlined"
                    onClick={() => chooseApp(item.id)}>
                    <AppIcon app={item} size={sm ? 28 : 24} />
                    <Flex component="span" vertical align="start" gap={2}>
                      <span>{item.short}</span><span className="choice-region">{item.region}</span>
                    </Flex>
                  </Button>
                </Col>
              ))}
            </Row>}
          {relay && app.id !== 'voapi' && !account && !manual && <Form.Item label="添加方式">
            <Segmented block aria-label="中转站添加方式" value={mode} onChange={switchMode}
              options={[{ value: 'relay-key', label: '仅 API Key' }, { value: 'relay-password', label: '账号密码登录' }]} />
          </Form.Item>}
          {manual ? <ManualFields app={app} account={account} /> :
            relay ? (relayKey ? <RelayKeyFields app={app} account={account} /> : <RelayFields app={app} />) : null}
        </>}
        {error && <Alert type="error" showIcon message={error} />}
      </Form>
    </Modal>
  );
}
