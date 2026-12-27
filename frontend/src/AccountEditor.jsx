import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, App as AntApp, Button, Checkbox, Col, Collapse, Empty, Flex, Form, Grid, Image,
  Input, Modal, Row, Segmented, Select, Spin, Typography,
} from 'antd';
import { ArrowLeftOutlined, ExportOutlined, LoginOutlined, SearchOutlined } from '@ant-design/icons';
import { AppIcon, AppLabel } from './shared';
import RelayKeyTags from './RelayKeyTags';
import OpenAIOfficialFields from './OpenAIOfficialFields';
import { canEnterOpenAIKey, isLegacyRelay, isOfficialOpenAI, officialAccountPayload, pickerApps } from './openaiAccount.mjs';
import { batchCredentialName, credentialButtonLabel, parseCredentialEntries } from './credentialBatch.mjs';
import { ProxySelect } from './proxyTags';
import { api as rawApi } from './api';

const required = (message) => [{ required: true, whitespace: true, message }];
const defaultAccountName = (app) => String(app?.short || app?.name || '账户').trim().slice(0, 60) || '账户';
const rule = (check) => ({
  validator: (_, value) => {
    const error = check(value);
    return error ? Promise.reject(new Error(error)) : Promise.resolve();
  },
});

const EMAIL_RE = /^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i;
const CONTROL_RE = /[\x00-\x1f\x7f]/;
const cleanEmail = (value) => value?.replace(/[\u200b-\u200d\ufeff]/g, '').replace(/＠/g, '@').replace(/[。．]/g, '.');

