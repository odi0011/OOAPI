import React from 'react';
import { Button, Card, Flex, Input, Select, Space, Tag, Tooltip, Typography } from 'antd';
import {
  AppstoreOutlined, CheckCircleFilled, CheckCircleOutlined, CloseCircleFilled, EllipsisOutlined,
  InfoCircleFilled, ReloadOutlined, SearchOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import { AppIcon, AppLabel, fmtClock, fmtTime, Region, runState } from './shared';
import { ProxyTag } from './proxyTags';
import StatusBars from './StatusBars';
import AccountFacts from './AccountFacts';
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

export function AccountCard({ account, app, today, row, stream, catalog, icons, onReload, onOpen, canManageAccount, canExecute }) {
  const latestRun = row?.runs?.length ? row.runs[row.runs.length - 1] : null;
  const failedPulse = !stream && latestRun?.status === 'failed';
  const identityContent = (
    <Flex component="span" align="center" gap={10} className="identity-inner">
      <AppIcon app={app} size={40} />
      <Flex component="span" vertical align="start" className="identity-text">
        <Text className="account-name" strong ellipsis={{ tooltip: account.name }}>{account.name}</Text>
        <Flex component="span" align="center" gap={5} className="service-name" wrap>
          <Text type="secondary" ellipsis>{app.short}</Text>
          <Region app={app} />
          {account.proxy && (
            <ProxyTag proxy={account.proxy} style={{ fontSize: 11, lineHeight: '18px', paddingInline: 6 }} />
          )}
        </Flex>
      </Flex>
    </Flex>
  );
  return <Card role="region" aria-label={`${account.name} · ${app.short}`}
    className={`account-card${stream ? ' streaming' : ''}${failedPulse ? ' is-failed-pulse' : ''}`}>
    <Flex vertical className="card-stack">
      <Flex align="center" className="card-title">
        {canManageAccount ? (
          <Button type="text" className="identity" onClick={() => onOpen('overview')}>{identityContent}</Button>
        ) : (
          <div className="identity">{identityContent}</div>
        )}
        {account.checkin_supported !== false && <CheckinTag {...{ account, today, stream }} />}
        {canManageAccount && (
          <Button type="text" className="card-more" icon={<EllipsisOutlined aria-hidden />} aria-haspopup="dialog"
            aria-label={`${account.name} 账户详情`} onClick={() => onOpen('overview')} />
        )}
      </Flex>
      <AccountFacts {...{ account, app, catalog }} />
      <ModelRow {...{ account, app, icons, catalog, onReload }} onManageKeys={canManageAccount ? () => onOpen('overview') : null}
        onTest={canExecute ? (model) => onOpen('test', model) : null} />
      <StatusBars name={account.name} row={row} app={app} catalog={catalog} icons={icons} />
    </Flex>
  </Card>;
}
