import { TestLine } from './TestLine';
import React from 'react';
import { Popconfirm, Button, Card, Empty, Flex, Input, Select, Space, Tag, Tooltip, Typography } from 'antd';
import {
  LockFilled, AppstoreOutlined, CheckCircleFilled, CheckCircleOutlined, CloseCircleFilled, EllipsisOutlined,
  InfoCircleFilled, ReloadOutlined, SearchOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import { AppIcon, AppLabel, fmtClock, fmtTime, runState } from './shared';
import { GroupIcon } from './GroupIcon';
import StatusBars from './StatusBars';
import { accountBalance } from './AccountFacts';
import { ModelRow } from './Models';

const { Text } = Typography;

export function Tools({ data, selected, onFilter, query, onQuery, onRefresh, refreshing, batch, onBatch, onClose }) {
  const { apps, accounts, summary } = data;
  const counts = new Map();
  for (const { app } of accounts) counts.set(app, (counts.get(app) || 0) + 1);
  const options = [
    { value: 'all', label: '全部应用', count: accounts.length },
    ...apps.filter((app) => counts.has(app.id)).map((app) => ({
      value: app.id, label: `${app.short} ${app.region}`, count: counts.get(app.id), app,
    })),
  ];
  return <Flex vertical gap={16}>
      <Select className="app-filter" aria-label="按应用筛选" value={selected} options={options}
        onChange={onFilter} virtual={false} classNames={{ popup: { root: 'app-filter-menu' } }}
        optionRender={({ data: item }) => <Flex align="center" justify="space-between" gap={8}>
          {item.app ? <AppLabel app={item.app} size={20} /> : <Space><AppstoreOutlined aria-hidden />全部应用</Space>}
          <Text type="secondary">{item.count}</Text>
        </Flex>} />
      <Input allowClear prefix={<SearchOutlined aria-hidden />} placeholder="搜索账户" aria-label="搜索账户" value={query}
        onChange={(e) => onQuery(e.target.value)} onPressEnter={onClose} />
      <Flex justify="space-between" align="center">
        <Button icon={<ReloadOutlined aria-hidden />} loading={refreshing} onClick={onRefresh}>刷新</Button>
        <Button type="primary" onClick={onClose}>查看筛选结果</Button>
      </Flex>
      <Flex justify="space-between"><Text strong>全部账户</Text><Text type="secondary">今日签到 {summary.today_checked} / {accounts.length}</Text></Flex>
      <Flex gap={10}>
        <Button block icon={<ThunderboltOutlined aria-hidden />} loading={batch === 'test'} disabled={!!batch} onClick={() => onBatch('test')}>测试全部</Button>
        <Button block icon={<CheckCircleOutlined aria-hidden />} loading={batch === 'checkin'} disabled={!!batch} onClick={() => onBatch('checkin')}>签到全部</Button>
      </Flex>
  </Flex>;
}

function CheckinTag({ account, today, stream }) {
  const last = account.latest_checkin;
  const cooling = account.cooldown_until * 1000 > Date.now();
  let [color, label] = runState(last);
  if (stream) [color, label] = ['processing', stream.kind === 'test' ? '测试中' : '签到中'];
  else if (cooling) [color, label] = ['warning', '冷却中'];
  else if (account.checked_today) [color, label] = ['success', '已签到'];
  else if (!last || !last.created_at.startsWith(today)) [color, label] = ['default', '未签到'];
  else if (color === 'error') label = '签到失败';
  const icons = { success: <CheckCircleFilled aria-hidden />, error: <CloseCircleFilled aria-hidden />, warning: <InfoCircleFilled aria-hidden /> };
  const tip = stream ? stream.status : cooling ? `${account.cooldown_reason} · ${fmtClock(account.cooldown_until)}` :
    last ? `${fmtTime(last.created_at)} · ${last.message}` : null;
  return <Tooltip title={tip}><Tag className="checkin-tag" bordered={false} color={color} icon={icons[color]}>{label}</Tag></Tooltip>;
}

export function AccountSkeleton() {
  return <div className="account-grid skeleton-grid" role="status" aria-label="正在加载账户" aria-busy="true">
    {Array.from({length:8}, (_,i) => <Card key={i} className="account-card" aria-hidden="true">
      <Flex vertical className="card-stack">
        <div className="sk-head"><i/><div><i/><i/></div><i/></div>
        <div className="sk-groups"><i/><i/></div>
        <div className="model-placeholders"><i/><i/><i/></div>
        <div className="sk-history"><i/><i/><i/></div>
        <div className="sk-result"><i/><i/></div>
      </Flex>
    </Card>)}
  </div>;
}

function AccountGroups({ groups, onGroup }) {
  const ref = React.useRef(null);
  React.useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    function edges() {
      const end = el.scrollWidth - el.clientWidth;
      el.dataset.left = String(el.scrollLeft > 1);
      el.dataset.right = String(el.scrollLeft < end - 1);
      if (end > 1) el.tabIndex = 0;
      else el.removeAttribute('tabindex');
    }
    function layout() {
      const width = el.clientWidth;
      const columns = Math.min(groups.length, width >= 446 ? 4 : width >= 310 ? 3 : 2);
      el.style.setProperty('--group-columns', columns);
      el.style.setProperty('--peek', groups.length > columns ? '19px' : '0px');
      edges();
    }
    const observer = new ResizeObserver(layout);
    observer.observe(el);
    layout();
    el.addEventListener('scroll', edges, {passive:true});
    function scroll(e) {
      if (e.ctrlKey || Math.abs(e.deltaX) >= Math.abs(e.deltaY)) return;
      const before = el.scrollLeft;
      el.scrollLeft += e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? el.clientWidth : 1);
      if (before !== el.scrollLeft) e.preventDefault();
    }
    el.addEventListener('wheel', scroll, { passive:false });
    return () => {
      observer.disconnect();
      el.removeEventListener('scroll', edges);
      el.removeEventListener('wheel', scroll);
    };
  }, [groups.length]);
  const Item = onGroup ? 'button' : 'div';
  const action = g => onGroup ? {
    type:'button', 'aria-label':g ? '编辑分组 ' + g.name : '新建分组',
    onClick:() => onGroup(g?.id),
  } : {};
  if (!groups.length) return <Item className="card-groups group-empty" {...action()}>
    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={false} />
  </Item>;
  return <Flex ref={ref} className="card-groups" role="group" aria-label="所属分组"
    data-count={groups.length}>
    {groups.map(g => <Tooltip key={g.id} title={<>{g.name}{g.visibility === 'exclusive' && ' · 专属'}{g.description && <div>{g.description}</div>}</>}>
      <Item className="card-group" data-access={g.visibility} {...action(g)}>
        <span className="group-image">
          <GroupIcon apps={g.apps} size={30} />
          {g.visibility === 'exclusive' && <LockFilled className="group-lock" aria-label="专属分组" />}
        </span>
        <div><strong>{g.name}</strong>{g.description?.trim() && <span>{g.description}</span>}</div>
      </Item>
    </Tooltip>)}
  </Flex>;
}

