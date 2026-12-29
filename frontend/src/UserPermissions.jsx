import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  App as AntApp, Avatar, Button, Card, Checkbox, DatePicker, Flex, Input, InputNumber,
  Modal, Segmented, Select, Space, Switch, Table, Tag, Typography,
} from 'antd';
import {
  ReloadOutlined, SafetyCertificateOutlined, SearchOutlined, UserOutlined, WalletOutlined,
} from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { balanceDeltaError } from './formValidation.mjs';
import {
  DEFAULT_VIEWER_PERMISSIONS,
  filterAndSortUsers,
  formatCompactOD,
  formatExactInt,
  formatRelativeActive,
  formatUserTokens,
  isCustomViewerPerms,
  splitDateTime,
  summarizeUsers,
} from './userManagement.mjs';

const INITIAL_FILTERS = {
  q: '',
  role: 'all',
  perm: undefined,
  status: undefined,
  audit: undefined,
  activity: undefined,
  dates: null,
  sort: 'id_asc',
};

const ACTIVITY_OPTIONS = [
  { value: 'active_today', label: '今日活跃' },
  { value: 'used_today', label: '今日有调用' },
  { value: 'active_7d', label: '近 7 天活跃' },
  { value: 'has_balance', label: '有余额 (>0)' },
  { value: 'zero_balance', label: '零余额' },
  { value: 'has_usage', label: '有调用记录' },
  { value: 'never_used', label: '从未调用' },
];

const SORT_OPTIONS = [
  { value: 'id_asc', label: '默认排序' },
  { value: 'last_active_desc', label: '最近活跃' },
  { value: 'today_tokens_desc', label: '今日用量' },
  { value: 'total_tokens_desc', label: '总 Token' },
  { value: 'balance_desc', label: 'OD币余额' },
  { value: 'created_desc', label: '最新注册' },
];