function siteError(value) {
  const text = (value || '').trim();
  if (!text) return null;
  if (text.length > 500 || CONTROL_RE.test(text) || /[\s\\?#]/.test(text) || (/\:\/\//.test(text) && !/^https?:\/\//i.test(text))) return '站点地址格式无效';
  let parsed;
  try { parsed = new URL(/^https?:\/\//i.test(text) ? text : `https://${text}`); } catch { return '站点地址格式无效'; }
  if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname) return '请填写有效的 http:// 或 https:// 站点地址';
  if (parsed.username || parsed.password) return '站点地址不能包含账户密码';
  if (parsed.port === '0' || !parsed.hostname.includes('.') && !parsed.hostname.startsWith('[') ||
      /^(?:localhost\.?$|.*\.localhost\.?$|0\.|10\.|127\.|169\.254\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.|\[(?:::1\]|f[cd]|fe[89ab]))/i.test(parsed.hostname)) {
    return '请填写公网中转站地址';
  }
  return null;
}

function keyError(value) {
  const text = (value || '').trim().replace(/^Bearer\s+/i, '');
  if (!text) return null;
  if (/\s/.test(text) || CONTROL_RE.test(text)) return 'API Key 不能包含空格或控制字符';
  if (text.length > 512) return 'API Key 过长';
  if (!/^[!-~]{8,512}$/.test(text) || text.includes('*') || text.includes('...')) return '请输入完整的 API Key';
  return null;
}

function emailError(value) {
  const text = cleanEmail(value || '').trim();
  return text && (!EMAIL_RE.test(text) || /^\.|\.\.|\.@|\.\d+$/.test(text)) ? '邮箱格式不正确' : null;
}

function loginModeMeta(app) {
  if (isOfficialOpenAI(app)) return { label: '订阅 / API Key', category: 'official', color: 'blue' };
  const loginMode = app.login_mode;
  if (loginMode === 'qr') return { label: '一键扫码登录', category: 'oauth', color: 'blue' };
  if (loginMode === 'callback') return { label: '一键回调登录', category: 'oauth', color: 'cyan' };
  if (loginMode === 'relay') return { label: 'API Key / 密码登录', category: 'relay', color: 'purple' };
  return { label: 'Cookie / 凭据', category: 'manual', color: 'default' };
}

function SiteField() {
  return <Form.Item name="base_url" label="站点地址" validateFirst rules={[...required('请输入站点地址'), rule(siteError)]}>
    <Input placeholder="https://example.com" autoComplete="off" spellCheck={false} inputMode="url" />
  </Form.Item>;
}

function ProxyField({ proxies = [], app, isNew = false }) {
  const required = isNew && app?.region === '国际';
  return <Form.Item label="代理节点" name="proxy_id"
    rules={required ? [{required:true,message:proxies.length?'请选择代理节点':'暂无可用节点，请联系超管配置代理'}] : []}>
    <ProxySelect proxies={proxies} aria-label="代理节点" placeholder={required?'请选择代理节点':'不选即直连'} />
  </Form.Item>;
}

function ManualFields({ app, account, proxies, credentialCount = 0 }) {
  const fallbackName = defaultAccountName(app);
  return <>
    {!account && app.login_mode === 'manual' && (
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 14 }}
        message={`${app.short} 暂未提供公开 OAuth 一键登录接口`}
        description="请先在官网登录并复制浏览器会话 Cookie 或 AK/SK 凭据粘贴到下方。"
        action={app.login_url ? (
          <Button size="small" icon={<ExportOutlined aria-hidden />} href={app.login_url} target="_blank" rel="noopener noreferrer">
            打开官网
          </Button>
        ) : null}
      />
    )}
    <Form.Item label={account ? '账户名称' : '账户名称（选填）'} name="name" rules={account ? required('请输入账户名称') : []}>
      <Input maxLength={60} autoComplete="off" placeholder={account ? fallbackName : `留空默认 ${fallbackName}`} />
    </Form.Item>
    <Form.Item label="凭据" name="credential" rules={account ? [] : required('请输入凭据')}>
      <Input.TextArea autoSize={{ minRows: 3, maxRows: 6 }} autoComplete="off" spellCheck={false}
        placeholder={account ? '留空不修改' : app.credential_placeholder} />
    </Form.Item>
    {!account && <Typography.Text type="secondary" style={{ display: 'block', marginTop: -12, marginBottom: 12 }}>
      {credentialCount > 1
        ? `已检测到 ${credentialCount} 个凭据，将按行依次导入并自动为账户名称追加序号。`
        : '支持粘贴多行凭据，每行一个；检测到多条时将依次导入。'}
    </Typography.Text>}
    {app.device_id && <Form.Item label="设备 ID" name="device_id"><Input placeholder="可选" /></Form.Item>}
    <ProxyField proxies={proxies} app={app} isNew={!account} />
    <Collapse size="small" items={[{
      key: 'headers', label: '附加请求头', children: <Form.Item name="headers" noStyle>
        <Input.TextArea aria-label="附加请求头" rows={3} autoComplete="off" spellCheck={false} placeholder='{"Header": "value"}' />
      </Form.Item>,
    }]} />
  </>;
}

function RelayKeyFields({ app, account, proxies }) {
  const fallbackName = defaultAccountName(app);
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
    <Form.Item name="name" label={account ? '账户名称' : '账户名称（选填）'} rules={account ? required('请输入账户名称') : []}>
      <Input maxLength={60} autoComplete="off" placeholder={account ? fallbackName : `留空默认 ${fallbackName}`} />
    </Form.Item>
    <ProxyField proxies={proxies} app={app} isNew={!account} />
  </>;
}

function RelayFields({ app, proxies }) {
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
    <ProxyField proxies={proxies} app={app} isNew />
  </>;
}

function manualPayload(values, account, app) {
  const body = { name: values.name?.trim() || account?.name || defaultAccountName(app) };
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
  body.proxy_id = (values.proxy_id || '').trim();
  return body;
}

function defaultModeForApp(item) {
  if (!item) return 'login';
  if (isOfficialOpenAI(item)) return 'official';
  if (item.login_mode === 'relay') return 'relay-key';
  if (item.login_mode === 'manual') return 'manual';
  return 'login';
}

export default function AccountEditor({ host, apps, account, initialApp, proxies = [], onBack, onClose, onSaved }) {
  const [consent, setConsent] = useState(false);
  const api = (path, opts = {}) => rawApi(path, host && consent
    ? { ...opts, headers: { ...opts.headers, 'x-hosting-consent': '1' } }
    : opts);
  const { message, modal } = AntApp.useApp();
  const startingApp = apps.find((item) => item.id === (account?.app || (initialApp === 'all' ? apps[0]?.id : initialApp))) || apps[0];
  const [step, setStep] = useState(() => (account ? 'configure' : 'pick'));
  const [appId, setAppId] = useState(startingApp?.id);
  const [mode, setMode] = useState(() => (account
    ? (startingApp?.login_mode === 'relay' ? 'relay-key' : 'manual')
    : defaultModeForApp(startingApp)));
  const [openaiKind, setOpenaiKind] = useState(() => (
    account?.app === 'openai'
      ? (account?.profile?.official_auth_mode === 'chatgpt_oauth' ? 'oauth' : 'api_key')
      : 'oauth'
  ));
  const [openaiOauthMode, setOpenaiOauthMode] = useState('login');
  const [search, setSearch] = useState('');
  const [category, setCategory] = useState('all');
  const [showLegacy, setShowLegacy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [session, setSession] = useState(null);
  const [keyChoice, setKeyChoice] = useState(null);
  const [keySubmitting, setKeySubmitting] = useState(false);
  const [form] = Form.useForm();
  const { sm } = Grid.useBreakpoint();
  const app = apps.find((item) => item.id === appId) || startingApp;
  const official = isOfficialOpenAI(app);
  const officialOauth = official && openaiKind === 'oauth';
  const secureBrowser = typeof window !== 'undefined' && window.location.protocol === 'https:' && window.isSecureContext === true;
  const officialAllowed = canEnterOpenAIKey(app, typeof window === 'undefined' ? null : window);
  const allowOfficialRename = Boolean(account);
  const relay = !official && app?.login_mode === 'relay';
  const manualOnly = app?.login_mode === 'manual';
  const oauth = app?.login_mode === 'qr' || app?.login_mode === 'callback';
  const manual = mode === 'manual' || manualOnly;
  const relayKey = relay && mode === 'relay-key';
  const selectedProxy = Form.useWatch('proxy_id', form);
  const credentialValue = Form.useWatch('credential', form);
  const credentialInputActive = !account && ((official && officialOauth && openaiOauthMode === 'import') || manual);
  const credentialEntries = useMemo(
    () => (credentialInputActive ? parseCredentialEntries(credentialValue) : []),
    [credentialInputActive, credentialValue],
  );
  const credentialCount = credentialEntries.length;
  const needsProxy = !account && !session && (
    (!official && app?.region === '国际') || (officialOauth && proxies.length > 0)
  );
  const finished = useRef(false);
  const carried = useRef(null);
  const savedRef = useRef(onSaved);
  savedRef.current = onSaved;

  const filteredApps = useMemo(() => pickerApps(apps, search, showLegacy)
    .filter((item) => category === 'all' || loginModeMeta(item).category === category),
    [apps, search, category, showLegacy]);
  const legacyCount = apps.filter(isLegacyRelay).length;
  const categoryOptions = [
    { value: 'all', label: `全部 (${apps.length})` },
    ...(apps.some(isOfficialOpenAI) ? [{ value: 'official', label: '官方 API' }] : []),
    { value: 'oauth', label: '一键登录' },
    { value: 'relay', label: '中转站' },
    { value: 'manual', label: 'Cookie / 凭据' },
  ];

  function pickApp(id) {
    setConsent(false);
    const next = apps.find((item) => item.id === id);
    if (!next) return;
    form.resetFields();
    setAppId(id);
    setMode(defaultModeForApp(next));
    setOpenaiKind('oauth');
    setOpenaiOauthMode('login');
    setSession(null);
    setStep('configure');
    requestAnimationFrame(() => {
      form.setFieldsValue({
        name: '',
        base_url: next.default_base_url || '',
        proxy_id: next.region === '国际' || next.id === 'openai' ? proxies[0]?.id || '' : '',
      });
    });
  }

  function changeOpenAIKind(next) {
    if (busy) return;
    setOpenaiKind(next);
    setOpenaiOauthMode('login');
    form.setFieldsValue({ api_key: undefined, credential: undefined, callback_url: undefined });
    if (next === 'oauth' && !form.getFieldValue('proxy_id') && proxies[0]?.id) {
      form.setFieldValue('proxy_id', proxies[0].id);
    }
  }

  function changeOpenAIOauthMode(next) {
    if (busy) return;
    setOpenaiOauthMode(next);
    form.setFieldsValue({ credential: undefined, callback_url: undefined });
  }

  async function startOfficialOAuth() {
    if (busy || !account) return;
    setBusy(true);
    try {
      const values = form.getFieldsValue();
      const proxy_id = (values.proxy_id || account?.profile?.proxy_id || '').trim();
      const { login: result } = await api('/api/login/start', {
        method: 'POST',
        body: { app: 'openai', account_id: account.id, proxy_id: proxy_id || undefined, name: values.name?.trim() || undefined },
      });
      if (result.status === 'success') finish(result);
      else setSession(result);
    } catch (err) {
      message.error(err.message);
    } finally {
      setBusy(false);
    }
  }

  function goBack() {
    if (busy) return;
    if (session) {
      if (session.id) api(`/api/login/${session.id}/cancel`, { method: 'POST' }).catch(() => {});
      setSession(null);
      return;
    }
    if (account && onBack) {
      onBack();
      return;
    }
    if (!account && step === 'configure') {
      form.resetFields();
      setStep('pick');
    }
  }

  function closeModal() {
    if (busy) return;
    if (session?.id) api(`/api/login/${session.id}/cancel`, { method: 'POST' }).catch(() => {});
    onClose();
  }

  function switchMode(next) {
    const { name, base_url, proxy_id, dots_enabled } = form.getFieldsValue();
    carried.current = { name, base_url: base_url || app?.default_base_url || '', proxy_id: proxy_id || '', dots_enabled };
    form.resetFields();
    setMode(next);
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
    else if (result.mode === 'relay' && !result.keys?.length) message.info('登录成功，站点没有可用 API Key。创建后可在账户详情中同步。');
    if (!account && !result.account?.pending && result.keys?.length) {
      if (!result.account?.key_sync_error) message.success(`已获取 ${result.keys.length} 个可用 API Key`);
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
    api(`/api/accounts/${keyChoice.account.id}/relay-keys`, {
      method: 'POST', body: { key_ids: keyChoice.selected },
    }).then((result) => {
      finished.current = true;
      savedRef.current(result.account, keyChoice.updated);
    }).catch((err) => message.error(err.message)).finally(() => setKeySubmitting(false));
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

  function showBatchFailures(title, failed) {
    modal.warning({
      title,
      okText: '知道了',
      content: (
        <div>
          {failed.map((item) => (
            <div key={item.line}>第 {item.line} 行：{item.message}</div>
          ))}
        </div>
      ),
    });
  }

  async function importCredentialEntry(values, entry, name) {
    const nextValues = { ...values, name, credential: entry };
    if (official) {
      const payloadValues = officialAllowed ? nextValues : { ...nextValues, dots_enabled: undefined };
      const payload = officialAccountPayload(payloadValues, false, { kind: 'oauth' });
      if (!officialAllowed && (!allowOfficialRename || payload.credential || Object.hasOwn(payload, 'proxy_id'))) {
        throw new Error('当前管理入口不接收 ChatGPT 订阅凭据');
      }
      const result = await api('/api/accounts', { method: 'POST', body: payload });
      return result.account;
    }
    if (manual) {
      const result = await api('/api/accounts', { method: 'POST', body: manualPayload(nextValues, null, app) });
      return result.account;
    }
    throw new Error('当前模式不支持批量导入');
  }

  async function submitCredentialBatch(values, entries) {
    const baseName = String(values.name || '').trim()
      || (official ? (officialOauth ? 'ChatGPT' : 'OpenAI API') : defaultAccountName(app));
    const created = [];
    const failed = [];
    let nextName = 1;
    for (let index = 0; index < entries.length; index += 1) {
      let account = null;
      let lastError = null;
      for (let attempt = 0; attempt < 500; attempt += 1) {
        const name = batchCredentialName(baseName, nextName);
        try {
          account = await importCredentialEntry(values, entries[index], name);
          nextName += 1;
          lastError = null;
          break;
        } catch (err) {
          lastError = err;
          if (err?.field === 'name' && /同名/.test(err.message || '')) {
            nextName += 1;
            continue;
          }
          break;
        }
      }
      if (account) created.push(account);
      else failed.push({ line: index + 1, message: lastError?.message || '导入失败' });
    }
    if (!created.length) {
      const error = new Error(failed.length === 1 ? failed[0].message : `全部 ${failed.length} 个凭据导入失败`);
      error.batchFailures = failed;
      throw error;
    }
    finished.current = true;
    savedRef.current(created[created.length - 1], false, created);
    if (failed.length) {
      showBatchFailures(`已依次导入 ${created.length} 个，失败 ${failed.length} 个`, failed);
    } else {
      message.success(`已依次导入 ${created.length} 个账户`);
    }
  }

  async function submit(values) {
    if (busy || (host && !consent)) return;
    setBusy(true);
    try {
      const batchMode = !account && ((official && officialOauth && openaiOauthMode === 'import') || manual);
      const entries = batchMode ? parseCredentialEntries(values.credential) : [];
      if (entries.length > 1) {
        await submitCredentialBatch(values, entries);
        return;
      }
      if (official) {
        if (officialOauth) {
          const callback = session?.status === 'pending' && session.mode === 'callback';
          if (callback) {
            const { login: result } = await api(`/api/login/${session.id}/callback`, {
              method: 'POST', body: { callback_url: values.callback_url.trim() },
            });
            if (result.status === 'success') finish(result);
            else setSession(result);
          } else if (!account && openaiOauthMode === 'login') {
            const proxy_id = (values.proxy_id || '').trim();
            const { login: result } = await api('/api/login/start', {
              method: 'POST',
              body: {
                app: 'openai', name: values.name?.trim() || undefined, proxy_id: proxy_id || undefined,
                ...(officialAllowed && typeof values.dots_enabled === 'boolean' ? { dots_enabled: values.dots_enabled } : {}),
              },
            });
            if (result.status === 'success') finish(result);
            else setSession(result);
          } else {
            const payloadValues = officialAllowed ? values : { ...values, dots_enabled: undefined };
            const payload = officialAccountPayload(payloadValues, Boolean(account), { kind: 'oauth', account });
            if (!officialAllowed && (!allowOfficialRename || payload.credential || Object.hasOwn(payload, 'proxy_id'))) {
              throw new Error('当前管理入口不接收 ChatGPT 订阅凭据');
            }
            const result = await api(account ? `/api/accounts/${account.id}` : '/api/accounts', {
              method: account ? 'PATCH' : 'POST', body: payload,
            });
            finish(result);
          }
        } else {
          const payloadValues = officialAllowed ? values : { ...values, dots_enabled: undefined };
          const payload = officialAccountPayload(payloadValues, Boolean(account), {account});
          if (!officialAllowed && (!allowOfficialRename || payload.api_key || Object.hasOwn(payload, 'proxy_id'))) throw new Error('当前管理入口不接收官方项目 API Key');
          const result = await api(account ? `/api/accounts/${account.id}` : '/api/accounts', {
            method: account ? 'PATCH' : 'POST', body: payload,
          });
          finish(result);
        }
      } else if (manual) {
        const result = await api(account ? `/api/accounts/${account.id}` : '/api/accounts', {
          method: account ? 'PATCH' : 'POST', body: manualPayload(values, account, app),
        });
        finish(result);
      } else if (relayKey) {
        const body = {
          name: values.name?.trim() || account?.name || defaultAccountName(app),
          base_url: values.base_url.trim(),
          proxy_id: (values.proxy_id || '').trim(),
        };
        if (!account) body.app = app.id;
        if (values.api_key?.trim()) body.api_key = values.api_key.trim();
        const result = await api(account ? `/api/accounts/${account.id}` : '/api/accounts', {
          method: account ? 'PATCH' : 'POST', body,
        });
        finish(result);
      } else if (relay) {
        const result = await api('/api/login/relay', { method: 'POST', body: {
          app: app.id, username: values.username.trim(), base_url: values.base_url.trim(), password: values.password, proxy_id: values.proxy_id || undefined,
        } });
        finish(result.login);
      } else {
        const callback = session?.status === 'pending' && session.mode === 'callback';
        const { login } = await api(callback ? `/api/login/${session.id}/callback` : '/api/login/start', {
          method: 'POST',
          body: callback
            ? { callback_url: values.callback_url.trim() }
            : { app: app.id, proxy_id: (values.proxy_id || '').trim() || undefined },
        });
        if (login.status === 'success') finish(login);
        else setSession(login);
      }
    } catch (err) {
      if (err.batchFailures) {
        showBatchFailures(`有 ${err.batchFailures.length} 个凭据导入失败`, err.batchFailures);
      } else if (err.field && Object.hasOwn(values, err.field)) {
        form.setFields([{ name: err.field, errors: [err.message] }]);
        requestAnimationFrame(() => form.scrollToField(err.field, { focus: true }));
      } else message.error(err.message);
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
          <Typography.Text type="secondary">点击 Tag 可多选，未选择时默认绑定第一个；关闭窗口保留当前绑定。</Typography.Text>
          <RelayKeyTags keys={keyChoice.keys} selected={keyChoice.selected} disabled={keySubmitting}
            fallbackIcon={app?.icon} label="选择绑定 API Key"
            onChange={(selected) => setKeyChoice((prev) => ({ ...prev, selected }))} />
        </Flex>
      </Modal>
    );
  }

  const canGoBack = (!account && (step === 'configure' || !!session)) || (Boolean(account) && Boolean(onBack));
  const waiting = session?.status === 'pending';
  const callbackSession = waiting && session.mode === 'callback';
  const basePrimary = callbackSession ? (officialOauth ? '完成授权' : '导入') :
    account ? '保存' : official ? (officialOauth ? (openaiOauthMode === 'login' ? '一键登录' : '导入订阅账户') : '添加官方账户') :
      manual ? '添加账户' : relayKey ? '验证并添加' : relay ? '登录并导入' :
        session?.status === 'error' ? '重试' : session ? '导入' : '一键登录';
  const primary = credentialButtonLabel(basePrimary, credentialCount);

  const modalTitle = canGoBack ? (
    <Flex align="center" gap={8}>
      <Button type="text" size="small" icon={<ArrowLeftOutlined aria-hidden />} disabled={busy}
        aria-label={account ? '返回账户详情' : session ? '返回上一步' : '返回选择应用'} onClick={goBack}>
        返回
      </Button>
      {account && <span>编辑账户</span>}
      <AppLabel app={app} size={account ? 20 : undefined} />
    </Flex>
  ) : account ? (
    <Flex align="center" gap={8}>
      <span>编辑账户</span>
      <AppLabel app={app} size={20} />
    </Flex>
  ) : '选择要添加的应用';

  return (
    <Modal open centered className="panel-modal" title={modalTitle}
      width={session ? 440 : step === 'pick' ? 720 : 580}
      onCancel={closeModal} closable={!busy} maskClosable={!busy}
      footer={step === 'pick' ? null : (
        <Flex align="center" justify="space-between" gap={8}>
          <Button onClick={canGoBack ? goBack : closeModal} disabled={busy}>
            {canGoBack ? '返回' : '取消'}
          </Button>
          {(!waiting || session.mode === 'callback') && (
            <Button type="primary" loading={busy} disabled={(host && !consent) || (official && !officialAllowed && !allowOfficialRename) || (needsProxy && !proxies.some(p=>p.id===selectedProxy))} onClick={form.submit}
              icon={primary === '一键登录' && sm ? <LoginOutlined aria-hidden /> : undefined}>
              {primary}
            </Button>
          )}
        </Flex>
      )}>
      {step === 'pick' ? (
        <Flex vertical gap={12}>
          <Flex gap={8} wrap align="center">
            <Input
              allowClear
              prefix={<SearchOutlined aria-hidden />}
              placeholder={`搜索 ${apps.length} 个平台`}
              aria-label="搜索应用"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              style={{ flex: 1, minWidth: 200 }}
            />
            {sm ? (
              <Segmented aria-label="按登录方式筛选应用" value={category} onChange={setCategory} options={categoryOptions} />
            ) : (
              <Select aria-label="按登录方式筛选应用" value={category} onChange={setCategory}
                options={categoryOptions} style={{ width: '100%' }} />
            )}
          </Flex>
          {!search.trim() && legacyCount > 0 && (category === 'all' || category === 'relay') && (
            <Button type="link" size="small" style={{ alignSelf: 'flex-start', padding: 0 }}
              aria-expanded={showLegacy} onClick={() => setShowLegacy((v) => !v)}>
              {showLegacy ? '收起其他兼容中转' : `其他兼容中转（${legacyCount}）`}
            </Button>
          )}
          {filteredApps.length ? (
            <Row gutter={[8, 8]} role="list" aria-label="选择应用" className="app-picker">
              {filteredApps.map((item) => {
                const meta = loginModeMeta(item);
                return (
                  <Col key={item.id} xs={12} sm={8} role="listitem">
                    <Button block className="app-choice"
                      title={item.name}
                      variant="outlined" color="default"
                      onClick={() => pickApp(item.id)}>
                      <AppIcon app={item} size={sm ? 28 : 24} />
                      <Flex component="span" vertical align="start" gap={2} style={{ minWidth: 0, flex: 1 }}>
                        <Typography.Text strong ellipsis style={{ maxWidth: '100%', fontSize: 13 }}>{item.short}</Typography.Text>
                        <Flex component="span" align="center" gap={4} wrap>
                          <span className="choice-region">{item.region}</span>
                          <span className="choice-region" style={{ color: meta.category === 'oauth' ? '#2855c5' : undefined }}>
                            · {meta.label}
                          </span>
                        </Flex>
                      </Flex>
                    </Button>
                  </Col>
                );
              })}
            </Row>
          ) : (
            <Empty description="没有匹配的应用" image={Empty.PRESENTED_IMAGE_SIMPLE} />
          )}
        </Flex>
      ) : (
        <Form layout="vertical" form={form}
          initialValues={{
            name: account?.name,
            base_url: account?.profile?.base_url || app?.default_base_url || '',
            proxy_id: account?.profile?.proxy_id || (!account && (app?.region === '国际' || (isOfficialOpenAI(app) && openaiKind === 'oauth')) ? proxies[0]?.id : '') || '',
            dots_enabled: Boolean(account?.profile?.dots_enabled),
          }}
          onFinish={submit} scrollToFirstError={{ focus: true }} 
          disabled={busy} preserve={false} requiredMark={false} autoComplete="off">
          {official ? <OpenAIOfficialFields key={account?.id || appId} editing={Boolean(account)}
            allowed={officialAllowed} canRename={allowOfficialRename} browserSecure={secureBrowser} validateKey={rule(keyError)}
            kind={openaiKind} onKindChange={changeOpenAIKind}
            oauthMode={openaiOauthMode} onOauthModeChange={changeOpenAIOauthMode}
            account={account} proxies={proxies} session={session} credentialCount={credentialCount}
            onStartOAuth={startOfficialOAuth} oauthStarting={busy} /> : session ? waiting ? <>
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
            {!account && oauth && (
              <Form.Item label="添加方式">
                <Segmented block aria-label="添加方式" value={mode} onChange={switchMode} options={[
                  { value: 'login', label: app.login_mode === 'callback' ? '一键回调登录' : '一键扫码 / OAuth 登录' },
                  { value: 'manual', label: '手动填写凭据' },
                ]} />
              </Form.Item>
            )}
            {!account && relay && (
              <Form.Item label="添加方式">
                <Segmented block aria-label="中转站添加方式" value={mode} onChange={switchMode} options={[
                  { value: 'relay-key', label: '仅 API Key' },
                  ...(app.id !== 'voapi' ? [{ value: 'relay-password', label: '账户密码登录' }] : []),
                  { value: 'manual', label: 'JSON 凭据' },
                ]} />
              </Form.Item>
            )}
            {!account && oauth && mode === 'login' ? (
              <Flex vertical gap={14}>
                <Alert
                  type="info"
                  showIcon
                  message={`点击下方「一键登录」发起 ${app.short} 官方授权`}
                  description={app.login_mode === 'callback'
                    ? '将生成官方授权链接与二维码，完成登录后粘贴回调地址即可自动导入账户。'
                    : '将生成官方授权二维码（或设备授权码），扫码确认后自动轮询并导入账户。'}
                />
                <ProxyField proxies={proxies} app={app} isNew />
              </Flex>
            ) : manual ? <ManualFields app={app} account={account} proxies={proxies} credentialCount={credentialCount} /> :
              relay ? (relayKey ? <RelayKeyFields app={app} account={account} proxies={proxies} /> : <RelayFields app={app} proxies={proxies} />) : null}
          </>}
          {host && !session && (
            <Checkbox checked={consent} disabled={busy} onChange={e=>setConsent(e.target.checked)} style={{marginTop:16}}>
              我有权托管所选账户，同意平台读取额度、审核和测试。通过审核后可供其他用户调用并消耗额度，平台收取 {host.fee}% 手续费。
            </Checkbox>
          )}
        </Form>
      )}
    </Modal>
  );
}
