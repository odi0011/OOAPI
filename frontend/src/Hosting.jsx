import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  App, Avatar, Button, Checkbox, DatePicker, Dropdown, Empty, Flex, Input, InputNumber,
  Modal, Select, Skeleton, Space, Switch, Table, Tag, Tooltip,
} from 'antd';
import {
  CloudUploadOutlined, FolderOutlined, PlusOutlined, ReloadOutlined, SearchOutlined,
} from '@ant-design/icons';
import {
  AlertTriangle, ArrowUpDown, ChevronLeft, ChevronRight, CloudUpload, Globe, Network, ShieldCheck,
} from 'lucide-react';
import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import { ProxyTag } from './proxyTags';
import OwnerCards, { recordColumns } from './OwnerCards';
import AccountBatch from './AccountBatch';
import LoadingIcon from './LoadingIcon';
import { api } from './api';
import { fmtOD } from './shared';

const OwnerDetail = React.lazy(() => import('./AccountDetail'));
const url = '/api/hosting';

const STATUS_META = [
  { value: '已启用', state: 'active' },
  { value: '待审核', state: 'pending' },
  { value: '未分配', state: 'unassigned' },
  { value: '管理停用', state: 'stopped' },
  { value: '已暂停', state: 'paused' },
  { value: '探测恢复中', state: 'suspended' },
];

const LOG_STATUS_LABELS = {
  200: '200 成功',
  400: '400 请求错误',
  401: '401 未授权',
  403: '403 禁止访问',
  404: '404 不存在',
  429: '429 限流',
  500: '500 服务异常',
  502: '502 网关错误',
  503: '503 暂不可用',
  504: '504 请求超时',
};

const groupOptions = (c) => (c.choices || []).map((g) => ({
  value: g.id,
  keywords: g.name,
  label: <span className="entity-opt"><GroupIcon apps={g.apps || []} size={18} /><span>{g.name}</span></span>,
}));

const appOption = (a) => ({
  value: a.id,
  keywords: [a.name, a.short, a.id].filter(Boolean).join(' '),
  label: <span className="entity-opt"><LoadingIcon src={a.icon} size={16} fallback={a.short || a.id} /><span>{a.short || a.name}</span></span>,
});

const statusOptions = STATUS_META.map(({ value, state }) => ({
  value,
  keywords: value,
  label: <span className="entity-opt"><span className="oc-status-dot" data-state={state} /><span>{value}</span></span>,
}));

const originOptions = [
  { value: '自营', keywords: '自营 平台', label: <span className="entity-opt"><ShieldCheck size={14} className="oc-ic-self" /><span>自营</span></span> },
  { value: '托管', keywords: '托管 共享', label: <span className="entity-opt"><CloudUpload size={14} className="oc-ic-host" /><span>托管</span></span> },
];

const who = (r) => (
  <span className="oc-user-cell">
    <LoadingIcon className="facet-avatar" size={22} src={r.avatar} fallback={r.username || '—'} />
    <span title={r.username}>{r.username || '—'}</span>
  </span>
);

const col = (title, dataIndex, render) => ({ title, dataIndex, render, ellipsis: true });
const amount = (v) => Number(Number(v || 0).toFixed(8));

function usePolicy() {
  const [c, set] = useState();
  const { message } = App.useApp();
  useEffect(() => {
    api(`${url}/policy`).then(set).catch((e) => message.error(e.message));
  }, []);
  return [c, (v) => set((old) => ({ ...old, ...v })), message];
}

export function Policy({ apps }) {
  const [c, set, message] = usePolicy();
  if (!c) return <Skeleton active />;
  return (
    <Flex vertical gap={14} style={{ maxWidth: 640 }}>
      <strong>账户托管</strong>
      允许上传的应用
      <Select mode="multiple" placeholder="暂不开放" value={c.apps} options={apps.map(appOption)} onChange={(apps) => set({ apps })} />
      可申请的分组
      <Select mode="multiple" placeholder="由超管分配" value={c.groups} options={groupOptions(c)} onChange={(groups) => set({ groups })} />
      <Space wrap>
        手续费 <InputNumber min={0} max={100} suffix="%" value={c.fee} onChange={(fee) => set({ fee })} />
        每人上限 <InputNumber min={0} precision={0} value={c.limit} onChange={(limit) => set({ limit })} /> 0 不限，含待审核
      </Space>
      <div>
        <Button type="primary" onClick={() => api(`${url}/policy`, { method: 'PUT', body: c }).then(() => message.success('托管设置已保存')).catch((e) => message.error(e.message))}>
          保存托管设置
        </Button>
      </div>
    </Flex>
  );
}

