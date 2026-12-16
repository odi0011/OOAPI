import React, { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, App as AntApp, Avatar, Button, Card, Empty, Flex, FloatButton, Layout, Modal, Result, Skeleton, Spin, Tag, Tooltip,
} from 'antd';
import { KeyOutlined, LogoutOutlined, PlusOutlined, SettingOutlined, UserOutlined } from '@ant-design/icons';
import { api, consumeSSE, setUnauthorizedHandler } from './api';
import { DEFAULT_PROMPT } from './shared';
import { AccountCard, Tools } from './Dashboard';
import { useModels } from './Models';
import AuthView from './AuthView';
import AvatarPicker from './AvatarPicker';
import ErrorBoundary, { lazyWithRetry } from './ErrorBoundary';

const AccountDetail = lazyWithRetry(() => import('./AccountDetail'));
const ConnectionTest = lazyWithRetry(() => import('./ConnectionTest'));
const AccountEditor = lazyWithRetry(() => import('./AccountEditor'));
const Settings = lazyWithRetry(() => import('./Settings'));
const UserKeysModal = lazyWithRetry(() => import('./UserKeysModal'));

function hasPermission(user, perm) {
  if (!user) return false;
  if (user.role === 'superadmin') return true;
  return Array.isArray(user.permissions) && user.permissions.includes(perm);
}

function useDashboard(enabled) {
  const [data, setData] = useState(null);
  const [status, setStatus] = useState(null);
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const current = useRef(null);

  const refresh = useCallback(async (manual = false) => {
    if (!enabled) return;
    current.current?.abort();
    const controller = new AbortController();
    current.current = controller;
    const { signal } = controller;
    if (manual) setRefreshing(true);
    const timeout = setTimeout(() => controller.abort(), 15000);
    const [overview, history] = await Promise.allSettled([
      api('/api/overview', { signal }), api('/api/status', { signal }),
    ]);
    clearTimeout(timeout);
    if (controller !== current.current) return;
    current.current = null;
    setRefreshing(false);
    const reason = overview.reason || history.reason;
    if (reason?.status === 401) return;
    if (overview.status === 'fulfilled') setData(overview.value);
    if (history.status === 'fulfilled') setStatus(history.value);
    setError(reason?.name === 'AbortError' ? '请求超时' : reason?.message || '');
  }, [enabled]);

  useEffect(() => {
    if (!enabled) {
      setData(null);
      setStatus(null);
      setError('');
      return undefined;
    }
    refresh();
    const update = () => { if (!document.hidden && !current.current) refresh(); };
    const timer = setInterval(update, 10000);
    document.addEventListener('visibilitychange', update);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', update);
      current.current?.abort();
      current.current = null;
    };
  }, [enabled, refresh]);
  return { data, status, error, refresh, refreshing };
}