export default function UserPermissions({ currentUserId, onAuditChange, asPage = false, onBalanceChanged }) {
  const { message } = AntApp.useApp();
  const [users, setUsers] = useState([]);
  const [meta, setMeta] = useState([]);
  const [defaultViewerPerms, setDefaultViewerPerms] = useState(DEFAULT_VIEWER_PERMISSIONS);
  const [today, setToday] = useState('');
  const [loading, setLoading] = useState(true);
  const [savingId, setSavingId] = useState(null);

  const [filters, setFilters] = useState(INITIAL_FILTERS);

  const [balUser, setBalUser] = useState(null);
  const [balDelta, setBalDelta] = useState(10);
  const [balReason, setBalReason] = useState('');
  const [balSaving, setBalSaving] = useState(false);

  const [permUser, setPermUser] = useState(null);
  const [draftRole, setDraftRole] = useState('viewer');
  const [draftPerms, setDraftPerms] = useState([]);
  const [permSaving, setPermSaving] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api('/api/users');
      setUsers(res.users || []);
      setMeta(res.permissions_meta || []);
      if (Array.isArray(res.default_viewer_permissions) && res.default_viewer_permissions.length) {
        setDefaultViewerPerms(res.default_viewer_permissions);
      }
      if (res.today) setToday(res.today);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => { load(); }, [load]);

  const isCurrentSuperadmin = useMemo(
    () => users.some((u) => u.id === currentUserId && u.role === 'superadmin'),
    [users, currentUserId],
  );

  const permLabelMap = useMemo(
    () => Object.fromEntries(meta.map((item) => [item.key, item.label])),
    [meta],
  );

  const allPermKeys = useMemo(() => meta.map((item) => item.key), [meta]);

  const setFilter = useCallback((key, value) => {
    setFilters((prev) => ({ ...prev, [key]: value }));
  }, []);

  const hasActiveFilters = Boolean(
    filters.q.trim()
    || filters.role !== 'all'
    || filters.perm
    || filters.status
    || filters.audit
    || filters.activity
    || (filters.dates && (filters.dates[0] || filters.dates[1]))
    || filters.sort !== 'id_asc',
  );

  const visibleUsers = useMemo(() => filterAndSortUsers(users, {
    q: filters.q,
    role: filters.role,
    perm: filters.perm,
    status: filters.status,
    audit: filters.audit,
    activity: filters.activity,
    dateStart: filters.dates?.[0] ? filters.dates[0].format('YYYY-MM-DD') : '',
    dateEnd: filters.dates?.[1] ? filters.dates[1].format('YYYY-MM-DD') : '',
    sort: filters.sort,
  }, { defaultViewerPerms, today }), [users, filters, defaultViewerPerms, today]);

  const summary = useMemo(() => summarizeUsers(visibleUsers, today), [visibleUsers, today]);

  async function patchUser(userId, body) {
    setSavingId(userId);
    try {
      const res = await api(`/api/users/${userId}`, { method: 'PATCH', body });
      setUsers((prev) => prev.map((item) => (item.id === userId ? { ...item, ...res.user } : item)));
      if ('content_audit' in body) {
        if (userId === currentUserId) onAuditChange?.(res.user.content_audit);
        message.success(
          res.user.content_audit === 'pending'
            ? '等待用户确认审计告知'
            : body.content_audit
              ? '内容审计已开启'
              : '内容审计已关闭',
        );
      } else if ('enabled' in body && Object.keys(body).length === 1) {
        message.success(body.enabled ? '账户已启用' : '账户已停用');
      } else {
        message.success('权限已更新');
      }
      return res.user;
    } catch (err) {
      message.error(err.message);
      return null;
    } finally {
      setSavingId(null);
    }
  }

  function openPermModal(row) {
    setPermUser(row);
    setDraftRole(row.role);
    setDraftPerms(Array.isArray(row.permissions) ? [...row.permissions] : []);
  }

  async function submitPermissions() {
    if (!permUser) return;
    const body = draftRole === 'superadmin'
      ? { role: 'superadmin' }
      : { role: 'viewer', permissions: draftPerms };
    setPermSaving(true);
    try {
      const updated = await patchUser(permUser.id, body);
      if (updated) setPermUser(null);
    } finally {
      setPermSaving(false);
    }
  }

  async function submitBalance() {
    if (!balUser) return;
    const problem = balanceDeltaError(balDelta);
    if (problem) { message.error(problem); return; }
    setBalSaving(true);
    try {
      const res = await api(`/api/admin/users/${balUser.id}/balance`, {
        method: 'POST',
        body: { delta_od: Number(balDelta || 0), reason: balReason },
      });
      setUsers((prev) => prev.map((u) => (u.id === balUser.id ? { ...u, balance_od: res.balance_after } : u)));
      if (balUser.id === currentUserId) onBalanceChanged?.(res.balance_after);
      message.success(`已调整 ${balUser.username} 余额至 ${fmtOD(res.balance_after)} OD币`);
      setBalUser(null);
      setBalReason('');
    } catch (err) {
      message.error(err.message);
    } finally {
      setBalSaving(false);
    }
  }

  const permChanged = useMemo(() => {
    if (!permUser) return false;
    if (draftRole !== permUser.role) return true;
    if (draftRole === 'superadmin') return false;
    const a = [...new Set(draftPerms)].sort();
    const b = [...new Set(permUser.permissions || [])].sort();
    return a.length !== b.length || a.some((v, idx) => v !== b[idx]);
  }, [permUser, draftRole, draftPerms]);

  const columns = [
    {
      title: '用户',
      dataIndex: 'username',
      key: 'username',
      width: 204,
      render: (name, row) => (
        <div className="usr-identity">
          <Avatar className="usr-avatar" size={28} alt="" src={row.avatar || undefined} icon={<UserOutlined aria-hidden />} />
          <div className="usr-identity-body">
            <div className="usr-identity-top">
              <Tooltip title={name}><span className="usr-name">{name}</span></Tooltip>
              <span className="usr-id">#{row.id}</span>
              {row.id === currentUserId && <Tag color="blue" bordered={false} className="usr-self-tag">当前</Tag>}
            </div>
            {row.email && (
              <Tooltip title={row.email}>
                <span className="usr-email">{row.email}</span>
              </Tooltip>
            )}
          </div>
        </div>
      ),
    },
    {
      title: '角色与权限',
      dataIndex: 'role',
      key: 'role',
      width: 128,
      render: (role, row) => {
        const isSuper = role === 'superadmin';
        const perms = Array.isArray(row.permissions) ? row.permissions : [];
        const custom = isCustomViewerPerms(row, defaultViewerPerms);
        const grantedText = isSuper
          ? '拥有全部系统权限'
          : perms.length
            ? perms.map((k) => permLabelMap[k] || k).join('、')
            : '无任何细粒度权限';
        return (
          <Tooltip
            title={(
              <div className="usr-tip">
                <div>{isSuper ? '超级管理员' : `普通用户（${perms.length}/${meta.length || 8} 项权限）`}</div>
                <div className="usr-tip-sub">{grantedText}</div>
                {isCurrentSuperadmin && <div className="usr-tip-hint">点击设置角色与权限颗粒</div>}
              </div>
            )}
          >
            <button
              type="button"
              className={`usr-role-tag${isSuper ? ' is-super' : ''}${custom ? ' is-custom' : ''}`}
              disabled={savingId === row.id}
              aria-label={`设置 ${row.username} 角色与权限`}
              onClick={() => openPermModal(row)}
            >
              {isSuper && <SafetyCertificateOutlined aria-hidden className="usr-role-ico" />}
              <span>{isSuper ? '超级管理员' : '普通用户'}</span>
              {custom && <span className="usr-perm-badge">{perms.length}/{meta.length || 8}</span>}
            </button>
          </Tooltip>
        );
      },
    },
    {
      title: 'OD币余额',
      dataIndex: 'balance_od',
      key: 'balance_od',
      width: 156,
      sorter: (a, b) => (Number(a.balance_od) || 0) - (Number(b.balance_od) || 0),
      render: (v, row) => (
        <Space size={6} className="usr-balance">
          <Tag color="gold" className="usr-bal-tag">{fmtOD(v)}</Tag>
          <Button
            size="small"
            type="link"
            icon={<WalletOutlined aria-hidden />}
            style={{ padding: 0 }}
            onClick={() => { setBalUser(row); setBalDelta(10); setBalReason(''); }}
          >
            调账
          </Button>
        </Space>
      ),
    },
    {
      title: '今日使用',
      dataIndex: 'today_tokens',
      key: 'today_tokens',
      width: 138,
      sorter: (a, b) => ((Number(a.today_tokens) || 0) - (Number(b.today_tokens) || 0))
        || ((Number(a.today_requests) || 0) - (Number(b.today_requests) || 0)),
      render: (_, row) => {
        const calls = Number(row.today_requests) || 0;
        const tokens = Number(row.today_tokens) || 0;
        const cost = Number(row.today_cost_od) || 0;
        if (!calls && !tokens) {
          return <span className="usr-muted">—</span>;
        }
        return (
          <Tooltip
            title={(
              <div className="usr-tip">
                <div>今日调用：{formatExactInt(calls)} 次</div>
                <div>今日 Token：{formatExactInt(tokens)}</div>
                <div>今日消费：{fmtOD(cost)} OD币</div>
              </div>
            )}
          >
            <div className="usr-metric">
              <div className="usr-metric-main">
                <b>{formatUserTokens(tokens)}</b>
                <span>{formatExactInt(calls)} 次</span>
              </div>
              <small>{cost > 0 ? `${formatCompactOD(cost)} OD` : '0 OD'}</small>
            </div>
          </Tooltip>
        );
      },
    },
    {
      title: '总 Token',
      dataIndex: 'total_tokens',
      key: 'total_tokens',
      width: 146,
      sorter: (a, b) => ((Number(a.total_tokens) || 0) - (Number(b.total_tokens) || 0))
        || ((Number(a.total_requests) || 0) - (Number(b.total_requests) || 0)),
      render: (_, row) => {
        const calls = Number(row.total_requests) || 0;
        const tokens = Number(row.total_tokens) || 0;
        const cost = Number(row.total_cost_od) || 0;
        if (!calls && !tokens) {
          return (
            <div className="usr-metric is-empty">
              <div className="usr-metric-main"><span>0</span></div>
              <small>{row.key_count ? `${row.key_count} 个 Key` : '暂无调用'}</small>
            </div>
          );
        }
        return (
          <Tooltip
            title={(
              <div className="usr-tip">
                <div>总 Token：{formatExactInt(tokens)}</div>
                <div>输入 / 输出：{formatExactInt(row.total_prompt_tokens)} / {formatExactInt(row.total_completion_tokens)}</div>
                <div>缓存读取：{formatExactInt(row.total_cache_read_tokens)}</div>
                <div>累计调用：{formatExactInt(calls)} 次 · 消费 {fmtOD(cost)} OD币</div>
                <div>API Key：{row.key_count || 0} 个</div>
              </div>
            )}
          >
            <div className="usr-metric">
              <div className="usr-metric-main"><b>{formatUserTokens(tokens)}</b></div>
              <small>{formatExactInt(calls)} 次 · {formatCompactOD(cost)} OD</small>
            </div>
          </Tooltip>
        );
      },
    },
    {
      title: '最近活跃',
      dataIndex: 'last_active_at',
      key: 'last_active_at',
      width: 132,
      sorter: (a, b) => String(a.last_active_at || '').localeCompare(String(b.last_active_at || '')),
      render: (val, row) => {
        const rel = formatRelativeActive(val);
        if (!val) {
          return <span className="usr-muted">从未活跃</span>;
        }
        return (
          <Tooltip
            title={(
              <div className="usr-tip">
                <div>最近活跃：{val}</div>
                {row.last_api_at && <div>最近 API 调用：{row.last_api_at}</div>}
                {row.last_login_at && <div>最近面板活跃：{row.last_login_at}</div>}
              </div>
            )}
          >
            <div className="usr-time">
              <span className="usr-active-main">
                {rel.live && <i className="usr-live-dot" aria-hidden="true" />}
                <b>{rel.label}</b>
              </span>
              {rel.sub && <small>{rel.sub}</small>}
            </div>
          </Tooltip>
        );
      },
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 118,
      sorter: (a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')),
      render: (val) => {
        const { date, time } = splitDateTime(val);
        return (
          <div className="usr-time">
            <span>{date}</span>
            {time && <small>{time}</small>}
          </div>
        );
      },
    },
    ...(isCurrentSuperadmin ? [{
      title: '内容审计',
      key: 'content_audit',
      width: 84,
      render: (_, row) => (
        <Flex vertical gap={4} align="start">
          <Switch
            size="small"
            aria-label={`${row.username} 内容审计`}
            checked={['pending', 'active'].includes(row.content_audit)}
            disabled={savingId !== null}
            onChange={(v) => patchUser(row.id, { content_audit: v })}
          />
          {row.content_audit === 'pending' && <Tag color="gold" bordered={false} style={{ margin: 0 }}>待确认</Tag>}
        </Flex>
      ),
    }] : []),
    {
      title: '状态',
      dataIndex: 'enabled',
      key: 'enabled',
      width: 68,
      render: (enabled, row) => {
        const isSelf = row.id === currentUserId;
        const sw = (
          <Switch
            size="small"
            aria-label={`启用 ${row.username}`}
            checked={enabled}
            disabled={isSelf}
            loading={savingId === row.id}
            onChange={(nextEnabled) => patchUser(row.id, { enabled: nextEnabled })}
          />
        );
        return isSelf ? <Tooltip title="不能停用当前登录账户">{sw}</Tooltip> : sw;
      },
    },
  ];

  const isEditingSelf = Boolean(permUser && permUser.id === currentUserId);
  const canEditPerm = isCurrentSuperadmin;

  const content = (
    <Flex vertical gap={10}>
      <div className="usr-toolbar">
        <Flex wrap gap={8} align="center" className="usr-toolbar-left">
          <Input
            size="small"
            allowClear
            prefix={<SearchOutlined aria-hidden />}
            placeholder="搜索用户名、邮箱或 #ID"
            aria-label="搜索用户"
            value={filters.q}
            onChange={(e) => setFilter('q', e.target.value)}
            style={{ width: 204 }}
          />
          <Segmented
            size="small"
            aria-label="按角色筛选"
            value={filters.role}
            onChange={(v) => setFilter('role', v)}
            options={[
              { value: 'all', label: '全部' },
              { value: 'superadmin', label: '超管' },
              { value: 'viewer', label: '普通' },
              { value: 'custom', label: '自定义权限' },
            ]}
          />
          <Select
            size="small"
            aria-label="排序方式"
            value={filters.sort}
            onChange={(v) => setFilter('sort', v)}
            style={{ width: 112 }}
            options={SORT_OPTIONS}
          />
        </Flex>

        <Flex align="center" gap={10} className="usr-toolbar-right">
          <div className="usr-summary" aria-label="用户统计摘要">
            <span><b>{summary.count}</b>{summary.count !== users.length ? `/${users.length}` : ''} 人</span>
            <i aria-hidden="true" />
            <span>今日活跃 <b>{summary.activeToday}</b></span>
            <i aria-hidden="true" />
            <span>今日 <b>{formatUserTokens(summary.todayTokens)}</b></span>
            <i aria-hidden="true" />
            <span>总计 <b>{formatUserTokens(summary.totalTokens)}</b></span>
          </div>
          <Button
            size="small"
            icon={<ReloadOutlined aria-hidden />}
            onClick={load}
            loading={loading}
          >
            刷新
          </Button>
        </Flex>
      </div>

      <Flex wrap gap={7} align="center" className="usr-facets">
        <Select
          size="small"
          allowClear
          aria-label="按权限颗粒筛选"
          placeholder="权限颗粒"
          value={filters.perm}
          onChange={(v) => setFilter('perm', v)}
          style={{ width: 144 }}
          options={meta.map((item) => ({ value: item.key, label: item.label }))}
        />
        <Select
          size="small"
          allowClear
          aria-label="按活跃与用量筛选"
          placeholder="活跃 / 用量"
          value={filters.activity}
          onChange={(v) => setFilter('activity', v)}
          style={{ width: 132 }}
          options={ACTIVITY_OPTIONS}
        />
        <Select
          size="small"
          allowClear
          aria-label="按状态筛选"
          placeholder="状态"
          value={filters.status}
          onChange={(v) => setFilter('status', v)}
          style={{ width: 102 }}
          options={[
            { value: 'enabled', label: '已启用' },
            { value: 'disabled', label: '已停用' },
          ]}
        />
        {isCurrentSuperadmin && (
          <Select
            size="small"
            allowClear
            aria-label="按内容审计筛选"
            placeholder="内容审计"
            value={filters.audit}
            onChange={(v) => setFilter('audit', v)}
            style={{ width: 112 }}
            options={[
              { value: 'active', label: '已开启' },
              { value: 'pending', label: '待确认' },
              { value: 'off', label: '已关闭' },
            ]}
          />
        )}
        <DatePicker.RangePicker
          size="small"
          aria-label="按创建时间筛选"
          value={filters.dates}
          onChange={(v) => setFilter('dates', v)}
          placeholder={['注册开始', '注册结束']}
        />
        {hasActiveFilters && (
          <Button
            size="small"
            type="link"
            style={{ paddingInline: 4 }}
            onClick={() => setFilters(INITIAL_FILTERS)}
          >
            重置
          </Button>
        )}
      </Flex>

      <Table
        rowKey="id"
        size="small"
        className="usr-table"
        loading={loading}
        dataSource={visibleUsers}
        columns={columns}
        locale={{ emptyText: hasActiveFilters ? '没有符合筛选条件的用户' : '暂无用户' }}
        pagination={{ pageSize: 20, showSizeChanger: false, hideOnSinglePage: true, showTotal: (total) => `共 ${total} 个用户` }}
        scroll={{ x: 'max-content' }}
      />

      <Modal
        open={Boolean(permUser)}
        className="usr-perm-modal"
        title={`角色与权限设置 · ${permUser?.username || ''}`}
        width={520}
        onCancel={() => setPermUser(null)}
        onOk={submitPermissions}
        okText="保存设置"
        cancelText="取消"
        confirmLoading={permSaving}
        okButtonProps={{ disabled: !canEditPerm || !permChanged }}
        destroyOnHidden
      >
        {permUser && (
          <Flex vertical gap={16} style={{ paddingTop: 4 }}>
            <div className="usr-modal-head">
              <Avatar className="usr-avatar" size={34} alt="" src={permUser.avatar || undefined} icon={<UserOutlined aria-hidden />} />
              <div className="usr-modal-user">
                <div className="usr-identity-top">
                  <span className="usr-name">{permUser.username}</span>
                  <span className="usr-id">#{permUser.id}</span>
                  {isEditingSelf && <Tag color="blue" bordered={false} className="usr-self-tag">当前</Tag>}
                </div>
                <span className="usr-email">{permUser.email || `注册于 ${permUser.created_at || '—'}`}</span>
              </div>
            </div>

            <div className="usr-modal-section">
              <div className="usr-modal-label">账户角色</div>
              <Segmented
                block
                aria-label="选择账户角色"
                value={draftRole}
                disabled={!canEditPerm || isEditingSelf}
                onChange={(nextRole) => {
                  setDraftRole(nextRole);
                  if (nextRole === 'superadmin') {
                    setDraftPerms(allPermKeys);
                  } else if (permUser.role === 'superadmin') {
                    setDraftPerms([...defaultViewerPerms]);
                  }
                }}
                options={[
                  { value: 'viewer', label: '普通用户' },
                  { value: 'superadmin', label: '超级管理员' },
                ]}
              />
              {isEditingSelf && (
                <div className="usr-modal-note">不能降权当前登录的管理员账户</div>
              )}
            </div>

            <div className="usr-modal-section">
              <Flex justify="space-between" align="center">
                <div className="usr-modal-label">
                  权限颗粒
                  <span className="usr-modal-count">
                    {draftRole === 'superadmin' ? `${allPermKeys.length}/${allPermKeys.length}` : `${draftPerms.length}/${allPermKeys.length}`}
                  </span>
                </div>
                {canEditPerm && draftRole !== 'superadmin' && (
                  <Space size={4}>
                    <Button size="small" type="link" style={{ paddingInline: 4 }} onClick={() => setDraftPerms([...defaultViewerPerms])}>
                      默认
                    </Button>
                    <Button size="small" type="link" style={{ paddingInline: 4 }} onClick={() => setDraftPerms([...allPermKeys])}>
                      全选
                    </Button>
                    <Button size="small" type="link" style={{ paddingInline: 4 }} onClick={() => setDraftPerms([])}>
                      清空
                    </Button>
                  </Space>
                )}
              </Flex>

              {draftRole === 'superadmin' ? (
                <div className="usr-super-banner">
                  <SafetyCertificateOutlined aria-hidden />
                  <span>超级管理员默认拥有全部 {allPermKeys.length} 项权限，无需单独勾选</span>
                </div>
              ) : (
                <div className="usr-perm-grid">
                  {meta.map((item) => {
                    const checked = draftPerms.includes(item.key);
                    return (
                      <label
                        key={item.key}
                        className={`usr-perm-item${checked ? ' is-checked' : ''}${!canEditPerm ? ' is-disabled' : ''}`}
                      >
                        <Checkbox
                          checked={checked}
                          disabled={!canEditPerm}
                          onChange={(e) => {
                            const on = e.target.checked;
                            setDraftPerms((prev) => (
                              on ? [...new Set([...prev, item.key])] : prev.filter((k) => k !== item.key)
                            ));
                          }}
                        />
                        <span>{item.label}</span>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>
          </Flex>
        )}
      </Modal>

      <Modal
        open={Boolean(balUser)}
        title={`调整 OD币余额 · ${balUser?.username || ''}`}
        onCancel={() => setBalUser(null)}
        onOk={submitBalance}
        confirmLoading={balSaving}
        destroyOnHidden
      >
        <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Typography.Text type="secondary">
            当前余额：{fmtOD(balUser?.balance_od)} OD币（正数为充值，负数为扣减）
          </Typography.Text>
          <InputNumber aria-label="调账金额" value={balDelta} onChange={(v) => setBalDelta(v)} step={5} style={{ width: '100%' }} addonAfter="OD币" />
          <Input aria-label="调账原因备注" placeholder="调账原因备注（选填）" value={balReason} onChange={(e) => setBalReason(e.target.value)} maxLength={120} />
        </Space>
      </Modal>
    </Flex>
  );

  return asPage
    ? <Card size="small" className="users-panel">{content}</Card>
    : <div className="users-panel users-panel-embedded">{content}</div>;
}
