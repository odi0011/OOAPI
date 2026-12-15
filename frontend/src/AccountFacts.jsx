import React from 'react';
import { Descriptions, Flex, Tooltip, Typography } from 'antd';

const { Text } = Typography;
const amount = (value, precision = 6) => value == null ? '—' : Number(value).toLocaleString('zh-CN', { maximumFractionDigits: precision });

function balance(account, relay, snapshot) {
  const p = account.profile || {};
  const current = snapshot && { kind: 'test', details: snapshot.values, created_at: snapshot.updated_at };
  const records = [current, account.latest_test, account.latest_checkin].filter(Boolean)
    .sort((a, b) => b.created_at.localeCompare(a.created_at));
  if (!relay && current?.details.credits_total != null) return ['积分', amount(current.details.credits_total, 2)];
  for (const item of [...records, { details: p }]) {
    const d = item.details || {};
    if (relay) {
      const value = d.new_balance ?? d.newBalance ?? d.balance ?? d.remaining;
      if (value != null) return ['余额', amount(value)];
      const unit = d.quota_per_unit || current?.details.quota_per_unit || p.quota_per_unit;
      if (d.quota != null) return unit ? ['余额', amount(d.quota / unit)] : ['余额（额度）', amount(d.quota)];
      if (item.kind === 'test' && d.credits != null) return ['余额', amount(d.credits)];
    } else {
      const value = d.credits_total ?? d.remaining_credits ?? d.balance ?? (account.app.startsWith('trae') ? d.credits : null);
      if (value != null) return ['积分', amount(value)];
      const earned = d.total_credits ?? d.total_reward_credits;
      if (earned != null) return ['累计签到积分', amount(earned)];
    }
  }
  return [relay ? '余额' : '积分', '—'];
}

export default function AccountFacts({ account, app, catalog, detailed = false }) {
  const profile = account.profile || {};
  const relay = app.login_mode === 'relay';
  const id = profile.email || profile.username || profile.uid || profile.nickname || profile.site || account.name;
  const multiplier = catalog?.key_multiplier ?? account.key_multiplier;
  const keyFactor = !account.key_bound ? '未绑定 Key' : multiplier == null ? '—' : `${multiplier}×`;
  const fields = [
    ['凭据', account.credential_hint || '—'],
    relay ? ['Key 倍率', keyFactor] : ['到期时间', profile.expires_at || '—'],
    balance(account, relay, catalog?.balance),
  ];
  const unbound = (label) => label === 'Key 倍率' && !account.key_bound;
  const identity = <Text className="account-id" ellipsis={detailed ? false : { tooltip: String(id) }} copyable={{ text: String(id) }}>{String(id)}</Text>;
  if (detailed) {
    const entries = [['账号', identity], ...fields, ...(relay ? [['站点', profile.site || profile.base_url || '—']] : []),
      ['网络', account.proxy_route], ['下次测试', account.next_tasks?.test?.display || '—'],
      ...(account.checkin_supported !== false ? [['下次签到', account.next_tasks?.checkin?.display || '—']] : [])];
    return <Descriptions size="small" column={1} items={entries.map(([label, children]) => ({ key: label, label,
      children: unbound(label) ? <Text type="danger">{children}</Text> : children }))} />;
  }
  return <Flex vertical className="account-facts" gap={9}>
    <Flex align="center" gap={8} className="fact-account">
      <Text type="secondary">账号</Text>{identity}
      {relay && profile.site && profile.site !== id && <Text className="relay-site" type="secondary" ellipsis={{ tooltip: profile.site }}>{profile.site}</Text>}
    </Flex>
    <div className={`fact-grid${relay ? ' relay-facts' : ''}`}>
      {fields.map(([label, value]) => <Flex key={label} vertical gap={2}>
        <Text type="secondary" className="fact-label">{label}</Text>
        <Tooltip title={value}><Text ellipsis type={unbound(label) ? 'danger' : undefined}>{label === '凭据' && value.startsWith('尾号 ') ?
          <><span className="hint-prefix">尾号 </span>{value.slice(3)}</> : value}</Text></Tooltip>
      </Flex>)}
    </div>
  </Flex>;
}
