import { applyResults, reconcileStatus } from './liveStatus.mjs';
import { useTestFeed, finishManual, HeaderTelemetry } from './TestLine';
import { canBindGroup } from './hostingReview.mjs';
import { appGroup } from './GroupIcon';
import { accountBalance } from './AccountFacts';
import { HoverDropdown, HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { HOVER_TIMING, createHoverTimer } from './hoverIntent.js';
import { SwapOutlined } from '@ant-design/icons';
import { accountStats, availability, matches, overall } from './accountFilterUtils';
import React, { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, App as AntApp, Avatar, Button, Card, Drawer, Empty, Flex, Grid, Input, Layout, Menu, Result, Skeleton, Spin,
} from 'antd';
import { MenuOutlined, PlusOutlined, UnorderedListOutlined, UserOutlined } from '@ant-design/icons';
import { api, consumeSSE, setUnauthorizedHandler } from './api';
import { AppIcon, DEFAULT_PROMPT } from './shared';
import { formatNumber } from './formatters.mjs';
import { useWalletLive } from './wallet';
import NumberTicker from './NumberTicker';
import { AccountCard, AccountSkeleton, Tools } from './Dashboard';
import { useModels } from './Models';
import ErrorBoundary, { lazyWithRetry } from './ErrorBoundary';
import { preloadLazy } from './lazyPreload';
import { ACCOUNT_INCREMENT, growLimit, incrementalSlice } from './pagination.mjs';

const loadHostingModule = () => import('./Hosting');
const lazyImports = {
  inbox: () => import('./Inbox'),
  accountFilters: () => import('./AccountFilters'),
  quickGroup: () => import('./GatewayAdmin').then(m => ({ default: m.GroupSettings })),
  start: () => import('./StartPage'),
  blackHole: () => import('./BlackHole'),
  accountDetail: () => import('./AccountDetail'),
  connectionTest: () => import('./ConnectionTest'),
  accountEditor: () => import('./AccountEditor'),
  settings: () => import('./Settings'),
  profile: () => import('./ProfilePage').then((m) => ({ default: m.ProfilePage })),
  keys: () => import('./KeysPage').then((m) => ({ default: m.KeysPage })),
  logs: () => import('./LogsPage').then((m) => ({ default: m.LogsPage })),
  community: () => import('./CommunityPage'),
  redeem: () => import('./RedeemPage').then((m) => ({ default: m.RedeemPage })),
  adminRedeem: () => import('./AdminRedeemPage').then((m) => ({ default: m.AdminRedeemPage })),
  adminGroups: () => import('./AdminGroupsPage').then((m) => ({ default: m.AdminGroupsPage })),
  userPermissions: () => import('./UserPermissions'),
  hosting: loadHostingModule,
  invite: () => loadHostingModule().then((m) => ({ default: m.Invite })),
  auth: () => import('./AuthView'),
};
const Inbox = lazyWithRetry(lazyImports.inbox);
const AccountFilters = lazyWithRetry(lazyImports.accountFilters);
const QuickGroup = lazyWithRetry(lazyImports.quickGroup);
const StartPage = lazyWithRetry(lazyImports.start);
const BlackHole = lazyWithRetry(lazyImports.blackHole);
const AccountDetail = lazyWithRetry(lazyImports.accountDetail);
const ConnectionTest = lazyWithRetry(lazyImports.connectionTest);
const AccountEditor = lazyWithRetry(lazyImports.accountEditor);
const Settings = lazyWithRetry(lazyImports.settings);
const ProfilePage = lazyWithRetry(lazyImports.profile);
const KeysPage = lazyWithRetry(lazyImports.keys);
const LogsPage = lazyWithRetry(lazyImports.logs);
const CommunityPage = lazyWithRetry(lazyImports.community);
const RedeemPage = lazyWithRetry(lazyImports.redeem);
const AdminRedeemPage = lazyWithRetry(lazyImports.adminRedeem);
const AdminGroupsPage = lazyWithRetry(lazyImports.adminGroups);
const UserPermissions = lazyWithRetry(lazyImports.userPermissions);
const Hosting = lazyWithRetry(lazyImports.hosting);
const Invite = lazyWithRetry(lazyImports.invite);
const AuthView = lazyWithRetry(lazyImports.auth);

const pageLoadingFallback = (
  <Card aria-busy="true" role="status" aria-label="正在加载页面">
    <Skeleton active title={false} paragraph={{ rows: 6 }} />
  </Card>
);

// Navigation intent preloads reuse the exact loader functions above.
// `start` also owns the lazy WebGL background; `accounts` owns the lazy
// filter/inbox widgets rendered outside the header on other routes.
const PAGE_LOADERS = {
  start: [lazyImports.start, lazyImports.blackHole],
  accounts: [lazyImports.accountFilters, lazyImports.inbox],
  hosting: lazyImports.hosting,
  'admin-accounts': lazyImports.hosting,
  profile: lazyImports.profile,
  keys: lazyImports.keys,
  logs: lazyImports.logs,
  'admin-logs': lazyImports.logs,
  community: lazyImports.community,
  redeem: lazyImports.redeem,
  'admin-settings': lazyImports.settings,
  'admin-groups': lazyImports.adminGroups,
  'admin-users': lazyImports.userPermissions,
  'admin-redeem': lazyImports.adminRedeem,
};

const NavIcon = ({ children, className = '', ...rest }) => (
  <span className={`nav-icon${className ? ` ${className}` : ''}`} aria-hidden="true" {...rest}>
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75"
      strokeLinecap="round" strokeLinejoin="round">
      {children}
    </svg>
  </span>
);

const navIcons = {
  start: (
    <NavIcon>
      <circle cx="12" cy="12" r="8.5" />
      <polygon points="10.2,10.2 15.6,8.4 13.8,13.8 8.4,15.6" />
    </NavIcon>
  ),
  accounts: (
    <NavIcon>
      <rect x="3.5" y="3.5" width="7" height="7" rx="1.8" />
      <rect x="13.5" y="3.5" width="7" height="7" rx="1.8" />
      <rect x="3.5" y="13.5" width="7" height="7" rx="1.8" />
      <rect x="13.5" y="13.5" width="7" height="7" rx="1.8" />
    </NavIcon>
  ),
  profile: (
    <NavIcon>
      <circle cx="12" cy="8.2" r="3.6" />
      <path d="M5 19.2c1.2-3.1 4-4.7 7-4.7s5.8 1.6 7 4.7" />
    </NavIcon>
  ),
  keys: (
    <NavIcon>
      <circle cx="8.2" cy="14.2" r="4.2" />
      <path d="M11.3 11.2 19 3.5" />
      <path d="M16.5 6l2.5 2.5" />
      <path d="M14.3 8.2l2 2" />
    </NavIcon>
  ),
  logs: (
    <NavIcon>
      <rect x="4.5" y="3.5" width="15" height="17" rx="2.4" />
      <path d="M8.5 8.5h7" />
      <path d="M8.5 12.2h7" />
      <path d="M8.5 15.9h4.5" />
    </NavIcon>
  ),
  community: <NavIcon><path d="m4 8 8-5 8 5-8 5z M4 12l8 5 8-5 M4 16l8 5 8-5" /></NavIcon>,
  redeem: (
    <NavIcon>
      <rect x="3.5" y="9" width="17" height="4" rx="1.2" />
      <path d="M5.5 13v6a1.8 1.8 0 0 0 1.8 1.8h9.4a1.8 1.8 0 0 0 1.8-1.8v-6" />
      <path d="M12 9v11.8" />
      <path d="M12 9H8.8a2.2 2.2 0 1 1 0-4.4C11.1 4.6 12 9 12 9Z" />
      <path d="M12 9h3.2a2.2 2.2 0 1 0 0-4.4C12.9 4.6 12 9 12 9Z" />
    </NavIcon>
  ),
  'admin-settings': (
    <NavIcon>
      <path d="M4 7h4" />
      <path d="M12 7h8" />
      <circle cx="10" cy="7" r="2" />
      <path d="M4 17h9" />
      <path d="M17 17h3" />
      <circle cx="15" cy="17" r="2" />
      <path d="M4 12h11" />
      <path d="M19 12h1" />
      <circle cx="17" cy="12" r="2" />
    </NavIcon>
  ),
  'admin-groups': (
    <NavIcon>
      <rect x="8.8" y="3.5" width="6.4" height="5" rx="1.5" />
      <rect x="3.5" y="15.5" width="6.2" height="5" rx="1.5" />
      <rect x="14.3" y="15.5" width="6.2" height="5" rx="1.5" />
      <path d="M12 8.5V12m0 0H6.6v3.5M12 12h5.4v3.5" />
    </NavIcon>
  ),
  'admin-users': (
    <NavIcon>
      <circle cx="9.2" cy="8.5" r="3.2" />
      <path d="M3.5 19c.9-2.8 3.1-4.3 5.7-4.3s4.8 1.5 5.7 4.3" />
      <circle cx="16.4" cy="9.4" r="2.3" />
      <path d="M16.5 14.9c1.9.3 3.4 1.5 4 3.6" />
    </NavIcon>
  ),
  'admin-logs': (
    <NavIcon>
      <rect x="3.5" y="4.5" width="17" height="15" rx="2.5" />
      <path d="M7.5 10l2.5 2-2.5 2" />
      <path d="M12 14h4.5" />
    </NavIcon>
  ),
  'admin-redeem': (
    <NavIcon>
      <path d="M4 7.5A2 2 0 0 1 6 5.5h12a2 2 0 0 1 2 2v2.4a2.1 2.1 0 0 0 0 4.2v2.4a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-2.4a2.1 2.1 0 0 0 0-4.2V7.5Z" />
      <path d="M10 9.5v5" strokeDasharray="1.5 2.5" />
      <path d="M13.5 10.5h3" />
      <path d="M13.5 13.5h2" />
    </NavIcon>
  ),
};

const pages = [
  { key: 'start', icon: navIcons.start, label: '开始使用' },
  { key: 'accounts', icon: navIcons.accounts, label: '可用账户' },
  { key: 'hosting', icon: navIcons['admin-groups'], label: '我的托管' },
  { key: 'profile', icon: navIcons.profile, label: '个人中心' },
  { key: 'keys', icon: navIcons.keys, label: 'KEY 管理' },
  { key: 'logs', icon: navIcons.logs, label: '日志记录' },
  { key: 'community', icon: navIcons.community, label: '社区中心' },
  { key: 'redeem', icon: navIcons.redeem, label: '兑换' },
];
const adminPages = [
  {key:'admin-accounts',icon:navIcons.accounts,label:'账户管理'},
  { key: 'admin-settings', icon: navIcons['admin-settings'], label: '系统设置' },
  { key: 'admin-groups', icon: navIcons['admin-groups'], label: '分组管理' },
  { key: 'admin-users', icon: navIcons['admin-users'], label: '用户管理' },
  { key: 'admin-logs', icon: navIcons['admin-logs'], label: '全局日志' },
  { key: 'admin-redeem', icon: navIcons['admin-redeem'], label: '兑换码' },
];
const PAGE_PATHS = {
  start: '/start',
  hosting:'/hosting','admin-accounts':'/admin/accounts',
  accounts: '/accounts',
  profile: '/profile',
  keys: '/keys',
  logs: '/logs',
  community: '/community',
  redeem: '/redeem',
  'admin-settings': '/admin/settings',
  'admin-groups': '/admin/groups',
  'admin-users': '/admin/users',
  'admin-logs': '/admin/logs',
  'admin-redeem': '/admin/redeem',
};
const PATH_TO_PAGE = Object.fromEntries(Object.entries(PAGE_PATHS).map(([k, p]) => [p, k]));

function normalizeRoutePath(raw) {
  if (!raw) return '';
  const clean = String(raw).split(/[?#]/)[0].replace(/\/+$/, '');
  return clean || '/';
}

function resolvePageFromLocation() {
  if (typeof window === 'undefined') return 'accounts';
  const pathname = normalizeRoutePath(window.location.pathname);
  if (PATH_TO_PAGE[pathname]) return PATH_TO_PAGE[pathname];
  if (pathname === '/' && window.location.hash) {
    const hashPath = normalizeRoutePath(window.location.hash.replace(/^#/, ''));
    if (PATH_TO_PAGE[hashPath]) return PATH_TO_PAGE[hashPath];
  }
  return 'accounts';
}

function accountGroups(accounts, apps) {
  const ids = new Set(accounts.map(a => a.app));
  const groups = new Map();
  for (const app of apps) {
    if (!ids.has(app.id)) continue;
    const id = appGroup(app.id);
    const label = apps.find(item => item.id === id)?.short || app.short;
    groups.set(id, { ...app, id, name: label });
  }
  return [...groups.values()];
}

function AccountApps({ accounts, apps, selected, choose }) {
  const [open, setOpen] = useState(false);
  const hoverOpenTimer = useRef(null);
  const hoverCloseTimer = useRef(null);
  const containerRef = useRef(null);
  const returnFocusRef = useRef(null);
  if (!hoverOpenTimer.current) hoverOpenTimer.current = createHoverTimer();
  if (!hoverCloseTimer.current) hoverCloseTimer.current = createHoverTimer();
  const openRef = useRef(open);
  openRef.current = open;

  useEffect(() => () => {
    hoverOpenTimer.current?.dispose();
    hoverCloseTimer.current?.dispose();
  }, []);

  const showNow = () => {
    hoverOpenTimer.current?.cancel();
    hoverCloseTimer.current?.cancel();
    setOpen(true);
  };
  const hideNow = () => {
    hoverOpenTimer.current?.cancel();
    hoverCloseTimer.current?.cancel();
    setOpen(false);
  };
  const hoverEnter = () => {
    if (!matchMedia('(hover:hover)').matches) return;
    hoverCloseTimer.current?.cancel();
    if (openRef.current) return;
    hoverOpenTimer.current?.schedule(HOVER_TIMING.menuSwitchDelay, () => setOpen(true));
  };
  const hoverLeave = () => {
    hoverOpenTimer.current?.cancel();
    if (!openRef.current) return;
    hoverCloseTimer.current?.schedule(HOVER_TIMING.hoverCardLeave, () => setOpen(false));
  };
  const closeWithFocus = () => {
    const active = typeof document !== 'undefined' ? document.activeElement : null;
    returnFocusRef.current = active && active !== document.body ? active : null;
    hideNow();
    if (typeof requestAnimationFrame !== 'function') return;
    requestAnimationFrame(() => {
      const target = returnFocusRef.current;
      if (target && target.isConnected && !target.hidden) {
        target.focus?.({ preventScroll: true });
      } else {
        containerRef.current?.querySelector('.account-apps-more')?.focus?.({ preventScroll: true });
      }
    });
  };

  useEffect(() => {
    if (!open || typeof document === 'undefined') return undefined;
    const onKeyDown = (event) => {
      if (event.key !== 'Escape' && event.key !== 'Esc') return;
      event.preventDefault();
      closeWithFocus();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open]);

  const items = accountGroups(accounts, apps)
    .sort((a, b) => Number(b.id === selected) - Number(a.id === selected));
  if (!items.length) return null;
  return <div ref={containerRef} className="account-apps" role="group" aria-label="按应用筛选"
    onMouseEnter={hoverEnter}
    onMouseLeave={hoverLeave}
    onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget)) hideNow(); }}
    data-open={open}>
    {items.map((app, index) => <Tooltip key={app.id} title={app.name || app.short}><button type="button"
      hidden={!open && index >= 4} style={{ zIndex: items.length - index }}
      aria-pressed={selected === app.id}
      aria-label={app.name || app.short}
      onFocus={e => { if (e.target.matches(':focus-visible')) showNow(); }}
      onClick={e => {
        if (!open && e.detail && matchMedia('(hover:none)').matches) return showNow();
        choose(selected === app.id ? 'all' : app.id);
        e.currentTarget.parentElement.scrollLeft = 0;
        hideNow();
      }}>
      <AppIcon app={app} size={24} />
    </button></Tooltip>)}
    {!open && items.length > 4 && <button type="button" className="account-apps-more"
      aria-label={`显示其余 ${items.length - 4} 个应用`} aria-haspopup="menu" aria-expanded={open}
      onClick={e => {
        returnFocusRef.current = e.currentTarget;
        showNow();
        if (typeof requestAnimationFrame !== 'function') return;
        requestAnimationFrame(() => {
          const visible = containerRef.current?.querySelectorAll('button:not([hidden])');
          visible?.[4]?.focus?.({ preventScroll: true });
        });
      }}>+{items.length - 4}</button>}
  </div>;
}

const pageTitles = Object.fromEntries([...pages, ...adminPages].map(({ key, label }) => [key, label]));
const brand = <Flex align="center" gap={8} className="console-brand">
  <img src="/static/icons/odai-logo.png" width={24} height={24} alt="" /><span className="brand-name">ODAI</span>
</Flex>;
const WalletIcon = () => (
  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <path d="M3.5 9A3.5 3.5 0 0 1 7 5.5h10A3.5 3.5 0 0 1 20.5 9v6a3.5 3.5 0 0 1-3.5 3.5H7A3.5 3.5 0 0 1 3.5 15V9Z"
      stroke="currentColor" strokeWidth="1.7" />
    <path d="M3.8 9.2h16.4" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" />
    <rect x="15.2" y="11.1" width="3.9" height="1.8" rx=".9" fill="currentColor" />
  </svg>
);

function hasPermission(user, perm) {
  if (!user) return false;
  if (user.role === 'superadmin') return true;
  return Array.isArray(user.permissions) && user.permissions.includes(perm);
}

function useDashboard(enabled, active, scope, withHistory, userId) {
  const [data, setData] = useState(null);
  const [status, setStatus] = useState(null);
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const current = useRef(null);
  const historyVersion = useRef({ token: '', at: 0 });

  const applyTests = useCallback(updates => setStatus(prev => applyResults(prev, updates)), []);
  const refresh = useCallback((manual = false) => {
    if (!enabled) return;
    if (manual) {
      setRefreshing(true);
      historyVersion.current.token = '';
    }
    if (current.current) {
      current.current.again = true;
      return current.current.promise;
    }
    const job = { abort: () => job.controller?.abort() };
    current.current = job;
    job.promise = (async () => {
      do {
        job.again = false;
        const controller = new AbortController();
        job.controller = controller;
        const {signal} = controller;
        const timeout = setTimeout(() => controller.abort(), 15000);
        // Revalidate previews periodically, as files can land after their rows commit.
        const version = historyVersion.current;
        const token = !manual && Date.now() - version.at < 120000 ? version.token : '';
        const [overview, history] = await Promise.allSettled([
          api('/api/overview'+(scope===null?'':'?subset='+scope), {signal}),
          withHistory ? api('/api/status?revision=' + encodeURIComponent(token), {signal}) : null,
        ]);
        clearTimeout(timeout);
        if (job !== current.current) return;
        const reason = overview.reason || history.reason;
        if (reason?.sessionExpired) break;
        if (overview.status === 'fulfilled') setData(overview.value);
        if (history.value && !history.value.unchanged) {
          historyVersion.current = { token: history.value.revision || '', at: Date.now() };
          setStatus(prev => reconcileStatus(prev, history.value));
        }
        setError(reason?.name === 'AbortError' ? '请求超时，请稍后重试' : reason?.message || '');
      } while (job.again);
      current.current = null;
      setRefreshing(false);
    })();
    return job.promise;
  }, [enabled, scope, withHistory]);

  useEffect(() => {
    historyVersion.current = { token: '', at: 0 };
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
  }, [enabled, refresh, userId]);

  useEffect(() => {
    if (!enabled || !active) return undefined;
    const update = () => { if (!document.hidden && !current.current) refresh(); };
    const timer = setInterval(update, 10000);
    document.addEventListener('visibilitychange', update);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', update);
    };
  }, [enabled, active, refresh]);
  return { data, status, error, refresh, refreshing, applyTests };
}

export default function ODAIApp({ initialAuth } = {}) {
  const { message, modal } = AntApp.useApp();
  const { lg: desktop } = Grid.useBreakpoint();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const pageTitle = useRef(null);
  useEffect(() => { if (desktop) setDrawerOpen(false); }, [desktop]);
  const [auth, setAuth] = useState(() => (initialAuth ? {
    loading: false,
    user: initialAuth.user || null,
    hasUsers: Boolean(initialAuth.hasUsers),
    authConfig: initialAuth.authConfig || null,
  } : { loading: true, user: null, hasUsers: true, authConfig: null }));
  const [activePage, setActivePage] = useState(resolvePageFromLocation);

  const authRevision = useRef(0);
  const loadAuth = useCallback(async () => {
    const revision = ++authRevision.current;
    try {
      const res = await api('/api/auth/me', { cache:'no-store' });
      if (revision !== authRevision.current) return;
      if (res.authenticated === false) {
        setPanel(null);
        setDrawerOpen(false);
      } else if (!res.authenticated || !res.user) {
        throw new Error('无效的会话响应');
      }
      setAuth({
        loading: false,
        user: res.user || null,
        hasUsers: Boolean(res.has_users),
        authConfig: res.auth_config || null,
      });
    } catch {
      if (revision === authRevision.current) setAuth(prev => ({ ...prev, loading:false }));
    }
  }, []);
  useEffect(() => { if (!initialAuth?.user) loadAuth(); }, [loadAuth, initialAuth?.user]);
  // A delayed 401 can belong to a previous session. Check the current cookie first.
  const handleUnauthorized = loadAuth;
  useEffect(() => {
    setUnauthorizedHandler(handleUnauthorized);
    return () => setUnauthorizedHandler(null);
  }, [handleUnauthorized]);

  const user = auth.user;
  // An open room belongs to one signed-in account, not one navigation route.
  const [communityOwner, setCommunityOwner] = useState(null);
  useEffect(() => { setCommunityOwner(null); }, [user?.id]);
  const updateAudit = useCallback(state => setAuth(prev => prev.user && prev.user.content_audit !== state
    ? {...prev,user:{...prev.user,content_audit:state}} : prev), []);
  useEffect(() => {
    if (!user) return;
    let live = true;
    const sync = () => {
      if (document.hidden) return;
      api('/api/auth/me').then(res => {
        if (live && res.user?.id === user.id) updateAudit(res.user.content_audit);
      }).catch(() => {});
    };
    window.addEventListener('focus',sync);
    return () => { live=false; window.removeEventListener('focus',sync); };
  }, [user?.id,updateAudit]);
  const isSuperadmin = user?.role === 'superadmin';
  const canRead = hasPermission(user, 'accounts:read');
  const canUpdate = hasPermission(user, 'accounts:update');
  const canDelete = hasPermission(user, 'accounts:delete');
  const canExecute = hasPermission(user, 'accounts:execute');
  const canManageSettings = hasPermission(user, 'settings:manage');
  const canManageUsers = hasPermission(user, 'users:manage');
  const canManageKeys = hasPermission(user, 'keys:manage');
  const canManageAccount = canUpdate || canDelete || canExecute;

  const updateBalance = useCallback((bal) => setAuth((prev) => prev.user && prev.user.balance_od !== bal
    ? { ...prev, user: { ...prev.user, balance_od: bal } } : prev), []);
  useWalletLive(user?.id, updateBalance, handleUnauthorized);
  const dashboardActive = ['accounts','hosting','admin-accounts', 'admin-settings', 'admin-groups'].includes(activePage);
  const [pageAccounts, setPageAccounts] = useState(null);
  const subset = pageAccounts?.page === activePage && pageAccounts.user === user?.id ? pageAccounts.ids : '';
  const setSubset = useCallback(ids => setPageAccounts({ page: activePage, user: user?.id, ids }), [activePage, user?.id]);
  const [listRevision, setListRevision] = useState(0);
  const { data, status, error, refresh, refreshing, applyTests } = useDashboard(
    Boolean(user && canRead && (dashboardActive || activePage === 'keys')), dashboardActive,
    activePage === 'admin-accounts' ? subset : null, activePage === 'accounts', user?.id,
  );
  const canCreate = canRead;
  const [group, setGroup] = useState('all');
  const [filter, setFilter] = useState('all');
  const [sortOpen, setSortOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [panel, setPanel] = useState(null);
  useTestFeed(activePage === 'accounts' && canRead ? user?.id : null, refresh, applyTests);
  const [streams, setStreams] = useState({});
  const [batch, setBatch] = useState(null);
  const active = useRef(new Set());
  const accounts = data?.accounts || [];
  const apps = data?.apps || [];
  const appById = useMemo(() => new Map(apps.map((app) => [app.id, app])), [apps]);
  const runsById = useMemo(() => new Map(status?.accounts.map((a) => [a.id, a])), [status]);
  const loadable = useMemo(() => {
    const visible = ['hosting', 'admin-accounts'].includes(activePage) ? new Set(subset.split(',').map(Number)) : null;
    return accounts.filter(a => (isSuperadmin || !a.pending) && (!visible || visible.has(a.id)));
  }, [accounts, isSuperadmin, activePage, subset]);
  const withBalances = ['accounts', 'hosting', 'admin-accounts'].includes(activePage);
  const { catalogs, load, loadBalance, remember, refreshCatalogs } = useModels(loadable, appById, dashboardActive, withBalances, user?.id);
  const detail = accounts.find((a) => a.id === panel?.id);
  const selected = accounts.some((a) => a.app === filter) ? filter : 'all';
  const activeGroup = accounts.some(a => appGroup(a.app) === group) ? group : 'all';
  const groupsByAccount = useMemo(() => {
    const result = new Map();
    const appByAccount = new Map(accounts.map(a => [a.id, appById.get(a.app)]));
    for (const group of data?.card_groups || []) {
      const item = { ...group, apps: group.ids.map(id => appByAccount.get(id)) };
      for (const id of group.ids) {
        if (!result.has(id)) result.set(id, []);
        result.get(id).push(item);
      }
    }
    return result;
  }, [data, accounts, appById]);
  const [quickGroup, setQuickGroup] = useState(null);
  const [fine, setFine] = useState({});
  const [accountLimit, setAccountLimit] = useState(ACCOUNT_INCREMENT);

  const scoped = accounts.filter((account) => {
    if (account.host_stopped || !canBindGroup(account)) return false;
    if (activeGroup !== 'all' && appGroup(account.app) !== activeGroup) return false;
    if (selected !== 'all' && account.app !== selected) return false;
    const app = appById.get(account.app);
    const fields = [account.name, account.id != null ? `#${account.id}` : '', app?.name, app?.short, account.profile?.nickname, account.profile?.email, account.profile?.uid];
    return fields.some((s) => String(s ?? '').toLowerCase().includes(query.trim().toLowerCase()));
  });
  const rows = scoped.map(account => {
    const app = appById.get(account.app);
    const linked = groupsByAccount.get(account.id) || [];
    const groups = linked.map(g=>g.id);
    return {
      ...accountStats(account), access: linked.length ? linked.map(g=>g.visibility) : ['none'],
      amount: accountBalance(account, app?.login_mode === 'relay', catalogs[account.id]?.balance, Number),
      account, region: app?.region, groups: groups.length ? groups : ['none'],
      text: [account.name, account.id, app?.name, app?.short, account.profile?.nickname,
        account.profile?.email, account.profile?.uid].join(' ').toLowerCase(),
      rate: availability(runsById.get(account.id)?.runs || []),
      app, models: catalogs[account.id]?.models || [],
    };
  });
  const defaultOrder = '综合推荐:desc';
  const [order, setOrder] = useState(defaultOrder);
  useEffect(() => { setAccountLimit(ACCOUNT_INCREMENT); }, [activeGroup, selected, query, order, fine]);
  const fields = ['可用率','缓存命中率','今日调用','今日 Token','今日缓存', '额度剩余', '积分', '余额', '余额（额度）'];
  const sortItems = [{key:defaultOrder,label:'综合推荐'},...fields
    .filter(field => field !== '余额（额度）' || rows.some(r => r.amount[0] === field) || order.startsWith(field))
    .flatMap(field => ['desc', 'asc'].map(dir => ({
      key: field + ':' + dir, label: field + (dir === 'desc' ? '  ↓ 从高到低' : '  ↑ 从低到高'),
    })))];
  const [field, direction] = order.split(':');
  const peak = rows.reduce((max,r)=>Math.max(max,r.calls),0);
  const metric = row => {
    if (field==='综合推荐') return overall(row,peak);
    const prop = {可用率:'rate',缓存命中率:'hit',今日调用:'calls','今日 Token':'tokens',今日缓存:'cached'}[field];
    return prop ? row[prop] : row.amount[0] === field ? row.amount[1] : null;
  };
  const filtered = rows.filter(row => matches(row, fine));
  if (direction) filtered.sort((a, b) => {
    const x = metric(a), y = metric(b);
    if (!Number.isFinite(x) || !Number.isFinite(y)) return Number.isFinite(y) - Number.isFinite(x);
    return direction === 'asc' ? x - y : y - x;
  });
  const shown = filtered.map(row => row.account);
  const { visible: visibleAccounts, remaining: remainingAccounts } = incrementalSlice(shown, accountLimit);
  const close = () => setPanel(null);
  const add = host => { if (canCreate) setPanel({ type: 'editor',host }); };
  const clearFilters = () => { setFine({}); setGroup('all'); setFilter('all'); setQuery(''); };
  const openAccount = (account, tab, model) => {
    if (tab === 'test') {
      if (canExecute) setPanel({ type: 'test', id: account.id, model });
    } else if (canManageAccount) {
      setPanel({ type: 'detail', tab, id: account.id });
    }
  };
  const testPrompt = data?.settings.chat_prompt?.trim() || DEFAULT_PROMPT;
  const pickPrompt = (pool, fallback) => pool?.length ? pool[Math.floor(Math.random()*pool.length)] : fallback;

  async function logout() {
    // Overlap the unauthenticated AuthView chunk fetch with the logout request.
    preloadLazy(lazyImports.auth);
    try { await api('/api/auth/logout', { method: 'POST' }); }
    catch (err) { message.error(err.message); return; }
    setPanel(null);
    setDrawerOpen(false);
    setQuickGroup(null);
    clearFilters();
    setActivePage('accounts');
    if (typeof window !== 'undefined' && (window.location.pathname !== '/' || window.location.hash)) {
      window.history.replaceState(null, '', '/');
    }
    ++authRevision.current;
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
    const body = test ? { model, prompt: options.prompt || account.rules?.test?.prompt || pickPrompt(data.settings.chat_prompts, testPrompt),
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
        finishManual(id, result.run);
        outcome = { ...body, ...result.chat, endpoint: result.run?.details?.endpoint || endpoint };
        if (outcome.model && body.mode === 'regular') remember(id, outcome.model);
      } else if (result.run) {
        const level = { failed: 'error', info: 'info' }[result.run.status] || 'success';
        message[level](result.run.message || '签到完成');
      }
    } catch (err) {
      if (test) finishManual(id, err.result?.run, err.message, model);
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

  async function submitReview(id, action, reason) {
    try {
      const body = { action, ids: [id] };
      if (action === 'reject') body.reason = reason;
      await api('/api/hosting/action', { method: 'POST', body });
      message.success(action === 'approve' ? '账户已通过' : '申请已驳回');
    } catch (err) { message.error(err.message); }
    await refresh(true);
  }

  async function review(id, approve) {
    if (approve) {
      await submitReview(id, 'approve');
      return;
    }
    let reason = '';
    modal.confirm({
      title: '驳回托管申请？',
      okText: '驳回',
      okButtonProps: { danger: true },
      cancelText: '取消',
      content: (
        <Input.TextArea
          autoFocus
          rows={3}
          maxLength={500}
          showCount
          placeholder="请填写驳回理由（必填）"
          style={{ marginTop: 12 }}
          onChange={(e) => { reason = e.target.value; }}
        />
      ),
      onOk: async () => {
        const text = reason.trim();
        if (!text) {
          message.error('请填写驳回理由');
          return Promise.reject(new Error('请填写驳回理由'));
        }
        await submitReview(id, 'reject', text);
      },
    });
  }

  async function saved(account, updated, created = [account]) {
    close();
    if (panel.host && account?.pending) {
      panel.host.onAdded(created);
      return;
    }
    if (!panel.id) clearFilters();
    message.success(account?.pending ? (updated ? '申请已更新' : '已提交账户申请') : updated ? '账户已更新' : '账户已添加');
    setListRevision(v => v + 1);
    if (updated && account?.id) load(account.id, true, true);
    await refresh();
    if (!updated && canExecute && !panel.id && data.settings.auto_test_after_add) {
      for (const item of created) {
        if (!item?.id || item.pending || (appById.get(item.app)?.login_mode === 'relay' && !item.key_bound)) continue;
        await run(item, 'test', { auto: true });
      }
    }
  }

  const canVisitPage = useCallback((key) => {
    if (!user) return true;
    if (key === 'keys') return canManageKeys;
    if (key === 'admin-settings') return isSuperadmin && canManageSettings;
    if (key.startsWith('admin-')) return isSuperadmin;
    return true;
  }, [user, canManageKeys, isSuperadmin, canManageSettings]);

  const navigate = useCallback((key, { replace = false } = {}) => {
    const target = PAGE_PATHS[key] ? key : 'accounts';
    const nextPath = PAGE_PATHS[target];
    setDrawerOpen(false);
    setActivePage(target);
    if (typeof window !== 'undefined' && (window.location.pathname !== nextPath || window.location.hash)) {
      window.history[replace ? 'replaceState' : 'pushState'](null, '', nextPath);
    }
    window.scrollTo(0, 0);
    requestAnimationFrame(() => pageTitle.current?.focus({ preventScroll: true }));
  }, []);

  useEffect(() => {
    const syncFromUrl = () => {
      const next = resolvePageFromLocation();
      setDrawerOpen(false);
      setActivePage(next);
    };
    window.addEventListener('popstate', syncFromUrl);
    window.addEventListener('hashchange', syncFromUrl);
    return () => {
      window.removeEventListener('popstate', syncFromUrl);
      window.removeEventListener('hashchange', syncFromUrl);
    };
  }, []);

  useEffect(() => {
    if (!user) {
      document.title = 'ODAI';
      return;
    }
    if (!canVisitPage(activePage)) {
      const fallback = canRead ? 'accounts' : 'profile';
      navigate(fallback, { replace: true });
      return;
    }
    const expectedPath = PAGE_PATHS[activePage] || '/accounts';
    if (window.location.pathname !== expectedPath || window.location.hash) {
      window.history.replaceState(null, '', expectedPath);
    }
    document.title = `${pageTitles[activePage] || 'ODAI'} - ODAI`;
  }, [user, activePage, canVisitPage, canRead, navigate]);

  const preloadPage = useCallback((key) => {
    const entry = PAGE_LOADERS[key];
    if (!entry) return;
    const loaders = Array.isArray(entry) ? entry : [entry];
    for (const loader of loaders) preloadLazy(loader);
  }, []);

  const menuItems = useMemo(() => {
    const toItem = (page) => ({
      ...page,
      label: (
        <a
          className="nav-link"
          href={PAGE_PATHS[page.key]}
          onMouseEnter={() => preloadPage(page.key)}
          onFocus={() => preloadPage(page.key)}
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
              e.stopPropagation();
              return;
            }
            e.preventDefault();
          }}
        >
          {page.label}
        </a>
      ),
    });
    const visiblePages = pages.filter(({ key }) => key !== 'keys' || canManageKeys).map((page) => toItem(
      page.key === 'profile'
        ? {
            ...page,
            icon: (
              <span className="nav-icon" aria-hidden="true">
                <Avatar size={19} alt="" src={user?.avatar || undefined} icon={<UserOutlined aria-hidden />} className="nav-avatar" />
              </span>
            ),
          }
        : page,
    ));
    return [
      { type: 'group', label: '工作空间', children: visiblePages },
      ...(isSuperadmin ? [{ type: 'group', label: '系统管理', children: adminPages.map(toItem) }] : []),
    ];
  }, [isSuperadmin, canManageKeys, user?.avatar, preloadPage]);

  const menu = <nav aria-label="主导航" className="console-nav">
    <Menu mode="inline" inlineIndent={10} selectedKeys={[activePage]} items={menuItems}
      onClick={({ key }) => navigate(key)} />
  </nav>;
  const isStartPage = Boolean(user && activePage === 'start');
  const balance = Number(user?.balance_od || 0);
  const headerBalance = (value) => formatNumber(value, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  const wallet = <div className="sidebar-wallet"><Button type="text" className="wallet-link" onClick={() => navigate('redeem')}
                onMouseEnter={() => preloadPage('redeem')} onFocus={() => preloadPage('redeem')}>
                <span className="wallet-icon" aria-hidden="true"><WalletIcon /></span>
                <span className="sr-only">OD币余额</span>
                <NumberTicker
                  className="wallet-number"
                  value={balance}
                  format={headerBalance}
                  blur={!isStartPage}
                  startOnView={!isStartPage}
                />
                <span className="sr-only">前往兑换</span>
              </Button></div>;

  const renderAccountsView = () => {
    if (!canRead) {
      return <Result status="403" title="暂无查看权限" subTitle="请联系超级管理员为您分配查看权限" />;
    }
    if (!data) {
      return error ? (
        <Result status="warning" title="加载失败" subTitle={error}
          extra={<Button loading={refreshing} onClick={() => refresh(true)}>重试</Button>} />
      ) : <AccountSkeleton />;
    }
    const hasFineFilter = Object.values(fine).some((value) => (
      Array.isArray(value) ? value.length > 0 : value != null && value !== '' && value !== false
    ));
    const hasAccountFilter = activeGroup !== 'all' || selected !== 'all' || Boolean(query.trim()) || hasFineFilter;
    return (
      <Flex vertical gap={16}>
        {error && <Alert showIcon type="warning" message={error} action={
          <Button size="small" loading={refreshing} onClick={() => refresh(true)}>重试</Button>
        } />}
        {(selected !== 'all' || query) && <Flex justify="space-between" align="center">
          <span className="entity-cell">
            {appById.get(selected) && <AppIcon app={appById.get(selected)} size={18} />}
            <span>{appById.get(selected)?.short} {query} · {shown.length} 个账户</span>
          </span>
          <Button size="small" onClick={clearFilters}>清空筛选</Button>
        </Flex>}
        {!shown.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={hasAccountFilter ? '没有匹配的账户' : '暂无可用账户'} />}
        {isSuperadmin && quickGroup && <Suspense fallback={null}>
          <QuickGroup quick={quickGroup} {...{accounts, apps, catalogs}} icons={data.settings.model_icons}
            onDismiss={() => setQuickGroup(null)}
            onSaved={() => { setQuickGroup(null); refresh(true); }} />
        </Suspense>}
        <div className="account-grid">
          {visibleAccounts.map((account) => (
            <AccountCard onResume={isSuperadmin ? async (model, until) => {
              try {
                await api(`/api/accounts/${account.id}/resume-model`, {method:'POST',body:{model,until}});
                message.success('已取消模型冷却');
              } catch (err) { message.error(err.message); }
              await refresh();
            } : null} onReview={isSuperadmin && account.pending ? pass=>review(account.id,pass) : null} onGroup={isSuperadmin && canBindGroup(account) ? groupId => setQuickGroup({groupId, accountId:account.id}) : undefined}
              groups={groupsByAccount.get(account.id)} key={account.id} account={account} app={appById.get(account.app)} today={data.today}
              row={runsById.get(account.id)} stream={streams[account.id]} catalog={catalogs[account.id]}
              icons={data.settings.model_icons} onReload={() => load(account.id, true)}
              canManageAccount={canManageAccount && (!account.pending || isSuperadmin)} canExecute={canExecute && (!account.pending || isSuperadmin)}
              onOpen={(tab, model) => openAccount(account, tab, model)} />
          ))}
          {!isSuperadmin&&canRead&&<Suspense fallback={null}><Invite uid={user.id} go={navigate}/></Suspense>}
        </div>
        {remainingAccounts > 0 && <Flex justify="center">
          <Button onClick={() => setAccountLimit((limit) => growLimit(limit, ACCOUNT_INCREMENT, shown.length))}>
            显示更多（剩余 {remainingAccounts} 个账户）
          </Button>
        </Flex>}
      </Flex>
    );
  };

  const renderMainContent = () => {
    if (auth.loading) return <Spin fullscreen delay={150} />;
    if (!user) return null;
    if (activePage === 'start') {
      return (
        <ErrorBoundary key="start" onReset={() => navigate('accounts')}>
          <Suspense fallback={pageLoadingFallback}>
            <StartPage />
          </Suspense>
        </ErrorBoundary>
      );
    }
    if (!data && ['hosting', 'admin-accounts', 'admin-settings'].includes(activePage)) {
      if (!canRead) return <Result status="403" title="暂无查看权限" />;
      return error ? (
        <Result status="warning" title="加载失败" subTitle={error}
          extra={<Button loading={refreshing} onClick={() => refresh(true)}>重试</Button>} />
      ) : pageLoadingFallback;
    }
    if (activePage === 'accounts') {
      return (
        <ErrorBoundary key="accounts" onReset={() => { setPanel(null); clearFilters(); refresh(true); }}>
          {renderAccountsView()}
        </ErrorBoundary>
      );
    }
    return (
      <ErrorBoundary key={activePage} onReset={() => navigate('accounts')}>
        <Suspense fallback={pageLoadingFallback}>
          {activePage === 'profile' && (
            <ProfilePage
              user={user}
              avatarLibrary={auth.authConfig?.avatar_library || []}
              avatarCount={auth.authConfig?.avatar_choice_count || 6}
              onUserUpdated={(updated) => setAuth((prev) => ({ ...prev, user: updated }))}
              onLogout={logout}
            />
          )}
          {data&&canRead&&(activePage==='hosting'||activePage==='admin-accounts'&&isSuperadmin)&&<Hosting load={load} today={data.today} setSubset={setSubset} listRevision={listRevision} settings={data.settings} catalogs={catalogs} key={activePage} manage={activePage==='admin-accounts'} {...{apps,accounts,add,openAccount,refresh,run}}/>}
          {activePage === 'keys' && canManageKeys && <KeysPage icons={data?.settings?.model_icons} isSuperadmin={isSuperadmin} />}
          {activePage === 'logs' && <LogsPage isAdminView={false} isSuperadmin={isSuperadmin} />}
          {activePage === 'redeem' && <RedeemPage onBalanceChanged={updateBalance} />}
          {activePage === 'admin-settings' && isSuperadmin && data && canManageSettings && (
            <Settings
              embedded
              data={data}
              catalogs={catalogs}
              user={user}
              canManageUsers={canManageUsers}
              onClose={() => navigate('accounts')}
              tools={<Tools data={data} selected={selected} onFilter={id => { setFine({}); setGroup('all'); setFilter(id); }} query={query} onQuery={setQuery}
                batch={batch} onBatch={runAll} refreshing={refreshing} onClose={() => navigate('accounts')}
                onRefresh={() => { refresh(true); refreshCatalogs(); }} />}
              onSaved={() => { refresh(); loadAuth(); }}
            />
          )}
          {activePage === 'admin-groups' && isSuperadmin && <AdminGroupsPage accounts={accounts} apps={apps} catalogs={catalogs} icons={data?.settings?.model_icons} gateway={data?.settings.gateway} onSaved={refresh} />}
          {activePage === 'admin-users' && isSuperadmin && <UserPermissions asPage onAuditChange={updateAudit} currentUserId={user?.id} onBalanceChanged={updateBalance} />}
          {activePage === 'admin-logs' && isSuperadmin && <LogsPage isAdminView isSuperadmin />}
          {activePage === 'admin-redeem' && isSuperadmin && <AdminRedeemPage />}
        </Suspense>
      </ErrorBoundary>
    );
  };

  return (
    <Layout className={`shell${isStartPage ? ' shell-start' : ''}`} hasSider={!!user && !!desktop && !isStartPage}>
      {isStartPage && (
        <div className="start-bg-layer" aria-hidden="true">
          <ErrorBoundary fallback={null}>
            <Suspense fallback={null}>
              <BlackHole
                backgroundColor="#ffffff"
                colors={['#0f1f54', '#315fde']}
                speed={1}
                zoom={1.8}
                particleCount={13}
                orbSize={0.75}
                glow={0.08}
                contrast={3}
                mirrorSplits={2}
                warpEnabled
                distanceFade={0.35}
                bloom={1}
                ringIntensity={1}
                cursorInteraction
                cursorIntensity={1}
                intro
              />
            </Suspense>
          </ErrorBoundary>
        </div>
      )}
      {user && desktop && (
        <Layout.Sider
          className={`app-sider${isStartPage ? ' app-sider-glass' : ''}`}
          theme="light"
          width={216}
          trigger={null}
        >
          <div className="sider-brand">{brand}</div>
          {menu}{wallet}
        </Layout.Sider>
      )}
      <Layout className="shell-main">
        {user && !isStartPage && (
          <Layout.Header className="app-header">
            {activePage === 'accounts' ? (
              <>
                {!desktop && <Button type="text" className="mobile-nav-btn" icon={<MenuOutlined aria-hidden />}
                  aria-label="打开导航" aria-expanded={drawerOpen} onClick={() => setDrawerOpen(true)} />}
                {canRead && !data && !error ? <div className="sk-apps" aria-hidden="true"><i/><i/><i/><i/></div> :
                <AccountApps accounts={accounts} apps={apps} selected={activeGroup}
                  choose={id => { setOrder(defaultOrder); setFine({}); setFilter('all'); setGroup(id); setQuery(''); }} />}
              </>
            ) : desktop ? (
              <div className="header-page-title" aria-hidden="true">{pageTitles[activePage]}</div>
            ) : (
              <>
                <Button type="text" className="mobile-nav-btn" icon={<MenuOutlined aria-hidden />} aria-label="打开导航"
                  title="打开导航" aria-expanded={drawerOpen} onClick={() => setDrawerOpen(true)} />
                <div className="brand-slot">{brand}</div>
              </>
            )}
            <HeaderTelemetry />
            <Flex align="center" gap={8} className="header-account">
              {activePage === 'accounts' && <>
                <ErrorBoundary fallback={null}>
                  <Suspense fallback={<button type="button" className="account-filter-button" aria-label="筛选账户" disabled><UnorderedListOutlined aria-hidden /></button>}>
                    <AccountFilters icons={data?.settings?.model_icons} rows={rows} value={fine} apply={setFine} groups={[...new Map([...groupsByAccount.values()].flat().map(g=>[g.id,g])).values()]} />
                  </Suspense>
                </ErrorBoundary>
                <HoverDropdown trigger={['click']} placement="bottomRight"
                  open={sortOpen} onOpenChange={(next) => setSortOpen(Boolean(next))}
                  menu={{ items: sortItems, selectable: true, selectedKeys: [order], onClick: ({key}) => setOrder(key) }}>
                  <Tooltip title="账户排序">
                    <button type="button" className="account-filter-button" data-active={order !== defaultOrder}
                      aria-label="账户排序" aria-haspopup="menu" aria-expanded={sortOpen}>
                      <SwapOutlined rotate={90} aria-hidden />
                    </button>
                  </Tooltip>
                </HoverDropdown>
              </>}
              <ErrorBoundary fallback={null}>
                <Suspense fallback={<button type="button" className="account-filter-button" aria-label="通知中心" disabled aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9" /><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0" /></svg></button>}>
                  <Inbox key={user.id} admin={isSuperadmin} reload={loadAuth}/>
                </Suspense>
              </ErrorBoundary>
            </Flex>
          </Layout.Header>
        )}
        {user && !desktop && isStartPage && (
          <button
            type="button"
            className="start-mobile-nav-btn"
            aria-label="打开导航"
            aria-expanded={drawerOpen}
            onClick={() => setDrawerOpen(true)}
          >
            <MenuOutlined aria-hidden />
          </button>
        )}
        {user && !desktop && (
          <Drawer
            title={brand}
            open={drawerOpen}
            placement="left"
            width="min(272px, 84vw)"
            rootClassName={`console-drawer${isStartPage ? ' console-drawer-glass' : ''}`}
            styles={{ body: { padding: 0, background: isStartPage ? 'transparent' : 'var(--sider-bg)' } }}
            onClose={() => setDrawerOpen(false)}
          >
            {menu}{wallet}
          </Drawer>
        )}
        <Layout.Content className={`dashboard${isStartPage ? ' dashboard-start' : ''}`} aria-label="ODAI 控制台">
          {user ? <h1 ref={pageTitle} tabIndex={-1} className="sr-only">{pageTitles[activePage]}</h1> : <h1 className="sr-only">ODAI</h1>}
          {activePage !== 'community' && renderMainContent()}
          {user && (activePage === 'community' || communityOwner === user.id) && (
            <ErrorBoundary key={user.id} onReset={() => { setCommunityOwner(null); navigate('accounts'); }}>
              {/* Off-route persistent community windows must not flash a page skeleton over the current route. */}
              <Suspense fallback={activePage === 'community' ? pageLoadingFallback : null}>
                <CommunityPage user={user} visible={activePage === 'community'} onWindowOwner={setCommunityOwner} />
              </Suspense>
            </ErrorBoundary>
          )}
        </Layout.Content>
      </Layout>

      {!auth.loading && !user && (
        <ErrorBoundary key="auth-view">
          <Suspense fallback={<Spin fullscreen delay={150} />}>
            <AuthView
              open
              hasUsers={auth.hasUsers}
              authConfig={auth.authConfig}
              onAuth={(loggedInUser) => {
                setAuth((prev) => ({ ...prev, loading: false, user: loggedInUser, hasUsers: true }));
                loadAuth();
              }}
            />
          </Suspense>
        </ErrorBoundary>
      )}

      <ErrorBoundary modal onReset={close}>
        <Suspense fallback={<Spin fullscreen delay={150} />}>
          {panel?.type === 'editor' && (panel.id ? canUpdate : canCreate) && <AccountEditor host={panel.host} apps={panel.host?apps.filter(a=>panel.host.apps.includes(a.id)):apps} account={detail} initialApp={panel.host?"all":selected}
            proxies={data?.settings?.proxies || []}
            onBack={panel.fromDetail && detail ? () => openAccount(detail, 'overview') : null}
            onClose={close} onSaved={saved} />}
          {panel?.type === 'detail' && detail && appById.get(detail.app) && data?.settings && canManageAccount && <AccountDetail key={detail.id} account={detail}
            app={appById.get(detail.app)} initialTab={panel.tab} stream={streams[detail.id]} settings={data.settings}
            catalog={catalogs[detail.id]} onReload={(changed) => load(detail.id, true, changed)}
            canUpdate={canUpdate} canDelete={canDelete} canExecute={canExecute} canBill={isSuperadmin&&!detail.shared}
            onClose={close} onEdit={() => setPanel({ type: 'editor', id: detail.id, fromDetail: true })} onTest={(model) => openAccount(detail, 'test', model)} onRun={run} onRefresh={() => { setListRevision(v => v + 1); return refresh(); }} />}
          {panel?.type === 'test' && detail && appById.get(detail.app) && data?.settings && canExecute && <ConnectionTest chatPool={detail.rules?.test?.prompt ? null : data.settings.chat_prompts} imagePool={detail.rules?.image ? null : data.settings.image_prompts} imageRule={detail.rules?.image || data.settings.image_rule} onImageDone={() => refresh()} key={detail.id} account={detail} app={appById.get(detail.app)}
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
