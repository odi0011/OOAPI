import React, { useEffect, useRef, useState } from 'react';
import {
  Alert, App as AntApp, Button, Checkbox, Col, Collapse, Flex, Form, Grid, Image, Input, Modal, Row, Segmented, Select, Spin, Tag, Typography,
} from 'antd';
import { LoginOutlined, ExportOutlined } from '@ant-design/icons';
import { AppIcon, AppLabel, appOptions } from './shared';
import { api } from './api';

const required = (message) => [{ required: true, whitespace: true, message }];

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
    <Collapse size="small" items={[{
      key: 'headers', label: '附加请求头', children: <Form.Item name="headers" noStyle>
        <Input.TextArea aria-label="附加请求头" rows={3} autoComplete="off" spellCheck={false} placeholder='{"Header": "value"}' />
      </Form.Item>,
    }]} />
  </>;
}

function RelayKeyFields({ app, account }) {
  return <>
    <Form.Item name="base_url" label="站点地址" rules={required('请输入站点地址')}>
      <Input placeholder="https://" autoComplete="off" spellCheck={false} />
    </Form.Item>
    <Form.Item name="api_key" label={account ? 'API Key（留空不修改）' : 'API Key'}
      rules={account ? [] : required('请输入 API Key')}>
      <Input.Password placeholder={account ? '留空不修改' : 'sk-...'} autoComplete="off" spellCheck={false} />
    </Form.Item>
    <Form.Item name="name" label="账户名称" rules={required('请输入账户名称')}>
      <Input maxLength={60} autoComplete="off" placeholder={app.short} />
    </Form.Item>
  </>;
}

function RelayFields({ app }) {
  const label = app.id === 'sub2api' ? '邮箱' : '用户名或邮箱';
  return <>
    <Form.Item name="base_url" label="站点地址" rules={required('请输入站点地址')}>
      <Input placeholder="https://" autoComplete="off" />
    </Form.Item>
    <Form.Item name="username" label={label} rules={required(`请输入${label}`)}>
      <Input autoComplete="username" />
    </Form.Item>
    <Form.Item name="password" label="密码" rules={required('请输入密码')}>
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
  return body;
}

export default function AccountEditor({ apps, account, initialApp, onClose, onSaved }) {
  const { message } = AntApp.useApp();
  const startingApp = apps.find((item) => item.id === (account?.app || (initialApp === 'all' ? apps[0]?.id : initialApp))) || apps[0];
  const [appId, setAppId] = useState(startingApp?.id);
  const [mode, setMode] = useState(() => account
    ? (startingApp?.login_mode === 'relay' ? 'relay-key' : 'manual')
    : (startingApp?.login_mode === 'relay' ? 'relay-key' : 'login'));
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
  const manual = mode === 'manual';
  const relayKey = relay && mode === 'relay-key';
  const finished = useRef(false);
  const savedRef = useRef(onSaved);
  savedRef.current = onSaved;

  function chooseApp(id) {
    if (id === appId) return;
    const next = apps.find((item) => item.id === id);
    form.resetFields();
    setAppId(id);
    setMode(next?.login_mode === 'relay' ? 'relay-key' : 'login');
    setSession(null);
    setError('');
  }

  function switchMode(next) {
    const values = form.getFieldsValue();
    form.resetFields();
    if (values.name || values.base_url) form.setFieldsValue({ name: values.name, base_url: values.base_url });
    setMode(next);
    setError('');
  }

  function finish(result) {
    if (finished.current) return;
    const updated = result.updated ?? !!account;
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
        const body = { name: values.name.trim(), base_url: values.base_url.trim() };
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
    } catch (err) { setError(err.message); }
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
          <Alert type="success" showIcon message="登录成功，已获取站点可用 API Key" />
          <Typography.Text type="secondary">可绑定多个 Key；不勾选或直接关闭时默认绑定第一个。</Typography.Text>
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
                  <Tag bordered={false}>{item.hint}</Tag>
                  {item.multiplier != null && <span className="model-factor">{item.multiplier}×</span>}
                </Flex>
              </Checkbox>
            ))}
          </Flex>
          {keyError && <Alert type="error" showIcon message={keyError} />}
          <Typography.Text type="secondary">默认使用第一个绑定的 Key 获取模型、余额和测试；可在账户详情中切换当前 Key 或调整绑定。</Typography.Text>
        </Flex>
      </Modal>
    );
  }

  const primary = account ? '保存' : manual ? '添加账户' : relayKey ? '验证并添加' : relay ? '登录并导入' :
    session?.status === 'error' ? '重试' : session ? '导入' : '一键登录';
  const waiting = session?.status === 'pending';
  const manualToggle = !account && (!relay || mode !== 'relay-password');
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
        initialValues={{ name: account?.name, base_url: account?.profile?.base_url || '' }}
        onFinish={submit} scrollToFirstError={{ focus: true }}
        disabled={busy} preserve={false} requiredMark={false} autoComplete="off">
        {session ? waiting ? <>
          <Flex vertical align="center" gap={12} className="authorization">
            <Image preview={false} src={`/api/login/${session.id}/qr.svg`} alt="授权二维码" width={180} height={180} />
            <Button href={session.auth_url} target="_blank" rel="noopener noreferrer" icon={<ExportOutlined aria-hidden />}>打开授权页</Button>
            <Flex align="center" gap={8} role="status"><Spin size="small" />等待授权</Flex>
          </Flex>
          {session.mode === 'callback' && <Form.Item name="callback_url" label="回调链接" tooltip={session.callback_hint}
            rules={required('请粘贴回调链接')}><Input placeholder="http://127.0.0.1:17388/authorize?..." /></Form.Item>}
        </> : <Alert type="error" message={session.message || '登录失败'} showIcon /> : <>
          {account ? <Form.Item label="应用"><AppLabel app={app} /></Form.Item> : manual || relay ? (
            <Form.Item>
              <Select value={appId} aria-label="选择应用" options={appOptions(apps)} virtual={false} onChange={chooseApp} />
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
          {relay && !account && !manual && <Form.Item label="添加方式">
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