const periodColors = { '5h': '#ea870f', '1d': '#1684e8', '7d': '#8754db', '30d': '#009d81' };

function QuotaRing({ period }) {
  const { seconds, remaining, reset_at } = period;
  const label = seconds % 86400 === 0 ? seconds / 86400 + 'd'
    : seconds % 3600 === 0 ? seconds / 3600 + 'h'
    : seconds % 60 === 0 ? seconds / 60 + 'm' : seconds + 's';
  const color = periodColors[label] || '#537195';
  const reset = reset_at ? '，重置于 ' + new Date(reset_at * 1000).toLocaleString('zh-CN') : '';
  const title = label + ' 剩余 ' + Number(remaining.toFixed(2)) + '%' + reset;
  return <Tooltip title={title}>
    <svg width="20" height="20" viewBox="0 0 20 20" role="img" aria-label={title}
      tabIndex={0} style={{ flex: '0 0 20px', verticalAlign: 'middle' }}>
      <circle cx="10" cy="10" r="9" fill="none" stroke="#dce3ee" strokeWidth="2" />
      <circle cx="10" cy="10" r="9" fill="none" stroke={color} strokeWidth="2"
        pathLength="100" strokeDasharray={remaining + ' 100'} transform="rotate(-90 10 10)" />
      <text x="10" y="10.4" textAnchor="middle" dominantBaseline="central" fill="currentColor"
        fontWeight="600" fontSize={label.length > 2 ? 7 : 8} letterSpacing="-.3"
        textLength={label.length > 2 ? 12 : 10} lengthAdjust="spacingAndGlyphs">{label}</text>
    </svg>
  </Tooltip>;
}

