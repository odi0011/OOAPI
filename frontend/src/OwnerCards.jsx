import { useRef, useState, useEffect } from 'react';
import { Button, Empty, Table, Tag } from 'antd';
import { HoverDropdown, HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { MoreOutlined } from '@ant-design/icons';
import { Image as ImageIcon, Activity, Layers, Database } from 'lucide-react';
import { GroupFactor, GroupIcon, GroupAccessBadge } from './GroupIcon';
import LoadingIcon from './LoadingIcon';
import CacheRing from './CacheRing';
import { LogGroup, Tokens, Timing } from './UsageCells';
import { CheckinTag } from './Dashboard';
import { QuotaRing } from './StatusBars';
import { accountBalance } from './AccountFacts';
import { fmtOD, runState } from './shared';
import { ModelRow, ModelIcon } from './Models';
import { NativeModel } from './LogDetail';
import { ProxyTag, regionColor } from './proxyTags';
import './owner-cards.css';

const compactNum = (n) => Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 }).format(n || 0);

const STATUS_COLORS = {
  已启用: 'success',
  待审核: 'warning',
  待设置额度: 'processing',
  探测恢复中: 'error',
  管理停用: 'error',
  已暂停: 'default',
  未分配: 'default',
  已驳回: 'error',
  已撤回: 'default',
};

function GroupChip({ name, badge = {} }) {
  const disabled = name.endsWith('（停用）');
  const label = disabled ? name.slice(0, -4) : name;
  return (
    <span className={`oc-group${disabled ? ' is-disabled' : ''}`} data-access={badge.visibility}>
      {!!badge.apps?.length && <GroupIcon apps={badge.apps} size={17} />}
      <Tooltip title={name}><span className="oc-group-name">{label}</span></Tooltip>
      <GroupFactor value={badge.factor} />
      <GroupAccessBadge visibility={badge.visibility} />
      {disabled && <Tag bordered={false} style={{ fontSize: 10, lineHeight: '15px', paddingInline: 4 }}>停用</Tag>}
    </span>
  );
}

function Balance({ a, c, app }) {
  if (!a) return <span className="oc-muted">—</span>;
  const [label, value] = accountBalance(a, app?.login_mode === 'relay', c?.balance);
  const v = c?.balance?.values || {};
  const hasWindows = !!v.windows?.length;
  const hasImg = Number.isInteger(v.image_gen_remaining) && v.image_gen_remaining >= 0;
  return (
    <div className="oc-quota">
      {(!hasWindows || label === '点数') && (
        <Tag bordered={false} color={value === '—' ? 'default' : 'cyan'}>
          {label} {value}
        </Tag>
      )}
      {v.windows?.map((w, i) => <QuotaRing key={i} period={w} />)}
      {hasImg && (
        <span className="quota-period image-quota" aria-label={`生图剩余${v.image_gen_remaining}次`}>
          <ImageIcon size={13} aria-hidden="true" />{v.image_gen_remaining}次
        </span>
      )}
    </div>
  );
}

function ProxyCell({ a, row }) {
  if (a?.proxy) return <ProxyTag proxy={a.proxy} />;
  const route = a?.proxy_route || row.proxy_route || '直连';
  if (route === '代理不可用') return <Tag bordered={false} color="error">{route}</Tag>;
  if (row.proxy_region) return <Tag bordered={false} color={regionColor(row.proxy_region)}>{route}</Tag>;
  if (route === '独立代理') return <Tag bordered={false} color="geekblue">{route}</Tag>;
  return <Tag bordered={false}>{route}</Tag>;
}

function wheel(e) {
  const el = e.currentTarget;
  if (e.ctrlKey) return;
  const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
  const max = el.scrollWidth - el.clientWidth;
  const isGroups = el.classList.contains('oc-groups');
  if (!delta || max <= 0) return;
  if (isGroups && !e.shiftKey && !e.deltaX) {
    const strip = el.closest('.oc-strip');
    if (strip && strip.scrollWidth > strip.clientWidth) return;
  }
  const target = Math.min(max, Math.max(0, el.scrollLeft + delta * (e.deltaMode === 1 ? 32 : e.deltaMode === 2 ? el.clientWidth : 1)));
  if (isGroups && Math.abs(target - el.scrollLeft) < 1) return;
  e.preventDefault();
  e.stopPropagation();
  el.scrollLeft = target < 2 ? 0 : max - target < 2 ? max : target;
}