export function Invite({ uid, go }) {
  const [c] = usePolicy();
  const key = `hosting-invite-${uid}`;
  const [open, set] = useState(() => Number(localStorage.getItem(key) || 0) < Date.now());
  if (!open || !c?.apps.length) return null;
  function close() {
    localStorage.setItem(key, String(Date.now() + 86400000));
    set(false);
  }
  return (
    <Modal open centered width={420} footer={null} onCancel={close}>
      <div style={{ background: 'radial-gradient(ellipse at top,#e0ebff,transparent 75%)', textAlign: 'center', padding: '32px 12px 12px' }}>
        <Avatar size={56} style={{ background: '#355ce6' }} icon={<CloudUploadOutlined />} />
        <h2>让闲置额度变成 OD 币</h2>
        <p>托管账户通过审核后，每收到 100 OD 币调用费，<br />你可获得 <b>{amount(100 - c.fee)} OD 币</b>，平台收取 {c.fee}%。</p>
        <Button type="primary" onClick={() => { close(); go('hosting'); }}>查看我的托管</Button>
        <Button type="text" onClick={() => { close(); localStorage.setItem(key, '9999999999999'); }}>不再提醒</Button>
      </div>
    </Modal>
  );
}

const accountState = (r) => (
  r.pending_by ? '待审核'
    : r.stopped ? '管理停用'
      : r.paused ? '已暂停'
        : r.suspended ? '探测恢复中'
          : !r.groups?.some((g) => !g.endsWith('（停用）')) ? '未分配'
            : '已启用'
);