export default function ODAIApp() {
  const { message } = AntApp.useApp();
  const [auth, setAuth] = useState({ loading: true, user: null, hasUsers: true, authConfig: null });
  const [avatarModal, setAvatarModal] = useState(false);
  const [keysModal, setKeysModal] = useState(false);
  const [pickedAvatar, setPickedAvatar] = useState('');
  const [savingAvatar, setSavingAvatar] = useState(false);

  const loadAuth = useCallback(async () => {
    try {
      const res = await api('/api/auth/me');
      setAuth({
        loading: false,
        user: res.user || null,
        hasUsers: Boolean(res.has_users),
        authConfig: res.auth_config || null,
      });
    } catch {
      setAuth((prev) => ({ ...prev, loading: false, user: null }));
    }
  }, []);
  useEffect(() => { loadAuth(); }, [loadAuth]);
  const handleUnauthorized = useCallback(() => {
    setPanel(null);
    setAvatarModal(false);
    setKeysModal(false);
    setAuth((prev) => ({ ...prev, loading: false, user: null }));
    loadAuth();
  }, [loadAuth]);
  useEffect(() => {
    setUnauthorizedHandler(handleUnauthorized);
    return () => setUnauthorizedHandler(null);
  }, [handleUnauthorized]);

  const user = auth.user;
  const canRead = hasPermission(user, 'accounts:read');
  const canCreate = hasPermission(user, 'accounts:create');
  const canUpdate = hasPermission(user, 'accounts:update');
  const canDelete = hasPermission(user, 'accounts:delete');
  const canExecute = hasPermission(user, 'accounts:execute');
  const canManageSettings = hasPermission(user, 'settings:manage');
  const canManageUsers = hasPermission(user, 'users:manage');
  const canManageKeys = hasPermission(user, 'keys:manage');
  const canManageAccount = canUpdate || canDelete || canExecute;

  const { data, status, error, refresh, refreshing } = useDashboard(Boolean(user && canRead));
  const [filter, setFilter] = useState('all');
  const [query, setQuery] = useState('');
  const [panel, setPanel] = useState(null);
  const [streams, setStreams] = useState({});
  const [batch, setBatch] = useState(null);
  const active = useRef(new Set());
  const accounts = data?.accounts || [];
  const apps = data?.apps || [];
  const appById = useMemo(() => new Map(apps.map((app) => [app.id, app])), [apps]);
  const runsById = useMemo(() => new Map(status?.accounts.map((a) => [a.id, a])), [status]);
  const { catalogs, load, loadBalance, remember } = useModels(accounts, appById);
  const detail = accounts.find((a) => a.id === panel?.id);
  const selected = accounts.some((a) => a.app === filter) ? filter : 'all';
  const shown = accounts.filter((account) => {
    if (selected !== 'all' && account.app !== selected) return false;
    const app = appById.get(account.app);
    const fields = [account.name, app?.name, app?.short, account.profile?.nickname, account.profile?.email, account.profile?.uid];
    return fields.some((s) => String(s ?? '').toLowerCase().includes(query.trim().toLowerCase()));
  });
  const close = () => setPanel(null);
  const add = () => { if (canCreate) setPanel({ type: 'editor' }); };
  const edit = (account) => { if (canUpdate) setPanel({ type: 'editor', id: account.id }); };
  const settings = () => { if (canManageSettings) setPanel({ type: 'settings' }); };
  const clearFilters = () => { setFilter('all'); setQuery(''); };
  const openAccount = (account, tab, model) => {
    if (tab === 'test') {
      if (canExecute) setPanel({ type: 'test', id: account.id, model });
    } else if (canManageAccount) {
      setPanel({ type: 'detail', tab, id: account.id });
    }
  };
  const testPrompt = data?.settings.chat_prompt?.trim() || DEFAULT_PROMPT;

  async function logout() {
    try { await api('/api/auth/logout', { method: 'POST' }); } catch { /* ignore */ }
    setPanel(null);
    setAvatarModal(false);
    setAuth((prev) => ({ ...prev, loading: false, user: null, hasUsers: true }));
    message.success('已退出登录');
  }

  function openAvatarModal() {
    setPickedAvatar(user?.avatar || '');
    setAvatarModal(true);
  }

  async function saveAvatar() {
    if (!pickedAvatar || savingAvatar) return;
    setSavingAvatar(true);
    try {
      const res = await api('/api/auth/profile', { method: 'PATCH', body: { avatar: pickedAvatar } });
      setAuth((prev) => ({ ...prev, user: res.user }));
      setAvatarModal(false);
      message.success('头像已更新');
    } catch (err) {
      message.error(err.message);
    } finally {
      setSavingAvatar(false);
    }
  }

  async function run(account, kind, options = {}) {
    const { id } = account;
    if (active.current.has(id)) return;
    active.current.add(id);
    const test = kind === 'test';
    const model = options.model || account.profile?.selected_model || undefined;
    const path = `/api/accounts/${id}/${test ? 'chat' : 'run/checkin'}/stream`;
    const body = test ? { model, prompt: options.prompt || account.rules?.test?.prompt || testPrompt,
      mode: options.mode || 'regular', protocol: options.protocol } : undefined;
    const update = (fn) => setStreams((prev) => ({ ...prev, [id]: fn(prev[id]) }));
    update(() => ({ kind, ...body, text: '', status: test ? '正在连接…' : '签到中…' }));
    let outcome;
    let endpoint;
    try {
      const result = await consumeSSE(path, body, (event) => {
        if (event.type === 'start' && test) {
          endpoint = event.endpoint;
          update((s) => ({ ...s, model: event.model, endpoint }));
        }
        if (event.type === 'connected') update((s) => ({ ...s, connected: true }));
        if (event.type === 'progress') update((s) => ({ ...s, status: event.message }));
        if (event.type === 'delta' || event.type === 'chunk') {
          update((s) => ({ ...s, text: s.text + (event.text || '') }));
        }
      });
      if (test) {
        outcome = { ...body, ...result.chat, endpoint: result.run?.details?.endpoint || endpoint };
        if (outcome.model && body.mode === 'regular') remember(id, outcome.model);
      } else if (result.run) {
        const level = { failed: 'error', info: 'info' }[result.run.status] || 'success';
        message[level](result.run.message || '签到完成');
      }
    } catch (err) {
      if (test) outcome = { ...body, ...err.result?.chat, endpoint, status: 'failed', error: err.message };
      else message.error(err.message);
    } finally {
      if (outcome) {
        setPanel((current) => current?.type === 'test' && current.id === id ? { ...current, outcome } : current);
        if (outcome.error && options.auto) message.error(`${account.name} · ${outcome.error}`);
      }
      active.current.delete(id);
      update(() => undefined);
      if (!test || !outcome?.error) loadBalance(id, true);
      refresh();
    }
  }

  async function runAll(kind) {
    if (batch) return;
    setBatch(kind);
    try {
      const result = await api('/api/actions/run-all', { method: 'POST', body: { kind } });
      if (!result.started) message.info('暂无可执行账户');
      else {
        message.success(`已开始${kind === 'test' ? '测试' : '签到'} ${result.started} 个账户`);
        setTimeout(() => refresh(), 2000);
      }
    } catch (err) { message.error(err.message); }
    finally { setBatch(null); }
  }

  async function saved(account, updated) {
    close();
    if (!panel.id) clearFilters();
    message.success(updated ? '账户已更新' : '账户已添加');
    if (updated && account?.id) load(account.id, true, true);
    await refresh();
    if (account?.id && !panel.id && data.settings.auto_test_after_add &&
        (appById.get(account.app)?.login_mode !== 'relay' || account.key_bound)) run(account, 'test', { auto: true });
  }

  return (
    <Layout className="shell">
      <Layout.Content className="dashboard" aria-label="ODAI 账户面板">
        <h1 className="sr-only">ODAI</h1>
        <div id="feedback" role="status" aria-live="polite" aria-relevant="additions text" />
        {user && (
          <Flex justify="flex-end" align="center" gap={8} style={{ marginBottom: 16 }}>
            {canManageKeys && (
              <Button size="small" icon={<KeyOutlined aria-hidden />} onClick={() => setKeysModal(true)}>API 密钥</Button>
            )}
            <Tooltip title="点击修改头像">
              <Button
                type="text"
                size="small"
                aria-label="修改头像"
                onClick={openAvatarModal}
                style={{ height: 'auto', padding: '2px 6px' }}
              >
                <Flex align="center" gap={6}>
                  <Avatar size={26} alt={user.username} src={user.avatar || undefined} icon={<UserOutlined aria-hidden />} />
                  <span>{user.username}</span>
                  <Tag color={user.role === 'superadmin' ? 'blue' : 'default'} bordered={false} style={{ marginInlineEnd: 0 }}>
                    {user.role === 'superadmin' ? '超级管理员' : '普通用户'}
                  </Tag>
                </Flex>
              </Button>
            </Tooltip>
            <Button size="small" icon={<LogoutOutlined aria-hidden />} onClick={logout}>退出登录</Button>
          </Flex>
        )}
        {auth.loading || !user ? (
          <Card><Skeleton active avatar paragraph={{ rows: 4 }} /></Card>
        ) : !canRead ? (
          <Result status="403" title="暂无查看权限" subTitle="请联系超级管理员为您分配查看权限" />
        ) : !data ? error ? (
          <Result status="warning" title="加载失败" subTitle={error}
            extra={<Button loading={refreshing} onClick={() => refresh(true)}>重试</Button>} />
        ) : <Card><Skeleton active avatar paragraph={{ rows: 4 }} /></Card> : (
          <Flex vertical gap={16}>
            {error && <Alert showIcon type="warning" message={error} action={
              <Button size="small" loading={refreshing} onClick={() => refresh(true)}>重试</Button>
            } />}
            {(selected !== 'all' || query) && <Flex justify="space-between" align="center">
              <span>{appById.get(selected)?.short} {query} · {shown.length} 个账户</span>
              <Button size="small" onClick={clearFilters}>清空筛选</Button>
            </Flex>}
            {!shown.length && !!accounts.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的账户" />}
            {!accounts.length && !canCreate && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无账户" />}
            <div className="account-grid">
              {shown.map((account) => (
                <AccountCard key={account.id} account={account} app={appById.get(account.app)} today={data.today}
                  row={runsById.get(account.id)} stream={streams[account.id]} catalog={catalogs[account.id]}
                  icons={data.settings.model_icons} onReload={() => load(account.id, true)}
                  canManageAccount={canManageAccount} canExecute={canExecute}
                  onOpen={(tab, model) => openAccount(account, tab, model)} />
              ))}
              {canCreate && (
                <Button type="dashed" className="add-account" aria-label="添加账户" onClick={add} icon={<PlusOutlined aria-hidden />} />
              )}
            </div>
          </Flex>
        )}
      </Layout.Content>
      {user && data && canManageSettings && <FloatButton className="panel-actions" type="primary" aria-label="设置" tooltip="设置"
        icon={<SettingOutlined aria-hidden />} onClick={settings} />}
      <AuthView
        open={!auth.loading && !user}
        hasUsers={auth.hasUsers}
        authConfig={auth.authConfig}
        onAuth={(loggedInUser) => {
          setAuth((prev) => ({ ...prev, loading: false, user: loggedInUser, hasUsers: true }));
          loadAuth();
        }}
      />
      <Modal
        open={avatarModal && Boolean(user)}
        centered
        title="修改头像"
        okText="保存头像"
        confirmLoading={savingAvatar}
        onOk={saveAvatar}
        onCancel={() => setAvatarModal(false)}
        destroyOnHidden
      >
        <AvatarPicker
          library={auth.authConfig?.avatar_library || []}
          count={auth.authConfig?.avatar_choice_count || 6}
          value={pickedAvatar}
          onChange={setPickedAvatar}
          disabled={savingAvatar}
        />
      </Modal>
      <ErrorBoundary modal onReset={() => { close(); setKeysModal(false); }}>
        <Suspense fallback={<Spin fullscreen delay={150} />}>
          {panel?.type === 'editor' && (panel.id ? canUpdate : canCreate) && <AccountEditor apps={apps} account={detail} initialApp={selected}
            proxies={data?.settings?.proxies || []}
            onBack={panel.fromDetail && detail ? () => openAccount(detail, 'overview') : null}
            onClose={close} onSaved={saved} />}
          {panel?.type === 'detail' && detail && appById.get(detail.app) && data?.settings && canManageAccount && <AccountDetail key={detail.id} account={detail}
            app={appById.get(detail.app)} initialTab={panel.tab} stream={streams[detail.id]} settings={data.settings}
            catalog={catalogs[detail.id]} onReload={(changed) => load(detail.id, true, changed)}
            canUpdate={canUpdate} canDelete={canDelete} canExecute={canExecute}
            onClose={close} onEdit={() => setPanel({ type: 'editor', id: detail.id, fromDetail: true })} onTest={(model) => openAccount(detail, 'test', model)} onRun={run} onRefresh={refresh} />}
          {panel?.type === 'test' && detail && appById.get(detail.app) && data?.settings && canExecute && <ConnectionTest key={detail.id} account={detail} app={appById.get(detail.app)}
            prompt={detail.rules?.test?.prompt || testPrompt} stream={streams[detail.id]} outcome={panel.outcome} onClose={close}
            icons={data.settings.model_icons} initialModel={panel.model || detail.rules?.test?.model}
            catalog={catalogs[detail.id]} onReload={(changed) => load(detail.id, true, changed)}
            onManageKeys={canUpdate ? () => openAccount(detail, 'overview') : null}
            onReset={() => openAccount(detail, 'test')} onStart={(options) => run(detail, 'test', options)} />}
          {panel?.type === 'settings' && data && canManageSettings && <Settings data={data} catalogs={catalogs} onClose={close}
            user={user} canManageUsers={canManageUsers}
            tools={<Tools data={data} selected={selected} onFilter={setFilter} query={query} onQuery={setQuery}
              batch={batch} onBatch={runAll} refreshing={refreshing} onClose={close}
              onRefresh={() => { refresh(true); accounts.forEach((a) => load(a.id, true)); }} />}
            onSaved={() => { close(); refresh(); loadAuth(); }} />}
          {keysModal && user && canManageKeys && <UserKeysModal open={keysModal} onClose={() => setKeysModal(false)} />}
        </Suspense>
      </ErrorBoundary>
    </Layout>
  );
}
