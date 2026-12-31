import { useRef, useState, useEffect } from 'react';
import { reviewActions } from './hostingReview.mjs';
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
import { formatCompactNumber, formatNumber } from './formatters.mjs';
import { hasRealQualitySample, guidanceTitleForRole } from './hostingInsights.mjs';
import { ModelRow, ModelIcon } from './Models';
import { NativeModel } from './LogDetail';
import { ProxyTag, regionColor } from './proxyTags';
import './owner-cards.css';

const compactNum = (n) => formatCompactNumber(n || 0);
const scoreTone = (s) => (s >= 80 ? 'good' : s >= 60 ? 'warn' : 'bad');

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
      {(!hasWindows || label === '积分') && (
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

function InlineHealthBadges({ row, manage, onInspectHealth }) {
  const showScore = hasRealQualitySample(row);
  const score = showScore ? Math.max(0, Math.min(100, Number(row.quality.score))) : null;
  const scoreText = score == null ? '' : (Number.isInteger(score) ? String(score) : score.toFixed(1));
  const review = !!row?.review_flag;
  if (!showScore && !review) return null;
  return (
    <>
      {showScore && (
        <Tooltip title={`质量分 ${scoreText}（近 24h 被选中 ${row.quality?.selected_24h || 0} 次）· 点击查看构成`}>
          <button
            type="button"
            className={`oc-q-pill is-${scoreTone(score)}`}
            aria-label={`查看 ${row.name} 质量分详情`}
            onClick={(e) => { e.stopPropagation(); onInspectHealth?.(row); }}
          >
            {scoreText}分
          </button>
        </Tooltip>
      )}
      {review && (
        <Tooltip title={(Array.isArray(row.review_reasons) && row.review_reasons.join('；')) || '点击查看复审详情'}>
          <button
            type="button"
            className="oc-q-pill is-review"
            aria-label={`查看 ${row.name} 复审原因`}
            onClick={(e) => { e.stopPropagation(); onInspectHealth?.(row); }}
          >
            待复审
          </button>
        </Tooltip>
      )}
    </>
  );
}

function StatusBadge({ st, row, manage, onInspectHealth }) {
  const hasDetail = Boolean(
    st === '探测恢复中'
    || row?.degraded_reason
    || row?.recovery_guidance?.applicable !== false && row?.recovery_guidance
    || row?.precheck,
  );
  const hint = row?.degraded_reason
    || guidanceTitleForRole(row?.recovery_guidance, manage)
    || '';
  if (hasDetail && onInspectHealth) {
    return (
      <Tooltip title={[hint, '点击查看健康与恢复详情'].filter(Boolean).join(' · ')}>
        <button
          type="button"
          className="oc-status-trigger"
          aria-label={`查看 ${row.name} 健康状态详情`}
          onClick={(e) => { e.stopPropagation(); onInspectHealth(row); }}
        >
          <Tag bordered={false} color={STATUS_COLORS[st] || 'default'}>{st}</Tag>
        </button>
      </Tooltip>
    );
  }
  return <Tag bordered={false} color={STATUS_COLORS[st] || 'default'}>{st}</Tag>;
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
  onInspectHealth,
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
      const { pending, live } = reviewActions(r);
      const moreItems = [
        ...(onInspectHealth ? [{ key: 'health', label: '健康与质量分', onClick: () => onInspectHealth(r) }] : []),
        ...(pending
          ? [{ key: 'reject', label: '驳回申请', danger: true, onClick: () => confirm('驳回', 'reject', one) }]
          : [
              { key: 'toggle', label: paused ? '恢复启用' : '管理停用', onClick: () => act(paused ? 'resume' : 'pause', one) },
              { key: 'delete', label: '删除账户', danger: true, onClick: () => confirm('删除', 'delete', one) },
            ]),
      ];
      return (
        <div className="oc-row-actions">
          {a && <Button size="small" type="link" onClick={() => openAccount(a, 'overview')}>管理</Button>}
          {a && live && <Button size="small" type="link" onClick={() => openAccount(a, 'test')}>测试</Button>}
          {pending && <Button size="small" type="link" onClick={() => act('approve', one)}>通过</Button>}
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
        scroll={{ x: 1188 }}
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
        rowSelection={{ selectedRowKeys: ids, onChange: I, columnWidth: 36 }}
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
            width: 184,
            render: (_, r) => {
              const app = appById.get(r.app);
              return (
                <div className="oc-acct-cell">
                  <LoadingIcon src={app?.icon} fallback={app?.short || r.app} size={28} />
                  <div className="oc-acct-info">
                    <Tooltip title={r.created_at ? `${r.name} · 创建于 ${r.created_at}` : r.name}>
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
                    <div className="oc-acct-sub-row">
                      <small className="oc-acct-sub">{app?.short || r.app} · #{r.aid}</small>
                      <InlineHealthBadges row={r} manage onInspectHealth={onInspectHealth} />
                    </div>
                  </div>
                </div>
              );
            },
          },
          {
            title: '状态 / 来源',
            key: 'state',
            width: 90,
            render: (_, r) => {
              const st = state(r);
              return (
                <div className="oc-status-cell">
                  <StatusBadge st={st} row={r} manage onInspectHealth={onInspectHealth} />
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
            width: 82,
            render: (_, r) => who(r),
          },
          fact('额度 / 余额', 106, (a, c, app) => <Balance a={a} c={c} app={app} />),
          {
            title: '分组',
            key: 'groups',
            width: 154,
            render: (_, r) => {
              if (reviewActions(r).draft) return <Tag bordered={false}>待设置额度</Tag>;
              if (reviewActions(r).pending) {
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
          fact('模型', 148, (a, c, app) => (
            <div data-models="" style={{ width: 136 }}>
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
          {
            title: '代理',
            key: 'proxy',
            width: 86,
            render: (_, r) => <ProxyCell a={lookup.get(r.aid)} row={r} />,
          },
          fact('任务状态', 86, (a, _c, _app, r) => {
            const last = [a.latest_test, a.latest_chat, r.test]
              .filter(Boolean)
              .sort((x, y) => String(y.created_at).localeCompare(String(x.created_at)))[0];
            const [color, label] = runState(last);
            const tipLines = [
              a.checkin_supported !== false && a.next_tasks?.checkin?.display ? `下次签到：${a.next_tasks.checkin.display}` : '',
              last?.created_at ? `最近测试：${last.created_at}` : '',
              a.next_tasks?.test?.display ? `下次测试：${a.next_tasks.test.display}` : '',
            ].filter(Boolean).join(' · ');
            return (
              <Tooltip title={tipLines || undefined}>
                <div className="oc-tasks-cell">
                  {a.checkin_supported !== false && (
                    <span className="oc-task-line">
                      <small>签</small>
                      <CheckinTag account={a} today={today} />
                    </span>
                  )}
                  <span className="oc-task-line">
                    <small>测</small>
                    <Tag bordered={false} color={color}>{label}</Tag>
                  </span>
                </div>
              </Tooltip>
            );
          }),
          {
            title: '今日用量',
            key: 'usage',
            width: 118,
            render: (_, r) => {
              const calls = Number(r.calls) || 0;
              const tokens = Number(r.tokens) || 0;
              const revenue = Number(r.revenue) || 0;
              const rate = r.inputs ? Math.min(100, (r.cached * 100) / r.inputs) : null;
              const hasProfit = !r.shared && r.profit != null;
              const profitColor = r.profit < 0 ? '#cf3646' : r.profit > 0 ? '#00865f' : undefined;
              const tip = [
                `今日调用：${formatNumber(calls)} 次`,
                `总 Token：${formatNumber(tokens)}（输入 ${formatNumber(r.inputs || 0)} · 缓存 ${formatNumber(r.cached || 0)}${rate != null ? ` / ${rate.toFixed(1)}%` : ''}）`,
                `今日扣费：${fmtOD(revenue)} OD币`,
                r.shared ? `今日手续费：${fmtOD(r.commission)} OD币` : (hasProfit ? `今日毛利：${fmtOD(r.profit)} OD币` : ''),
              ].filter(Boolean).join('\n');
              return (
                <Tooltip title={<div style={{ whiteSpace: 'pre-line', fontSize: 12 }}>{tip}</div>}>
                  <div className="oc-usage-cell">
                    <div className="oc-usage-top">
                      <b className={calls ? '' : 'oc-muted'}>{formatNumber(calls)} 次</b>
                      {tokens > 0 && <span>{compactNum(tokens)}</span>}
                    </div>
                    <div className="oc-usage-sub">
                      <span className={revenue ? 'oc-usage-od' : 'oc-muted'}>{fmtOD(revenue)} OD</span>
                      {hasProfit && (
                        <small style={{ color: profitColor }}>毛利 {fmtOD(r.profit)}</small>
                      )}
                    </div>
                  </div>
                </Tooltip>
              );
            },
          },
          {
            title: '操作',
            key: 'actions',
            width: 98,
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
                <LoadingIcon size={30} src={app?.icon} fallback={app?.short || r.app} />
                <div className="oc-card-head-text">
                  <Tooltip title={r.name}><button type="button" className="oc-card-title" onClick={() => open(r)}>
                    {r.name}
                  </button></Tooltip>
                  <div className="oc-card-sub">
                    <span>{app?.short || app?.name || r.app} · #{r.aid}</span>
                    {r.shared && !r.draft ? <span className="oc-card-origin">托管 {r.percent}%</span> : null}
                    <InlineHealthBadges row={r} manage={false} onInspectHealth={onInspectHealth} />
                  </div>
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 2, flex: 'none' }}>
                  <StatusBadge st={st} row={r} manage={false} onInspectHealth={onInspectHealth} />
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
                    <b>{fmtOD(moneyVal)} OD</b>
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
                <Tooltip title={`今日总 Token ${formatNumber(r.tokens || 0)}`}>
                  <span><Layers size={13} />{compactNum(r.tokens)}</span>
                </Tooltip>
                <Tooltip title={`今日缓存读取 ${formatNumber(r.cached || 0)}`}>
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

export function recordColumns(who, admin, pair, { showDebit = false } = {}) {
  const column = (title, width, render) => ({
    title,
    width,
    key: title,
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
    column('时间', 96, (r) => (
      <div className="log-pair">
        <b>{r.created_at?.slice(11, 19) || '—'}</b>
        <small>{r.created_at?.slice(0, 10) || ''}</small>
      </div>
    )),
    column('调用用户', 124, who),
    column('分组 / 上游', 214, (r) => <LogGroup row={{ ...r, account_id: r.aid }} showSensitive />),
    column('模型 / 上游 ID', 216, (r) => (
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
    column('用量', 178, (r) => (
      r.protocol === 'openai_images'
        ? <Tag bordered={false} color="purple">生图 · {r.status_code === 200 ? 1 : 0} 张</Tag>
        : <Tokens row={r} />
    )),
    ...(showDebit ? [
      column('上游扣减', 112, (r) => (
        r.debit_raw != null
          ? pair(`${r.debit_raw} ${r.debit_unit || ''}`.trim(), '余额')
          : r.debit_credits != null
            ? <Tag bordered={false} color="cyan">积分 {r.debit_credits}</Tag>
            : <span className="oc-muted">—</span>
      )),
    ] : []),
    column('耗时', 142, (r) => <Timing row={r} />),
    column(admin ? '扣费 (OD币)' : '收益 (OD币)', admin ? 132 : 184, chargeCell),
    column('状态', 72, (r) => (
      <Tag
        bordered={false}
        color={r.status_code >= 200 && r.status_code < 300 ? 'success' : r.status_code === 429 ? 'warning' : 'error'}
      >
        {r.status_code || '—'}
      </Tag>
    )),
  ];
}