export default function Hosting({ load: loadModels, today, setSubset, manage, settings, catalogs, apps, accounts, add, openAccount, refresh, run }) {
  const [c, , message] = usePolicy();
  const { modal } = App.useApp();
  const stripRef = useRef(null);
  const seqRef = useRef(0);

  const [d, setD] = useState(null);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [ids, setIds] = useState([]);
  const [batch, setBatch] = useState(false);

  // Account filters (card-only on /hosting; server-side table filters on /admin/accounts)
  const [q, setQ] = useState('');
  const [appFilter, setAppFilter] = useState();
  const [statusFilter, setStatusFilter] = useState();
  const [groupFilter, setGroupFilter] = useState();
  const [originFilter, setOriginFilter] = useState();
  const [ownerFilter, setOwnerFilter] = useState();
  const [proxyFilter, setProxyFilter] = useState();
  const [sortBy, setSortBy] = useState('default');

  // Independent usage-table filters on /hosting (NEVER coupled to top card filters)
  const [logQ, setLogQ] = useState('');
  const [logAccount, setLogAccount] = useState();
  const [logUser, setLogUser] = useState();
  const [logGroup, setLogGroup] = useState();
  const [logModel, setLogModel] = useState();
  const [logStatus, setLogStatus] = useState();
  const [logDates, setLogDates] = useState(null);

  // Modals / dialogs
  const [gid, setGid] = useState();
  const [percent, setPercent] = useState(100);
  const [totalQuota, setTotalQuota] = useState(0);
  const [upload, setUpload] = useState(false);
  const [agree, setAgree] = useState(false);
  const [limit, setLimit] = useState(null);
  const [runs, setRuns] = useState(null);
  const [focus, setFocus] = useState(null);

  const path = useMemo(() => {
    const params = new URLSearchParams({ manage: String(!!manage), page: String(page) });
    if (manage) {
      if (q.trim()) params.set('q', q.trim());
      if (appFilter) params.set('app', appFilter);
      if (groupFilter) params.set('group', groupFilter);
      if (originFilter) params.set('origin', originFilter);
      if (statusFilter) params.set('status', statusFilter);
      if (ownerFilter) params.set('owner', ownerFilter);
      if (proxyFilter) params.set('proxy', proxyFilter);
      if (sortBy && sortBy !== 'default') params.set('sort', sortBy);
    } else {
      if (logQ.trim()) params.set('log_q', logQ.trim());
      if (logAccount) params.set('log_account', String(logAccount));
      if (logUser) params.set('log_user', logUser);
      if (logGroup) params.set('log_group', logGroup);
      if (logModel) params.set('log_model', logModel);
      if (logStatus) params.set('log_status', String(logStatus));
      if (logDates?.[0] && logDates?.[1]) {
        params.set('log_from', logDates[0].format('YYYY-MM-DD'));
        params.set('log_to', logDates[1].format('YYYY-MM-DD'));
      }
    }
    return `${url}?${params.toString()}`;
  }, [
    manage, page, q, appFilter, groupFilter, originFilter, statusFilter, ownerFilter, proxyFilter, sortBy,
    logQ, logAccount, logUser, logGroup, logModel, logStatus, logDates,
  ]);

  const accept = (res) => {
    setD(res);
    if (manage) setSubset(res.accounts.map((r) => r.aid).join(','));
  };

  const load = async () => {
    const seq = ++seqRef.current;
    setLoading(true);
    try {
      const res = await api(path);
      if (seq === seqRef.current) accept(res);
    } catch (e) {
      if (seq === seqRef.current) message.error(e.message);
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  };

  const revision = accounts.map((a) => `${a.id}:${a.name}:${a.pending}`).join(',');
  useEffect(() => {
    const debounceMs = (manage ? q : logQ).trim() ? 220 : 0;
    const timer = setTimeout(() => { load(); }, debounceMs);
    return () => clearTimeout(timer);
  }, [path, revision]);

  useEffect(() => {
    if (manage) setPage(1);
  }, [manage, q, appFilter, statusFilter, groupFilter, originFilter, ownerFilter, proxyFilter, sortBy]);

  useEffect(() => {
    if (!manage) setPage(1);
  }, [manage, logQ, logAccount, logUser, logGroup, logModel, logStatus, logDates]);

  if (!c || !d) return <Skeleton active paragraph={{ rows: 8 }} />;

  const admin = !!d.admin;

  const act = async (action, list = ids, params = {}) => {
    try {
      await api(`${url}/action`, { method: 'POST', body: { ...params, action, ids: list, gid } });
      setIds([]);
      setLimit(null);
      message.success('已更新');
      await load();
      refresh(true);
    } catch (e) {
      message.error(e.message);
    }
  };

  const confirm = (title, action, list = ids) => modal.confirm({
    title: `${title} ${list.length} 个账户？`,
    okText: title,
    cancelText: '取消',
    onOk: () => act(action, list),
  });

  const pair = (v, s) => (
    <div className="log-pair">
      <span>{v}</span>
      <small>{s}</small>
    </div>
  );

  // Card-only filtering & sorting on /hosting (never touches usage table!)
  const cardRows = manage
    ? d.accounts
    : (() => {
        const needle = q.trim().toLowerCase();
        const filtered = d.accounts.filter((r) => (
          (!groupFilter || (groupFilter === '__none__' ? !r.groups?.length : r.groups?.includes(groupFilter)))
          && (!statusFilter || accountState(r) === statusFilter)
          && (!appFilter || r.app === appFilter)
          && (!needle || [r.name, r.requested_name, ...(r.groups || []), String(r.aid), `#${r.aid}`, r.app]
            .some((x) => x?.toLowerCase().includes(needle)))
        ));
        if (sortBy === 'default') return filtered;
        return [...filtered].sort((a, b) => (b[sortBy] || 0) - (a[sortBy] || 0));
      })();

  const hasCardFilter = Boolean(q.trim() || appFilter || statusFilter || groupFilter || sortBy !== 'default');
  const resetCardFilters = () => {
    setQ('');
    setAppFilter(undefined);
    setStatusFilter(undefined);
    setGroupFilter(undefined);
    setSortBy('default');
  };

  const hasAdminFilter = Boolean(
    q.trim() || appFilter || statusFilter || groupFilter || originFilter || ownerFilter || proxyFilter || sortBy !== 'default',
  );
  const resetAdminFilters = () => {
    setIds([]);
    setQ('');
    setAppFilter(undefined);
    setStatusFilter(undefined);
    setGroupFilter(undefined);
    setOriginFilter(undefined);
    setOwnerFilter(undefined);
    setProxyFilter(undefined);
    setSortBy('default');
    setPage(1);
  };

  const hasLogFilter = Boolean(logQ.trim() || logAccount || logUser || logGroup || logModel || logStatus || logDates);
  const resetLogFilters = () => {
    setLogQ('');
    setLogAccount(undefined);
    setLogUser(undefined);
    setLogGroup(undefined);
    setLogModel(undefined);
    setLogStatus(undefined);
    setLogDates(null);
    setPage(1);
  };

  const scrollStrip = (dir) => {
    const el = stripRef.current;
    if (!el || !el.firstElementChild) return;
    const edges = Array.from(el.children, (item) => item.offsetLeft - el.firstElementChild.offsetLeft);
    const target = dir > 0
      ? edges.find((x) => x > el.scrollLeft + 2)
      : [...edges].reverse().find((x) => x < el.scrollLeft - 2);
    el.scrollTo({ left: target ?? (dir > 0 ? el.scrollWidth : 0), behavior: 'smooth' });
  };

  const ownerActions = (r) => {
    const one = [r.aid];
    const paused = admin ? r.stopped : r.paused;
    return (
      <Space size={4}>
        {!admin && (
          <>
            <Button size="small" type="link" onClick={() => setLimit(r)}>限额</Button>
            <Button size="small" type="link" onClick={() => api(`${url}/${r.aid}/runs`).then(setRuns).catch((e) => message.error(e.message))}>自检</Button>
          </>
        )}
        <Button size="small" type="link" onClick={() => act(paused ? 'resume' : 'pause', one)}>{paused ? '恢复' : '暂停'}</Button>
        <Button danger type="link" size="small" onClick={() => confirm(admin ? '删除' : '撤回', admin ? 'delete' : 'withdraw', one)}>
          {admin ? '删除' : '撤回'}
        </Button>
      </Space>
    );
  };

  const visibleApps = apps.filter((a) => manage || d.accounts.some((r) => r.app === a.id));

  const groupFilterOptions = manage
    ? [
        ...[...(c.choices || []), ...(c.disabled || [])].map((g) => ({
          value: g.name,
          keywords: g.name,
          label: <span className="entity-opt"><GroupIcon apps={g.apps || []} size={18} /><span>{g.name}</span></span>,
        })),
        {
          value: '__none__',
          keywords: '未分组 无分组',
          label: <span className="entity-opt"><FolderOutlined style={{ color: '#94a3b8', fontSize: 14 }} /><span>未分组</span></span>,
        },
      ]
    : [
        ...[...new Set(d.accounts.flatMap((a) => a.groups || []))].map((name) => {
          const appsList = d.accounts.find((r) => r.badges?.[name])?.badges[name]?.apps || [];
          return {
            value: name,
            keywords: name,
            label: <span className="entity-opt"><GroupIcon apps={appsList} size={18} /><span>{name}</span></span>,
          };
        }),
        ...(d.accounts.some((a) => !a.groups?.length)
          ? [{
              value: '__none__',
              keywords: '未分组 无分组',
              label: <span className="entity-opt"><FolderOutlined style={{ color: '#94a3b8', fontSize: 14 }} /><span>未分组</span></span>,
            }]
          : []),
      ];

  const adminFacets = d.facets || {};
  const ownerOptions = (adminFacets.owners || []).map((u) => ({
    value: u.username,
    keywords: u.username,
    label: (
      <span className="entity-opt">
        <LoadingIcon className="facet-avatar" src={u.avatar} fallback={u.username} size={18} />
        <span>{u.username}</span>
        <span className="oc-opt-count">{u.count}</span>
      </span>
    ),
  }));

  const proxyOptions = (adminFacets.proxies || []).map((p) => {
    let iconNode;
    if (p.kind === 'node') {
      iconNode = <ProxyTag proxy={{ region: p.region, port: p.port, note: p.note }} />;
    } else if (p.kind === 'direct') {
      iconNode = <span className="entity-opt"><Globe size={14} className="oc-ic-muted" /><span>{p.label}</span></span>;
    } else if (p.kind === 'custom') {
      iconNode = <span className="entity-opt"><Network size={14} className="oc-ic-self" /><span>{p.label}</span></span>;
    } else {
      iconNode = <span className="entity-opt"><AlertTriangle size={14} className="oc-ic-err" /><span>{p.label}</span></span>;
    }
    return {
      value: p.value,
      keywords: [p.label, p.region, p.note].filter(Boolean).join(' '),
      label: iconNode,
    };
  });

  const sortOptions = (manage
    ? [
        ['default', '默认排序'],
        ['calls', '今日调用最多'],
        ['tokens', '今日用量最高'],
        ['revenue', '今日扣费最高'],
        ['created_asc', '最早创建'],
      ]
    : [
        ['default', '默认排序'],
        ['calls', '今日调用最多'],
        ['tokens', '今日用量最高'],
        ['cached', '缓存读取最多'],
        admin ? ['revenue', '今日扣费最高'] : ['earned', '累计收益最高'],
      ]
  ).map(([value, text]) => ({
    value,
    label: <span className="entity-opt"><ArrowUpDown size={13} className="oc-ic-muted" /><span>{text}</span></span>,
  }));

  // Independent usage-table facet options for /hosting
  const logFacets = d.log_facets || {};
  const logModelIcons = logFacets.model_icons || settings?.model_icons || {};

  const logAccountOptions = (logFacets.accounts || []).map((a) => ({
    value: a.aid,
    keywords: [a.name, `#${a.aid}`, String(a.aid), a.short, a.app].filter(Boolean).join(' '),
    label: (
      <span className="entity-opt">
        <LoadingIcon src={a.icon} fallback={a.short || a.app || '#'} size={16} />
        <span>{a.name}</span>
        <span className="oc-opt-sub">#{a.aid}</span>
      </span>
    ),
  }));

  const logUserOptions = (logFacets.users || []).map((u) => ({
    value: u.username,
    keywords: u.username,
    label: (
      <span className="entity-opt">
        <LoadingIcon className="facet-avatar" src={u.avatar} fallback={u.username} size={18} />
        <span>{u.username}</span>
      </span>
    ),
  }));

  const logGroupOptions = (logFacets.groups || []).map((g) => ({
    value: g.name,
    keywords: g.name,
    label: (
      <span className="entity-opt">
        {!!g.apps?.length && <GroupIcon apps={g.apps} size={18} />}
        <span>{g.name}</span>
      </span>
    ),
  }));

  const logModelOptions = (logFacets.models || []).map((m) => ({
    value: m.model,
    keywords: [m.model, m.app].filter(Boolean).join(' '),
    label: (
      <span className="entity-opt">
        <ModelIcon
          app={{ id: m.app || 'gateway', icon: m.icon || '/static/icons/odai-logo.png' }}
          model={{ id: m.model, name: m.model }}
          icons={logModelIcons}
          size={16}
        />
        <span>{m.model}</span>
      </span>
    ),
  }));

  const logStatusOptions = [
    {
      value: 'ok',
      keywords: '成功 2xx 正常',
      label: <span className="entity-opt"><span className="oc-status-dot" data-state="ok" /><span>全部成功 (2xx)</span></span>,
    },
    {
      value: 'err',
      keywords: '失败 异常 错误 4xx 5xx',
      label: <span className="entity-opt"><span className="oc-status-dot" data-state="err" /><span>全部异常</span></span>,
    },
    ...(logFacets.statuses || []).map((code) => {
      const text = LOG_STATUS_LABELS[code] || String(code);
      const st = code >= 200 && code < 300 ? 'ok' : code === 429 ? 'warn' : 'err';
      return {
        value: String(code),
        keywords: `${code} ${text}`,
        label: <span className="entity-opt"><span className="oc-status-dot" data-state={st} /><span>{text}</span></span>,
      };
    }),
  ];

  const batchMenuItems = Object.entries({
    edit: '批量修改',
    test: '批量测试',
    approve: '通过审核',
    reject: '驳回申请',
    pause: '管理停用',
    resume: '恢复启用',
    delete: '删除账户',
  }).map(([key, label]) => ({
    key,
    label,
    danger: key === 'delete' || key === 'reject',
    onClick: async () => {
      if (key === 'edit') setBatch(true);
      else if (key === 'test') {
        for (const a of accounts.filter((item) => ids.includes(item.id))) {
          await run(a, 'test', { auto: true });
        }
      } else {
        confirm(label, key);
      }
    },
  }));

  return (
    <Flex vertical gap={12} className="oc-page">
      {manage ? (
        <div className="oc-panel oc-admin-panel">
          <div className="oc-toolbar-row">
            <Input
              size="small"
              allowClear
              prefix={<SearchOutlined />}
              placeholder="搜索名称、编号、所有者"
              aria-label="搜索账户"
              style={{ width: 224 }}
              value={q}
              onChange={(e) => { setIds([]); setQ(e.target.value); }}
            />
            <span className="oc-count-pill">共 <b>{d.totalRows}</b> 个账户</span>
            {ids.length > 0 && <span className="oc-selected-pill">已选 <b>{ids.length}</b></span>}
            <div className="oc-toolbar-right">
              <Dropdown disabled={!ids.length} trigger={['click']} menu={{ items: batchMenuItems }}>
                <Button size="small">批量操作{ids.length ? ` (${ids.length})` : ''} ▾</Button>
              </Dropdown>
              <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => { load(); refresh(true); }}>
                刷新
              </Button>
              <Button size="small" type="primary" icon={<PlusOutlined />} onClick={() => add()}>
                添加账户
              </Button>
            </div>
          </div>

          <div className="oc-facets">
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按应用筛选"
              placeholder="应用"
              optionFilterProp="keywords"
              popupMatchSelectWidth={200}
              value={appFilter}
              options={visibleApps.map(appOption)}
              onChange={(v) => { setIds([]); setAppFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              aria-label="按状态筛选"
              placeholder="状态"
              value={statusFilter}
              options={statusOptions}
              onChange={(v) => { setIds([]); setStatusFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按分组筛选"
              placeholder="分组"
              optionFilterProp="keywords"
              popupMatchSelectWidth={230}
              value={groupFilter}
              options={groupFilterOptions}
              onChange={(v) => { setIds([]); setGroupFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              aria-label="按来源筛选"
              placeholder="来源"
              value={originFilter}
              options={originOptions}
              onChange={(v) => { setIds([]); setOriginFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按所有者筛选"
              placeholder="所有者"
              optionFilterProp="keywords"
              popupMatchSelectWidth={200}
              value={ownerFilter}
              options={ownerOptions}
              onChange={(v) => { setIds([]); setOwnerFilter(v); }}
            />
            <Select
              size="small"
              allowClear
              showSearch
              aria-label="按代理节点筛选"
              placeholder="代理"
              optionFilterProp="keywords"
              popupMatchSelectWidth={220}
              value={proxyFilter}
              options={proxyOptions}
              onChange={(v) => { setIds([]); setProxyFilter(v); }}
            />
            <Select
              size="small"
              aria-label="排序方式"
              value={sortBy}
              options={sortOptions}
              popupMatchSelectWidth={160}
              onChange={(v) => { setIds([]); setSortBy(v); }}
            />
            {hasAdminFilter && (
              <Button size="small" type="link" onClick={resetAdminFilters}>重置</Button>
            )}
          </div>

          {batch && (
            <AccountBatch
              ids={ids}
              accounts={accounts}
              settings={settings}
              catalogs={catalogs}
              config={c}
              onClose={() => setBatch(false)}
              onDone={() => { setBatch(false); setIds([]); load(); refresh(true); }}
            />
          )}

          <OwnerCards
            load={loadModels}
            today={today}
            openAccount={openAccount}
            catalogs={catalogs}
            settings={settings}
            rows={d.accounts}
            accounts={accounts}
            apps={apps}
            admin={admin}
            manage
            loading={loading}
            ids={ids}
            I={setIds}
            state={accountState}
            act={act}
            confirm={confirm}
            who={who}
            page={page}
            P={setPage}
            totalRows={d.totalRows}
          />
        </div>
      ) : (
        <>
          <div className="oc-panel oc-hosting-top">
            <div className="oc-card-filters">
              <span className="oc-bar-title">
                我的账户
                <span className="oc-count-badge">
                  {hasCardFilter
                    ? `${cardRows.length} / ${d.accounts.length}`
                    : `${d.accounts.length}${!admin && c.limit ? ` / ${c.limit}` : ''}`}
                </span>
              </span>
              <Input
                size="small"
                allowClear
                prefix={<SearchOutlined />}
                placeholder="搜索账户 / 编号"
                aria-label="筛选账户卡片"
                value={q}
                onChange={(e) => setQ(e.target.value)}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按应用筛选卡片"
                placeholder="应用"
                optionFilterProp="keywords"
                popupMatchSelectWidth={190}
                value={appFilter}
                options={visibleApps.map(appOption)}
                onChange={setAppFilter}
              />
              <Select
                size="small"
                allowClear
                aria-label="按状态筛选卡片"
                placeholder="状态"
                value={statusFilter}
                options={statusOptions}
                onChange={setStatusFilter}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按分组筛选卡片"
                placeholder="分组"
                optionFilterProp="keywords"
                popupMatchSelectWidth={220}
                value={groupFilter}
                options={groupFilterOptions}
                onChange={setGroupFilter}
              />
              <Select
                size="small"
                aria-label="卡片排序"
                value={sortBy}
                options={sortOptions}
                popupMatchSelectWidth={160}
                onChange={setSortBy}
              />
              {hasCardFilter && (
                <Button size="small" type="link" onClick={resetCardFilters}>重置</Button>
              )}

              <div className="oc-toolbar-right">
                {!admin && (
                  <Tooltip title={`开启后可调用自己托管的账户，自用同样收取 ${c.fee}% 手续费`}>
                    <span className="oc-own-toggle">
                      <span>允许自用</span>
                      <Switch size="small" checked={d.own} onChange={(allowed) => act('own', [], { allowed })} />
                    </span>
                  </Tooltip>
                )}
                {cardRows.length > 0 && (
                  <Space size={4}>
                    <Button size="small" aria-label="向左滚动账户" icon={<ChevronLeft size={14} />} onClick={() => scrollStrip(-1)} />
                    <Button size="small" aria-label="向右滚动账户" icon={<ChevronRight size={14} />} onClick={() => scrollStrip(1)} />
                  </Space>
                )}
                <Button
                  size="small"
                  type="primary"
                  icon={<PlusOutlined />}
                  disabled={!admin && (!c.apps.length || (!!c.limit && d.accounts.length >= c.limit))}
                  onClick={() => (admin ? add() : setUpload(true))}
                >
                  {admin ? '添加账户' : '提交托管'}
                </Button>
              </div>
            </div>

            <OwnerCards
              load={loadModels}
              today={today}
              openAccount={openAccount}
              catalogs={catalogs}
              settings={settings}
              rows={cardRows}
              accounts={accounts}
              apps={apps}
              admin={admin}
              manage={false}
              state={accountState}
              who={who}
              stripRef={stripRef}
              open={(r) => {
                const a = accounts.find((item) => item.id === r.aid);
                if (admin && a) openAccount(a, 'overview');
                else setFocus(r);
              }}
            />

            {!!d.decisions?.length && (
              <div className="oc-decisions">
                {d.decisions.map((r, i) => (
                  <span key={i} className="oc-decision-item">
                    <span>{r.created_at?.slice(0, 16)}</span>
                    <b>{r.name}</b>
                    <span>{r.reason}</span>
                  </span>
                ))}
              </div>
            )}
          </div>

          <div className="oc-panel oc-usage-panel">
            <div className="oc-toolbar-row">
              <Input
                size="small"
                allowClear
                prefix={<SearchOutlined />}
                placeholder="搜索模型、账户、用户"
                aria-label="搜索使用记录"
                style={{ width: 210 }}
                value={logQ}
                onChange={(e) => setLogQ(e.target.value)}
              />
              <DatePicker.RangePicker
                size="small"
                value={logDates}
                onChange={setLogDates}
                placeholder={['开始日期', '结束日期']}
              />
              <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => { load(); refresh(true); }}>
                刷新
              </Button>
              {hasLogFilter && (
                <Button size="small" type="link" onClick={resetLogFilters}>重置</Button>
              )}
              <div className="oc-toolbar-right">
                <span className="oc-summary-pill">
                  <span>{(d.count || 0).toLocaleString('zh-CN')} 条</span>
                  <span className="oc-summary-sep" />
                  <span>{admin ? '累计扣费' : '累计收益'} <b>{fmtOD(d.total)}</b> OD币</span>
                </span>
              </div>
            </div>

            <div className="oc-facets">
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按账户筛选记录"
                placeholder="账户"
                optionFilterProp="keywords"
                popupMatchSelectWidth={240}
                value={logAccount}
                options={logAccountOptions}
                onChange={setLogAccount}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按调用用户筛选记录"
                placeholder="调用用户"
                optionFilterProp="keywords"
                popupMatchSelectWidth={200}
                value={logUser}
                options={logUserOptions}
                onChange={setLogUser}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按分组筛选记录"
                placeholder="分组"
                optionFilterProp="keywords"
                popupMatchSelectWidth={230}
                value={logGroup}
                options={logGroupOptions}
                onChange={setLogGroup}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按模型筛选记录"
                placeholder="模型"
                optionFilterProp="keywords"
                popupMatchSelectWidth={240}
                value={logModel}
                options={logModelOptions}
                onChange={setLogModel}
              />
              <Select
                size="small"
                allowClear
                showSearch
                aria-label="按状态筛选记录"
                placeholder="状态"
                optionFilterProp="keywords"
                popupMatchSelectWidth={180}
                value={logStatus}
                options={logStatusOptions}
                onChange={setLogStatus}
              />
            </div>

            <Table
              size="small"
              className="usage-table record-table"
              rowKey="log_id"
              loading={loading}
              scroll={{ x: 1300 }}
              dataSource={d.logs}
              rowClassName={(r) => (r.status_code != null && Number(r.status_code) >= 400 ? 'record-failed-row' : '')}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无使用记录" /> }}
              pagination={{
                pageSize: 25,
                current: page,
                total: d.count,
                onChange: setPage,
                showSizeChanger: false,
                showTotal: (t) => `共 ${t} 条`,
              }}
              columns={recordColumns(who, admin, pair)}
            />
          </div>
        </>
      )}

      {focus && (
        <OwnerDetail
          key={focus.aid}
          account={{ profile: {}, rules: {}, ...accounts.find((a) => a.id === focus.aid), id: focus.aid, name: focus.name, app: focus.app }}
          app={apps.find((a) => a.id === focus.app) || { id: focus.app, short: focus.app }}
          settings={settings}
          catalog={catalogs[focus.aid]}
          onReload={() => refresh(true)}
          onClose={() => setFocus(null)}
          canUpdate={false}
          canExecute={false}
          canDelete={false}
          ownerActions={<div onClick={(e) => { if (e.target.closest('button')) setFocus(null); }}>{ownerActions(focus)}</div>}
        />
      )}

      <Modal
        title="提交托管"
        open={upload}
        onCancel={() => setUpload(false)}
        okText="选择应用"
        okButtonProps={{ disabled: !agree || percent == null }}
        onOk={() => { setUpload(false); setAgree(false); add({ apps: c.apps, gid, percent, total: totalQuota }); }}
      >
        <Select style={{ width: '100%', marginBlock: 16 }} allowClear placeholder="申请分组（可由管理员分配）" options={groupOptions(c)} onChange={setGid} />
        <Flex vertical gap={12} style={{ marginBottom: 16 }}>
          <Flex align="center" justify="space-between">
            最多使用总额度
            <InputNumber suffix="%" min={0} max={100} precision={0} value={percent} onChange={setPercent} />
          </Flex>
          {percent < 100 && (
            <>
              <Flex align="center" justify="space-between">
                余额或积分总额
                <InputNumber min={0} value={totalQuota} onChange={setTotalQuota} />
              </Flex>
              <small>订阅自动读取剩余额度。无法核实时暂停分配。单次请求可能跨过保护线。</small>
            </>
          )}
        </Flex>
        <Checkbox checked={agree} onChange={(e) => setAgree(e.target.checked)}>
          我有权共享该账户，授权平台审核、测试并向其他用户提供调用。调用会消耗上游额度，平台收取 {c.fee}% 手续费。
        </Checkbox>
      </Modal>

      <Modal title="共享限额" open={!!limit} onCancel={() => setLimit(null)} onOk={() => act('limits', [limit.aid], limit)}>
        {limit && [
          ['percent', '最多使用总额度 (%)'],
          ['total', '余额或积分总额（订阅窗口自动读取）'],
          ['calls', '每日调用上限'],
          ['tokens', '每日 Token 上限'],
          ['images', '每日生图上限'],
        ].map(([k, v]) => (
          <Flex justify="space-between" style={{ marginBlock: 12 }} key={k}>
            {v}
            <InputNumber min={0} max={k === 'percent' ? 100 : undefined} value={limit[k]} onChange={(x) => setLimit({ ...limit, [k]: x })} />
          </Flex>
        ))}
        每日上限为 0 表示不限。每次调度前检查，单次请求可能跨过限制。比例低于 100% 且额度无法核实时暂停分配。
      </Modal>

      <Modal title="自检记录" open={!!runs} footer={null} onCancel={() => setRuns(null)}>
        <Table
          size="small"
          rowKey="id"
          dataSource={runs}
          columns={[col('时间', 'created_at'), col('任务', 'kind'), col('状态', 'status'), col('耗时', 'duration_ms')]}
        />
      </Modal>
    </Flex>
  );
}
