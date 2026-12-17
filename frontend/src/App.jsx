import React, { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, App as AntApp, Avatar, Button, Card, Divider, Drawer, Empty, Flex, Grid, Layout, Menu, Result, Skeleton, Spin, Tooltip, Typography,
} from 'antd';
import {
  AppstoreOutlined, AuditOutlined, ClusterOutlined, GiftOutlined, KeyOutlined,
  MenuFoldOutlined, MenuOutlined, MenuUnfoldOutlined, PlusOutlined, SettingOutlined, TagOutlined, TeamOutlined, UserOutlined, WalletOutlined,
} from '@ant-design/icons';
import { api, consumeSSE, setUnauthorizedHandler } from './api';
import { DEFAULT_PROMPT, fmtOD } from './shared';
import { AnimatedNumber, useWalletLive } from './wallet';
import { AccountCard, Tools } from './Dashboard';
import { useModels } from './Models';
import AuthView from './AuthView';
import ErrorBoundary, { lazyWithRetry } from './ErrorBoundary';

const AccountDetail = lazyWithRetry(() => import('./AccountDetail'));
const ConnectionTest = lazyWithRetry(() => import('./ConnectionTest'));
const AccountEditor = lazyWithRetry(() => import('./AccountEditor'));
const Settings = lazyWithRetry(() => import('./Settings'));
const ProfilePage = lazyWithRetry(() => import('./ProfilePage').then((m) => ({ default: m.ProfilePage })));
const KeysPage = lazyWithRetry(() => import('./KeysPage').then((m) => ({ default: m.KeysPage })));
const LogsPage = lazyWithRetry(() => import('./LogsPage').then((m) => ({ default: m.LogsPage })));
const RedeemPage = lazyWithRetry(() => import('./RedeemPage').then((m) => ({ default: m.RedeemPage })));
const AdminRedeemPage = lazyWithRetry(() => import('./AdminRedeemPage').then((m) => ({ default: m.AdminRedeemPage })));
const AdminGroupsPage = lazyWithRetry(() => import('./AdminGroupsPage').then((m) => ({ default: m.AdminGroupsPage })));
const UserPermissions = lazyWithRetry(() => import('./UserPermissions'));

const pages = [
  { key: 'accounts', icon: <AppstoreOutlined aria-hidden />, label: '可用账户' },
  { key: 'profile', icon: <UserOutlined aria-hidden />, label: '个人中心' },
  { key: 'keys', icon: <KeyOutlined aria-hidden />, label: 'API Key 管理' },
  { key: 'logs', icon: <AuditOutlined aria-hidden />, label: '日志记录' },
  { key: 'redeem', icon: <GiftOutlined aria-hidden />, label: 'OD币兑换' },
];
const adminPages = [
  { key: 'admin-settings', icon: <SettingOutlined aria-hidden />, label: '系统设置' },
  { key: 'admin-groups', icon: <ClusterOutlined aria-hidden />, label: '分组管理' },
  { key: 'admin-users', icon: <TeamOutlined aria-hidden />, label: '用户管理' },
  { key: 'admin-logs', icon: <AuditOutlined aria-hidden />, label: '全局日志' },
  { key: 'admin-redeem', icon: <TagOutlined aria-hidden />, label: '兑换码管理' },
];
const pageTitles = Object.fromEntries([...pages, ...adminPages].map(({ key, label }) => [key, label]));
const brand = <Flex align="center" gap={10} className="console-brand">
  <img src="/static/icons/odai-logo.png" width={32} height={32} alt="" />ODAI
</Flex>;
const headerContainer = (trigger) => trigger.closest('header') || trigger.parentElement;

function hasPermission(user, perm) {
  if (!user) return false;
  if (user.role === 'superadmin') return true;
  return Array.isArray(user.permissions) && user.permissions.includes(perm);
}

function useDashboard(enabled, active) {
  const [data, setData] = useState(null);
  const [status, setStatus] = useState(null);
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const current = useRef(null);
  const wasActive = useRef(active);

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
      current.current?.abort();
      current.current = null;
      return undefined;
    }
    refresh();
    return () => {
      current.current?.abort();
      current.current = null;
    };
  }, [enabled, refresh]);

  useEffect(() => {
    if (enabled && active && !wasActive.current) refresh();
    wasActive.current = active;
    if (!enabled || !active) return undefined;
    const update = () => { if (!document.hidden && !current.current) refresh(); };
    const timer = setInterval(update, 10000);
    document.addEventListener('visibilitychange', update);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', update);
    };
  }, [enabled, active, refresh]);
  return { data, status, error, refresh, refreshing };
}