function Rail({ className, railRef, children, label = '横向滚动区域' }) {
  const innerRef = useRef(null);
  const ref = railRef || innerRef;
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const update = () => {
      el.classList.toggle('fade-left', el.scrollLeft > 1);
      el.classList.toggle('fade-right', el.scrollLeft + el.clientWidth < el.scrollWidth - 1);
    };
    const ro = new ResizeObserver(update);
    ro.observe(el);
    for (const child of el.children) ro.observe(child);
    el.addEventListener('scroll', update, { passive: true });
    el.addEventListener('wheel', wheel, { passive: false });
    update();
    return () => {
      ro.disconnect();
      el.removeEventListener('scroll', update);
      el.removeEventListener('wheel', wheel);
    };
  }, [children, ref]);
  return <div ref={ref} className={className} role="region" aria-label={label} tabIndex={0}>{children}</div>;
}

export default function OwnerCards({
  load,
  today,
  openAccount,
  catalogs,
  settings,
  rows,
  accounts,
  apps,
  admin,
  manage,
  loading,
  ids,
  I,
  state,
  act,
  confirm,
  who,
  open,
  onReopen,
  page: serverPage,
  P,
  totalRows,
  stripRef,
  emptyText,
}) {
  const lookup = new Map(accounts.map((a) => [a.id, a]));
  const appById = new Map(apps.map((a) => [a.id, a]));
  const details = (r) => {
    const a = lookup.get(r.aid);
    if (a) openAccount(a, 'overview');
  };

  if (manage) {
    const fact = (title, width, render) => ({
      title,
      width,
      key: title,
      render: (_, r) => {
        const a = lookup.get(r.aid);
        return a
          ? render(a, catalogs[a.id], appById.get(a.app) || {}, r)
          : <span className="oc-muted" aria-label="加载中">…</span>;
      },
    });

    const renderActions = (_, r) => {
      const a = lookup.get(r.aid);
      const one = [r.aid];
      const paused = !!r.stopped;
      const moreItems = [
        ...(r.pending_by
          ? [{ key: 'reject', label: '驳回申请', danger: true, onClick: () => confirm('驳回', 'reject', one) }]
          : [
              { key: 'toggle', label: paused ? '恢复启用' : '管理停用', onClick: () => act(paused ? 'resume' : 'pause', one) },
              { key: 'delete', label: '删除账户', danger: true, onClick: () => confirm('删除', 'delete', one) },
            ]),
      ];
      return (
        <div className="oc-row-actions">
          {a && <Button size="small" type="link" onClick={() => openAccount(a, 'overview')}>管理</Button>}
          {a && !r.pending_by && <Button size="small" type="link" onClick={() => openAccount(a, 'test')}>测试</Button>}
          {r.pending_by && <Button size="small" type="link" onClick={() => act('approve', one)}>通过</Button>}
          <HoverDropdown trigger={['click']} menu={{ items: moreItems }}>
            <Button size="small" type="text" className="oc-row-more" aria-label="更多操作" aria-haspopup="menu" icon={<MoreOutlined aria-hidden />} />
          </HoverDropdown>
        </div>
      );
    };

    return (
      <Table
        className="usage-table oc-admin-table"
        size="small"
        rowKey="aid"
        loading={loading}
        dataSource={rows}
        scroll={{ x: 1800 }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText || '暂无匹配账户'} /> }}
        onRow={(r) => ({
          tabIndex: 0,
          'aria-haspopup': 'dialog',
          style: { cursor: 'pointer' },
          onClick: (e) => {
            if (
              !e.target.closest('button,a,input,label,.ant-table-selection-column,.ant-dropdown,[data-models]')
              && e.currentTarget.contains(e.target)
            ) {
              details(r);
            }
          },
          onKeyDown: (e) => {
            if (e.target !== e.currentTarget) return;
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              details(r);
            }
          },
        })}
        rowSelection={{ fixed: true, selectedRowKeys: ids, onChange: I }}
        pagination={{
          current: serverPage,
          pageSize: 25,
          total: totalRows,
          showSizeChanger: false,
          showTotal: (t) => `共 ${t} 个`,
          onChange: (v) => {
            I([]);
            P(v);
          },
        }}
        columns={[
          {
            title: '账户',
            key: 'account',
            width: 214,
            fixed: 'left',
            render: (_, r) => {
              const app = appById.get(r.app);
              return (
                <div className="oc-acct-cell">
                  <LoadingIcon src={app?.icon} fallback={app?.short || r.app} size={28} />
                  <div className="oc-acct-info">
                    <Tooltip title={r.name}>
                      <span>
                        <button
                          type="button"
                          className="oc-acct-name"
                          disabled={!lookup.has(r.aid)}
                          onClick={() => details(r)}
                        >
                          {r.name}
                        </button>
                      </span>
                    </Tooltip>
                    <small className="oc-acct-sub">{app?.short || r.app} · #{r.aid}</small>
                  </div>
                </div>
              );
            },
          },
          {
            title: '状态 / 来源',
            key: 'state',
            width: 112,
            render: (_, r) => {
              const st = state(r);
              return (
                <div className="oc-status-cell">
                  <Tag bordered={false} color={STATUS_COLORS[st] || 'default'}>{st}</Tag>
                  <small className={`oc-origin-sub${r.shared ? ' is-shared' : ''}`}>
                    {r.shared ? `托管 ${r.percent}%` : '自营'}
                  </small>
                </div>
              );
            },
          },
          {
            title: '所有者',
            key: 'owner',
            width: 108,
            render: (_, r) => who(r),
          },
          fact('积分 / 余额 / 额度', 146, (a, c, app) => <Balance a={a} c={c} app={app} />),
          {
            title: '分组',
            key: 'groups',
            width: 176,
            render: (_, r) => {
              if (r.pending_by) {
                return <Tag bordered={false} color="warning">待审核</Tag>;
              }
              if (!r.groups?.length) return <span className="oc-muted">未分组</span>;
              return (
                <div className="oc-table-groups">
                  {r.groups.map((g) => <GroupChip key={g} name={g} badge={r.badges?.[g]} />)}
                </div>
              );
            },
          },
          fact('模型', 248, (a, c, app) => (
            <div data-models="" style={{ width: 230 }}>
              <ModelRow
                account={a}
                app={app}
                icons={settings.model_icons}
                catalog={c}
                onReload={() => load(a.id, true)}
                onTest={(m) => openAccount(a, 'test', m)}
                onManageKeys={() => openAccount(a, 'overview')}
              />
            </div>
          )),
          fact('签到 / 下次', 124, (a) => (
            a.checkin_supported === false
              ? <span className="oc-muted">不支持</span>
              : (
                <div className="log-pair">
                  <span><CheckinTag account={a} today={today} /></span>
                  <small>{a.next_tasks?.checkin?.display || '—'}</small>
                </div>
              )
          )),
          fact('测试 / 下次', 124, (a, _c, _app, r) => {
            const last = [a.latest_test, a.latest_chat, r.test]
              .filter(Boolean)
              .sort((x, y) => String(y.created_at).localeCompare(String(x.created_at)))[0];
            const [color, label] = runState(last);
            return (
              <div className="log-pair">
                <Tooltip title={last?.created_at}><span><Tag bordered={false} color={color}>{label}</Tag></span></Tooltip>
                <small>{a.next_tasks?.test?.display || '—'}</small>
              </div>
            );
          }),
          {
            title: '代理',
            key: 'proxy',
            width: 118,
            render: (_, r) => <ProxyCell a={lookup.get(r.aid)} row={r} />,
          },
          {
            title: '今日调用',
            key: 'calls',
            width: 86,
            render: (_, r) => <span className={r.calls ? 'oc-num' : 'oc-muted'}>{r.calls || 0} 次</span>,
          },
          {
            title: '今日用量',
            key: 'tokens',
            width: 186,
            render: (_, r) => (
              <Tokens
                row={{
                  prompt_tokens: r.inputs || 0,
                  completion_tokens: Math.max(0, (r.tokens || 0) - (r.inputs || 0)),
                  cache_read_tokens: r.cached || 0,
                  cache_write_tokens: r.writes || 0,
                }}
              />
            ),
          },
          {
            title: '今日扣费 (OD币)',
            key: 'revenue',
            width: 138,
            render: (_, r) => {
              const hasProfit = !r.shared && r.profit != null;
              const profitColor = r.profit < 0 ? '#cf3646' : r.profit > 0 ? '#00865f' : undefined;
              return (
                <div className="log-pair log-charge">
                  <Tooltip title={`${fmtOD(r.revenue)} OD币`}><b className={r.revenue ? '' : 'oc-charge-zero'}>
                    {fmtOD(r.revenue)}
                  </b></Tooltip>
                  {r.shared ? (
                    <Tooltip title={`今日手续费 ${fmtOD(r.commission)} OD币`}><small>手续费 {fmtOD(r.commission)}</small></Tooltip>
                  ) : hasProfit ? (
                    <Tooltip title={`今日毛利 ${fmtOD(r.profit)} OD币`}><small className="log-profit">
                      毛利：<span style={{ color: profitColor }}>{fmtOD(r.profit)}</span>
                    </small></Tooltip>
                  ) : null}
                </div>
              );
            },
          },
          {
            title: '创建时间',
            key: 'created_at',
            width: 112,
            render: (_, r) => (
              <div className="log-pair">
                <span>{r.created_at?.slice(0, 10) || '—'}</span>
                <small>{r.created_at?.slice(11, 19) || ''}</small>
              </div>
            ),
          },
          {
            title: '操作',
            key: 'actions',
            width: 118,
            fixed: 'right',
            render: renderActions,
          },
        ]}
      />
    );
  }

  if (!rows.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText || '暂无匹配账户'} style={{ marginBlock: 16 }} />;
  }

  return (
    <div className="oc-rail-wrap">
      <Rail className="oc-strip" railRef={stripRef} label="账户卡片列表">
        {rows.map((r) => {
          const a = lookup.get(r.aid);
          const app = appById.get(r.app);
          const st = state(r);
          const canReopen = !admin && onReopen && (
            r.state === 'rejected' || r.state === 'withdrawn'
            || st === '已驳回' || st === '已撤回'
          );
          const rate = r.inputs ? Math.min(100, (r.cached * 100) / r.inputs) : null;
          const tone = rate == null ? undefined : rate < 30 ? 'bad' : rate < 80 ? 'warn' : 'good';
          const moneyVal = admin ? r.revenue : r.earned;
          const moneyLabel = admin ? '今日' : '收益';
          return (
            <article
              key={r.aid}
              className="oc-card"
              role="button"
              tabIndex={0}
              aria-haspopup="dialog"
              aria-label={`查看账户详情：${r.name}`}
              onClick={(e) => {
                if (!e.target.closest('button')) open(r);
              }}
              onKeyDown={(e) => {
                if (e.target !== e.currentTarget) return;
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  open(r);
                }
              }}
            >
              <header className="oc-card-head">
                <LoadingIcon size={32} src={app?.icon} fallback={app?.short || r.app} />
                <div className="oc-card-head-text">
                  <Tooltip title={r.name}><button type="button" className="oc-card-title" onClick={() => open(r)}>
                    {r.name}
                  </button></Tooltip>
                  <div className="oc-card-sub">
                    <span>{app?.short || app?.name || r.app} · #{r.aid}</span>
                    {r.shared && !r.draft ? <span className="oc-card-origin">托管 {r.percent}%</span> : null}
                  </div>
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 2, flex: 'none' }}>
                  <Tag bordered={false} color={STATUS_COLORS[st] || 'default'}>{st}</Tag>
                  {canReopen && (
                    <Button
                      size="small"
                      type="link"
                      style={{ padding: 0, height: 'auto', fontSize: 11 }}
                      onClick={(e) => { e.stopPropagation(); onReopen(r); }}
                    >
                      重新提交
                    </Button>
                  )}
                </div>
              </header>

              <div className="oc-card-mid">
                <Balance a={a} c={catalogs[r.aid]} app={app} />
                <Tooltip title={`${admin ? '今日扣费' : '累计收益'}：${fmtOD(moneyVal)} OD币`}>
                  <span className={`oc-card-money${!moneyVal ? ' is-zero' : ''}`}>
                    <small>{moneyLabel}</small>
                    <b>{fmtOD(moneyVal)}</b>
                  </span>
                </Tooltip>
              </div>

              <Rail className="oc-groups" label="所属分组">
                {r.pending_by
                  ? <Tag bordered={false} color="warning">{r.draft ? '设置共享额度' : '等待管理员审核'}</Tag>
                  : r.groups?.length
                    ? r.groups.map((g) => <GroupChip key={g} name={g} badge={r.badges?.[g]} />)
                    : <span className="oc-muted">未分配分组</span>}
              </Rail>

              <div className="oc-card-stats daily-usage">
                <Tooltip title={`今日调用 ${r.calls || 0} 次`}>
                  <span><Activity size={13} />{compactNum(r.calls)} 次</span>
                </Tooltip>
                <Tooltip title={`今日总词元 ${(r.tokens || 0).toLocaleString('zh-CN')}`}>
                  <span><Layers size={13} />{compactNum(r.tokens)}</span>
                </Tooltip>
                <Tooltip title={`今日缓存读取 ${(r.cached || 0).toLocaleString('zh-CN')}`}>
                  <span><Database size={13} />{compactNum(r.cached)}</span>
                </Tooltip>
                <Tooltip title={`缓存命中率 ${rate == null ? '—' : `${rate.toFixed(1)}%`}`}>
                  <span data-tone={tone}><CacheRing ratio={rate} />{rate == null ? '—' : `${rate.toFixed(1)}%`}</span>
                </Tooltip>
              </div>
            </article>
          );
        })}
      </Rail>
    </div>
  );
}