export function AccountCard({ onResume, onReview, onGroup, groups = [], account, app, today, row, stream, catalog, icons, onReload, onOpen, canManageAccount, canExecute }) {
  const latestRun = row?.runs?.length ? row.runs[row.runs.length - 1] : null;
  const failedPulse = !stream && latestRun?.status === 'failed';
  const windows = account.app === 'openai' ? catalog?.balance?.values?.windows || [] : [];
  const [label, value] = accountBalance(account, app.login_mode === 'relay', catalog?.balance);
  const region = [app.region, account.proxy?.region, account.proxy?.port].filter(Boolean).join(':');
  const profile = account.profile || {};
  const identifier = [profile.uid, profile.email, profile.username]
    .find(v => v != null && String(v).trim());
  const identityContent = (
    <Flex component="span" align="center" gap={10} className="identity-inner">
      <AppIcon app={app} size={40} />
      <Flex component="span" vertical align="start" className="identity-text">
        <span className="account-heading">
          <Text className="account-name" strong ellipsis={{ tooltip: app.short }}>{app.short}</Text>
          {identifier != null && <span className="account-identifier" title={String(identifier)}>{String(identifier)}</span>}
        </span>
        <Flex component="span" align="center" gap={4} className="service-name">
          {region && <Tag bordered={false} color={({ 国际:'blue', 中转:'purple' })[app.region]}
            title={region}>{region}</Tag>}
          {account.app === 'openai' && profile.official_auth_mode === 'chatgpt_oauth' && (
            <Tag bordered={false} color="blue" title="ChatGPT 订阅类型">
              {profile.plan_type ? String(profile.plan_type).toLowerCase() : '订阅'}
            </Tag>
          )}
          {(!windows.length || label === '点数') && (
            <Tag bordered={false} color="cyan" title={catalog?.balanceWarning || `${label} ${value}`}>{label} {value}</Tag>
          )}
          {windows.map((period, index) => <QuotaRing key={period.seconds + '-' + index} period={period} />)}
        </Flex>
      </Flex>
    </Flex>
  );
  return <Card role="region" aria-label={`${account.name} · ${app.short}`}
    className={`account-card${account.pending ? " is-pending" : ""}${stream ? ' streaming' : ''}${failedPulse ? ' is-failed-pulse' : ''}`}>
    <Flex vertical className="card-stack">
      <Flex align="center" className="card-title">
        {canManageAccount ? (
          <Button type="text" className="identity" onClick={() => onOpen('overview')}>{identityContent}</Button>
        ) : (
          <div className="identity">{identityContent}</div>
        )}
        {account.pending && <Tag bordered={false} color="gold">待审核</Tag>}
        {!account.pending && account.checkin_supported !== false && <CheckinTag {...{ account, today, stream }} />}
        {canManageAccount && (
          <Button type="text" className="card-more" icon={<EllipsisOutlined aria-hidden />} aria-haspopup="dialog"
            aria-label={`${account.name} 账户详情`} onClick={() => onOpen('overview')} />
        )}
      </Flex>
      {account.pending ? <Flex className="pending-actions" align="center" justify="center" gap={10}>
        {onReview ? <>
          <Popconfirm title="驳回并删除此申请？" onConfirm={()=>onReview(false)}><Button size="small" danger>驳回</Button></Popconfirm>
          <Button size="small" type="primary" onClick={()=>onReview(true)}>通过</Button>
        </> : <Text type="secondary">{account.name}</Text>}
      </Flex> : <AccountGroups groups={groups} onGroup={onGroup} />}
      {(!account.pending || onReview) && <ModelRow {...{ onResume, account, app, icons, catalog, onReload }} onManageKeys={canManageAccount ? () => onOpen('overview') : null}
        onTest={canExecute ? (model) => onOpen('test', model) : null} />}
      <StatusBars usage={account.daily_usage} name={account.name} row={row} app={app} catalog={catalog} icons={icons} />
      <TestLine {...{account, app, catalog, icons, stream, latestRun}} />
    </Flex>
  </Card>;
}