export default function ODAIApp() {
  const { message } = AntApp.useApp();
  const { lg: desktop, sm } = Grid.useBreakpoint();
  const [collapsed, setCollapsed] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const pageTitle = useRef(null);
  useEffect(() => { if (desktop) setDrawerOpen(false); }, [desktop]);
  const [auth, setAuth] = useState({ loading: true, user: null, hasUsers: true, authConfig: null });
  const [activePage, setActivePage] = useState('accounts');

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
    setDrawerOpen(false);
    setActivePage('accounts');
    setAuth((prev) => ({ ...prev, loading: false, user: null }));
    loadAuth();
  }, [loadAuth]);
  useEffect(() => {
    setUnauthorizedHandler(handleUnauthorized);
    return () => setUnauthorizedHandler(null);
  }, [handleUnauthorized]);

  const user = auth.user;
  const isSuperadmin = user?.role === 'superadmin';
  const canRead = hasPermission(user, 'accounts:read');
  const canCreate = hasPermission(user, 'accounts:create');
  const canUpdate = hasPermission(user, 'accounts:update');
  const canDelete = hasPermission(user, 'accounts:delete');
  const canExecute = hasPermission(user, 'accounts:execute');
  const canManageSettings = hasPermission(user, 'settings:manage');
  const canManageUsers = hasPermission(user, 'users:manage');
  const canManageKeys = hasPermission(user, 'keys:manage');
  const canManageAccount = canUpdate || canDelete || canExecute;

  const updateBalance = useCallback((bal) => setAuth((prev) => prev.user && prev.user.balance_od !== bal
    ? { ...prev, user: { ...prev.user, balance_od: bal } } : prev), []);
  const walletLive = useWalletLive(user?.id, updateBalance, handleUnauthorized);
  const dashboardActive = ['accounts', 'admin-settings', 'admin-groups'].includes(activePage);
  const { data, status, error, refresh, refreshing } = useDashboard(Boolean(user && canRead), dashboardActive);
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
  const { catalogs, load, loadBalance, remember } = useModels(accounts, appById, dashboardActive);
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
    try { await api('/api/auth/logout', { method: 'POST' }); }
    catch (err) { message.error(err.message); return; }
    setPanel(null);
    setDrawerOpen(false);
    clearFilters();
    setActivePage('accounts');
    setAuth((prev) => ({ ...prev, loading: false, user: null, hasUsers: true }));
    message.success('已退出登录');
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
    if (canExecute && account?.id && !panel.id && data.settings.auto_test_after_add &&
        (appById.get(account.app)?.login_mode !== 'relay' || account.key_bound)) run(account, 'test', { auto: true });
  }

  const compact = desktop && collapsed;
  const menuItems = useMemo(() => {
    const visiblePages = pages.filter(({ key }) => key !== 'keys' || canManageKeys);
    const section = (label, children) => compact ? children : [{ type: 'group', label, children }];
    return [
      ...section('工作空间', visiblePages),
      ...(isSuperadmin ? [{ type: 'divider' }, ...section('系统管理', adminPages)] : []),
    ];
  }, [compact, isSuperadmin, canManageKeys]);

  function navigate(key) {
    setDrawerOpen(false);
    setActivePage(key);
    window.scrollTo(0, 0);
    requestAnimationFrame(() => pageTitle.current?.focus({ preventScroll: true }));
  }
  const menu = <nav aria-label="主导航" className="console-nav">
    <Menu mode="inline" inlineIndent={16} selectedKeys={[activePage]} items={menuItems}
      onClick={({ key }) => navigate(key)} />
  </nav>;
  const toggleLabel = desktop ? (collapsed ? '展开侧栏' : '收起侧栏') : '打开导航';
  const ToggleIcon = desktop ? (collapsed ? MenuUnfoldOutlined : MenuFoldOutlined) : MenuOutlined;
  const role = isSuperadmin ? '超级管理员' : '普通用户';
  const balance = Number(user?.balance_od || 0);
  const headerBalance = (value) => {
    if (!sm && Math.abs(value) >= 10000) return value.toLocaleString('zh-CN', { notation: 'compact', maximumFractionDigits: 2 });
    return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };

  const renderAccountsView = () => {
    if (!canRead) {
      return <Result status="403" title="暂无查看权限" subTitle="请联系超级管理员为您分配查看权限" />;
    }
    if (!data) {
      return error ? (
        <Result status="warning" title="加载失败" subTitle={error}
          extra={<Button loading={refreshing} onClick={() => refresh(true)}>重试</Button>} />
      ) : <Card aria-busy="true"><Skeleton title={false} active avatar paragraph={{ rows: 4 }} /></Card>;
    }
    return (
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
    );
  };

  const renderMainContent = () => {
    if (auth.loading) return <Spin fullscreen delay={150} />;
    if (!user) return null;
    if (activePage === 'accounts') return renderAccountsView();
    return (
      <ErrorBoundary onReset={() => setActivePage('accounts')}>
        <Suspense fallback={<Card aria-busy="true"><Skeleton active title={false} paragraph={{ rows: 6 }} /></Card>}>
          {activePage === 'profile' && (
            <ProfilePage
              user={user}
              avatarLibrary={auth.authConfig?.avatar_library || []}
              avatarCount={auth.authConfig?.avatar_choice_count || 6}
              onUserUpdated={(updated) => setAuth((prev) => ({ ...prev, user: updated }))}
              onLogout={logout}
              canManageKeys={canManageKeys} onNavigate={navigate} wallet={walletLive}
            />
          )}
          {activePage === 'keys' && canManageKeys && <KeysPage isSuperadmin={isSuperadmin} />}
          {activePage === 'logs' && <LogsPage isAdminView={false} isSuperadmin={isSuperadmin} />}
          {activePage === 'redeem' && <RedeemPage onBalanceChanged={updateBalance} />}
          {activePage === 'admin-settings' && isSuperadmin && data && canManageSettings && (
            <Settings
              embedded
              data={data}
              catalogs={catalogs}
              user={user}
              canManageUsers={canManageUsers}
              onClose={() => setActivePage('accounts')}
              tools={<Tools data={data} selected={selected} onFilter={setFilter} query={query} onQuery={setQuery}
                batch={batch} onBatch={runAll} refreshing={refreshing} onClose={() => setActivePage('accounts')}
                onRefresh={() => { refresh(true); accounts.forEach((a) => load(a.id, true)); }} />}
              onSaved={() => { refresh(); loadAuth(); }}
            />
          )}
          {activePage === 'admin-groups' && isSuperadmin && <AdminGroupsPage accounts={accounts} gateway={data?.settings.gateway} onSaved={refresh} />}
          {activePage === 'admin-users' && isSuperadmin && <UserPermissions asPage currentUserId={user?.id} onBalanceChanged={updateBalance} />}
          {activePage === 'admin-logs' && isSuperadmin && <LogsPage isAdminView isSuperadmin />}
          {activePage === 'admin-redeem' && isSuperadmin && <AdminRedeemPage />}
        </Suspense>
      </ErrorBoundary>
    );
  };

  return (
    <Layout className="shell">
      {user && (
        <Layout.Header className="app-header">
          {desktop && <div className={`brand-slot${collapsed ? ' compact' : ''}`}>
            {collapsed ? <img src="/static/icons/odai-logo.png" alt="ODAI" width={32} height={32} /> : brand}
          </div>}
          <Flex align="center" gap={12} className="page-heading">
            <Button type="text" icon={<ToggleIcon aria-hidden />} aria-label={toggleLabel} title={toggleLabel}
              aria-expanded={desktop ? !collapsed : drawerOpen}
              onClick={() => desktop ? setCollapsed(!collapsed) : setDrawerOpen(true)} />
            <h1 ref={pageTitle} tabIndex={-1}>{pageTitles[activePage]}</h1>
          </Flex>
          <Flex align="center" className="header-account" gap={sm ? 14 : 8}>
            <Tooltip getPopupContainer={headerContainer} title={`账户余额 ${fmtOD(balance)} OD · 点击前往兑换`}>
              <Button type="text" className="wallet-link" onClick={() => navigate('redeem')}>
                <span className="wallet-orb" aria-hidden="true"><WalletOutlined /></span>
                <span className="wallet-copy">
                  <span className="wallet-caption">OD币余额</span>
                  <span className="wallet-amount"><AnimatedNumber value={balance} formatter={headerBalance} /><small>OD</small></span>
                </span>
                <span className="sr-only">前往兑换</span>
                <span className={`wallet-live${walletLive.connected ? ' is-live' : ''}`} aria-hidden="true" />
              </Button>
            </Tooltip>
            {sm && <Divider type="vertical" />}
            <Tooltip getPopupContainer={headerContainer} title={sm ? '进入个人中心' : `${user.username} · ${role}`}>
              <Button type="text" className="profile-link" aria-label={`${user.username} ${role} 进入个人中心`}
                onClick={() => navigate('profile')}>
                <Avatar size={32} alt="" src={user.avatar || undefined} icon={<UserOutlined aria-hidden />} />
                {sm && <Flex component="span" vertical align="start" className="profile-info">
                  <Typography.Text strong ellipsis>{user.username}</Typography.Text>
                  <Typography.Text type="secondary">{role}</Typography.Text>
                </Flex>}
              </Button>
            </Tooltip>
          </Flex>
        </Layout.Header>
      )}
      <Layout hasSider={!!user && !!desktop}>
        {user && (desktop ? (
          <Layout.Sider className="app-sider" theme="light" width={216} collapsedWidth={72} collapsed={collapsed} trigger={null}>
            {menu}
          </Layout.Sider>
        ) : (
          <Drawer title={brand} open={drawerOpen} placement="left" width="min(280px, 86vw)" rootClassName="console-drawer"
            styles={{ body: { padding: 0, background: '#fff' } }} onClose={() => setDrawerOpen(false)}>{menu}</Drawer>
        ))}
        <Layout.Content className="dashboard" aria-label="ODAI 控制台">
          {!user && <h1 className="sr-only">ODAI</h1>}
          <div id="feedback" role="status" aria-live="polite" aria-relevant="additions text" />
          {renderMainContent()}
        </Layout.Content>
      </Layout>

      {!auth.loading && !user && <AuthView
        open
        hasUsers={auth.hasUsers}
        authConfig={auth.authConfig}
        onAuth={(loggedInUser) => {
          setAuth((prev) => ({ ...prev, loading: false, user: loggedInUser, hasUsers: true }));
          loadAuth();
        }}
      />}

      <ErrorBoundary modal onReset={close}>
        <Suspense fallback={<Spin fullscreen delay={150} />}>
          {panel?.type === 'editor' && (panel.id ? canUpdate : canCreate) && <AccountEditor apps={apps} account={detail} initialApp={selected}
            proxies={data?.settings?.proxies || []}
            onBack={panel.fromDetail && detail ? () => openAccount(detail, 'overview') : null}
            onClose={close} onSaved={saved} />}
          {panel?.type === 'detail' && detail && appById.get(detail.app) && data?.settings && canManageAccount && <AccountDetail key={detail.id} account={detail}
            app={appById.get(detail.app)} initialTab={panel.tab} stream={streams[detail.id]} settings={data.settings}
            catalog={catalogs[detail.id]} onReload={(changed) => load(detail.id, true, changed)}
            canUpdate={canUpdate} canDelete={canDelete} canExecute={canExecute} canBill={isSuperadmin}
            onClose={close} onEdit={() => setPanel({ type: 'editor', id: detail.id, fromDetail: true })} onTest={(model) => openAccount(detail, 'test', model)} onRun={run} onRefresh={refresh} />}
          {panel?.type === 'test' && detail && appById.get(detail.app) && data?.settings && canExecute && <ConnectionTest key={detail.id} account={detail} app={appById.get(detail.app)}
            prompt={detail.rules?.test?.prompt || testPrompt} stream={streams[detail.id]} outcome={panel.outcome} onClose={close}
            icons={data.settings.model_icons} initialModel={panel.model || detail.rules?.test?.model}
            catalog={catalogs[detail.id]} onReload={(changed) => load(detail.id, true, changed)}
            onManageKeys={canUpdate ? () => openAccount(detail, 'overview') : null}
            onReset={() => openAccount(detail, 'test')} onStart={(options) => run(detail, 'test', options)} />}
        </Suspense>
      </ErrorBoundary>
    </Layout>
  );
}