export function recordColumns(who, admin, pair) {
  const column = (title, width, render, fixed) => ({
    title,
    width,
    key: title,
    fixed,
    render: (_, r) => render(r),
  });

  const chargeCell = (r) => {
    if (admin) {
      const hasProfit = r.profit != null;
      const profitColor = r.profit < 0 ? '#cf3646' : r.profit > 0 ? '#00865f' : undefined;
      return (
        <div className="log-pair log-charge">
          <Tooltip title={`${fmtOD(r.charge)} OD币`}><b className={r.charge ? '' : 'oc-charge-zero'}>
            {fmtOD(r.charge)}
          </b></Tooltip>
          {hasProfit && (
            <Tooltip title={`毛利：${fmtOD(r.profit)} OD币`}><small className="log-profit">
              毛利：<span style={{ color: profitColor }}>{fmtOD(r.profit)}</span>
            </small></Tooltip>
          )}
        </div>
      );
    }
    return (
      <div className="log-pair log-charge">
        <Tooltip title={`收益：${fmtOD(r.income)} OD币`}><b className={r.income ? '' : 'oc-charge-zero'}>
          {fmtOD(r.income)}
        </b></Tooltip>
        <Tooltip title={`原扣费 ${fmtOD(r.charge)} · 手续费 ${fmtOD(r.commission)}`}>
          <small>
            原 {fmtOD(r.charge)} · 费 {fmtOD(r.commission)}
          </small>
        </Tooltip>
      </div>
    );
  };

  return [
    column('时间', 100, (r) => (
      <div className="log-pair">
        <b>{r.created_at?.slice(11, 19) || '—'}</b>
        <small>{r.created_at?.slice(0, 10) || ''}</small>
      </div>
    ), 'left'),
    column('调用用户', 132, who),
    column('分组 / 上游', 192, (r) => <LogGroup row={{ ...r, account_id: r.aid }} showSensitive />),
    column('模型 / 上游 ID', 218, (r) => (
      <div className="log-identity">
        <ModelIcon
          app={{ id: r.native_app || 'gateway', icon: r.native_icon || '/static/icons/odai-logo.png' }}
          model={{ id: r.model || '', name: r.model || '' }}
          icons={r.model_icons || {}}
          size={20}
        />
        <div className="log-pair">
          <Tooltip title={r.model}><b>{r.model || '—'}</b></Tooltip>
          {r.native_model && r.native_model !== r.model && <NativeModel row={r} showRate={admin} />}
        </div>
      </div>
    )),
    column('用量', 184, (r) => (
      r.protocol === 'openai_images'
        ? <Tag bordered={false} color="purple">生图 · {r.status_code === 200 ? 1 : 0} 张</Tag>
        : <Tokens row={r} />
    )),
    column('上游扣减', 118, (r) => (
      r.debit_raw != null
        ? pair(`${r.debit_raw} ${r.debit_unit || ''}`.trim(), '余额')
        : r.debit_credits != null
          ? <Tag bordered={false} color="cyan">积分 {r.debit_credits}</Tag>
          : <span className="oc-muted">—</span>
    )),
    column('耗时', 148, (r) => <Timing row={r} />),
    column(admin ? '扣费 (OD币)' : '收益 (OD币)', admin ? 136 : 196, chargeCell),
    column('状态', 78, (r) => (
      <Tag
        bordered={false}
        color={r.status_code >= 200 && r.status_code < 300 ? 'success' : r.status_code === 429 ? 'warning' : 'error'}
      >
        {r.status_code || '—'}
      </Tag>
    ), 'right'),
  ];
}
