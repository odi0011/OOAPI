import { LockKeyhole } from 'lucide-react';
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
import { consecutiveFailureCount } from './accountFilterUtils';
import { formatTokens } from './logAnalytics';

const { Text } = Typography;

export function Tools({ data, selected, onFilter, query, onQuery, onRefresh, refreshing, batch, onBatch, onClose }) {
  const { apps, accounts, summary } = data;
  const counts = new Map();
  for (const { app } of accounts) counts.set(app, (counts.get(app) || 0) + 1);
  const options = [
    { value: 'all', label: <span className="entity-opt"><AppstoreOutlined aria-hidden /><span>全部应用</span></span>, count: accounts.length },
    ...apps.filter((app) => counts.has(app.id)).map((app) => ({
      value: app.id, label: <AppLabel app={app} size={18} />, count: counts.get(app.id), app,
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

export function AccountCard({ onResume, onReview, onGroup, groups = [], account, app, today, row, stream, catalog, icons, onReload, onOpen, canManageAccount, canExecute }) {
  const latestRun = row?.runs?.findLast(r => r.kind !== 'image');
  const failedPulse = !stream && latestRun?.status === 'failed';
  const suspectedLocked = row?.dispatch_paused ?? (consecutiveFailureCount(row?.runs || []) >= 4);
  const totalCalls = Math.max(0, Number(account.total_usage?.calls) || 0);
  const totalTokens = Math.max(0, Number(account.total_usage?.tokens) || 0);
  const windows = account.app === 'openai' ? catalog?.balance?.values?.windows || [] : [];
  const [label, value] = accountBalance(account, app.login_mode === 'relay', catalog?.balance);
  const region = [app.region, account.proxy?.region, account.proxy?.port].filter(Boolean).join(':');
  const profile = account.profile || {};
  const accountCode = account.id != null ? `#${account.id}` : null;
  const identityContent = (
    <Flex component="span" align="center" gap={10} className="identity-inner">
      <AppIcon app={app} size={40} />
      <Flex component="span" vertical align="start" className="identity-text">
        <span className="account-heading">
          <Text className="account-name" strong ellipsis={{ tooltip: app.short }}>{app.short}</Text>
          {accountCode && <span className="account-identifier" title={`系统账户 ID ${accountCode}`}>{accountCode}</span>}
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
        </Flex>
      </Flex>
    </Flex>
  );
  return <Card role="region" aria-label={`${account.name} · ${app.short}`}
    className={`account-card${account.pending ? " is-pending" : ""}${stream ? ' streaming' : ''}${failedPulse && !suspectedLocked ? ' is-failed-pulse' : ''}${suspectedLocked ? ' is-locked' : ''}`}>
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
    {suspectedLocked && <div className="account-locked-mask" role="status"
      aria-label={`连续四次对话测试失败，已暂停对话调度。已提供了${totalCalls}次调用，共计${totalTokens} token，晚安！`}>
      <div className="account-locked-center" aria-hidden="true">
        <LockKeyhole className="account-locked-icon" size={28} strokeWidth={1.6} />
        <span className="account-locked-title">连续四次对话测试失败，已暂停对话调度</span>
        <p className="account-locked-art"><span className="account-locked-phrase">已提供了<span className="account-locked-number">{formatTokens(totalCalls, true)}</span>次调用，</span><span className="account-locked-phrase">共计<span className="account-locked-number">{formatTokens(totalTokens, true)}</span>Token，晚安！</span></p>
      </div>
    </div>}
  </Card>;
}
