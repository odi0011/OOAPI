import React from 'react';
import { Descriptions, Flex, Typography } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { factorClass, fmtFactor } from './shared';
import { formatNumber } from './formatters.mjs';
import { ProxyTag } from './proxyTags';

const { Text } = Typography;
const amount = (value, precision = 6) => formatNumber(value, { maximumFractionDigits: precision });
const numeric = (value) => typeof value === 'number' && Number.isFinite(value);

export function accountBalance(account, relay, snapshot, format = amount) {
  if (account.app === 'openai') {
    if (account.profile?.official_auth_mode !== 'chatgpt_oauth') return ['API 余额', '—'];
    const v = snapshot?.values || {};
    if (v.unlimited) return ['积分', '不限'];
    if (numeric(v.credit_balance)) return ['积分', format(v.credit_balance)];
    if (numeric(v.remaining_percent)) {
      const label = ({ 86400: '日剩余', 604800: '周剩余', 2592000: '30天剩余' })[v.window_seconds] || '额度剩余';
      return [format === Number ? '额度剩余' : label, format === Number ? v.remaining_percent : format(v.remaining_percent, 1) + '%'];
    }
    return ['额度', '—'];
  }
  const p = account.profile || {};
  const current = snapshot && { kind: 'test', details: snapshot.values, created_at: snapshot.updated_at };
  const records = [current, account.latest_test, account.latest_checkin].filter(Boolean)
    .sort((a, b) => b.created_at.localeCompare(a.created_at));
  if (!relay && current?.details.credits_total != null) return ['积分', format(current.details.credits_total, 2)];
  for (const item of [...records, { details: p }]) {
    const d = item.details || {};
    if (relay) {
      const value = d.new_balance ?? d.newBalance ?? d.balance ?? d.remaining;
      if (value != null) return ['余额', format(value)];
      const unit = d.quota_per_unit || current?.details.quota_per_unit || p.quota_per_unit;
      if (d.quota != null) return unit ? ['余额', format(d.quota / unit)] : ['余额（额度）', format(d.quota)];
      if (item.kind === 'test' && d.credits != null) return ['余额', format(d.credits)];
    } else {
      const value = d.credits_total ?? d.remaining_credits ?? d.balance ?? (account.app.startsWith('trae') ? d.credits : null);
      if (value != null) return ['积分', format(value)];
      const earned = d.total_credits ?? d.total_reward_credits;
      if (earned != null) return ['积分', format(earned)];
    }
  }
  return [relay ? '余额' : '积分', '—'];
}

function FactorList({ values = [], ellipsis = true }) {
  const list = values.filter(numeric);
  if (!list.length) return <Text type="secondary">—</Text>;
  const content = list.map((value, index) => (
    <React.Fragment key={`${value}-${index}`}>
      {index > 0 && <span className="factor-sep">, </span>}
      <span className={`factor-text ${factorClass(value)}`}>{fmtFactor(value)}</span>
    </React.Fragment>
  ));
  if (!ellipsis) return <Flex wrap gap={3} className="factor-list">{content}</Flex>;
  return <Tooltip title={list.map(fmtFactor).join(' · ')}><span className="factor-list is-ellipsis">{content}</span></Tooltip>;
}

export default function AccountFacts({ account, app, catalog, detailed = false }) {
  const profile = account.profile || {};
  const relay = app.login_mode === 'relay';
  const id = profile.email || profile.username || profile.uid || profile.nickname || profile.site || account.name;
  const boundKeys = (account.keys || []).filter((item) => item.bound);
  const boundCount = account.bound_key_count ?? (boundKeys.length || (account.key_bound ? 1 : 0));
  const multiKey = relay && boundCount > 1;
  const serverFactors = Array.isArray(account.key_multipliers) ? account.key_multipliers.filter(numeric) : [];
  const keyFactors = serverFactors.length ? serverFactors : (() => {
    const values = boundKeys.map((item) => item.multiplier).filter(numeric);
    const fallback = catalog?.key_multiplier ?? account.key_multiplier;
    if (!values.length && fallback != null && Number.isFinite(Number(fallback))) values.push(Number(fallback));
    return [...new Set(values)].sort((a, b) => a - b);
  })();
  const credential = account.app === 'openai'
    ? (profile.official_auth_mode === 'chatgpt_oauth'
      ? (profile.has_refresh_token === false ? 'ChatGPT 订阅（仅 AT，已加密）' : 'ChatGPT 订阅（已加密）')
      : '项目 API Key（不显示）')
    : (account.credential_hint || '—');
  const credentialValue = multiKey ? '多 API Key 调度' : credential;
  const [balanceLabel, balanceValue] = accountBalance(account, relay, catalog?.balance);
  const keyValue = !account.key_bound
    ? <Text type="danger">未绑定 API Key</Text>
    : <FactorList values={keyFactors} ellipsis={!detailed} />;
  const identity = <Text className="account-id" ellipsis={detailed ? false : { tooltip: String(id) }} copyable={{ text: String(id) }}>{String(id)}</Text>;
  const credentialNode = relay && !multiKey && credential.startsWith('尾号 ')
    ? <Text><span className="hint-prefix">尾号 </span>{credential.slice(3)}</Text>
    : <Text>{credentialValue}</Text>;

  if (detailed) {
    const entries = [
      ['账户', identity],
      ['凭据', credentialNode],
      ...(account.app === 'openai' && profile.plan_type ? [['订阅套餐', String(profile.plan_type).toLowerCase()]] : []),
      ...(account.app === 'openai' && profile.official_auth_mode === 'chatgpt_oauth' ? [['Dot 模型', profile.dots_enabled ? '已启用（dot）' : '未启用']] : []),
      relay ? ['API Key 倍率', keyValue] : ['到期时间', profile.expires_at || '—'],
      [balanceLabel, <Flex wrap gap={6}>{balanceValue}{catalog?.balanceWarning && <Text type="warning">{catalog.balanceWarning}</Text>}</Flex>],
      ...(relay ? [['站点', profile.site || profile.base_url || '—']] : []),
      ['网络', account.proxy ? <ProxyTag proxy={account.proxy} /> : (account.proxy_route || '直连')],
      ['下次测试', account.next_tasks?.test?.display || '—'],
      ...(account.checkin_supported !== false ? [['下次签到', account.next_tasks?.checkin?.display || '—']] : []),
    ];
    return <Descriptions size="small" column={1} items={entries.map(([label, children]) => ({ key: label, label, children }))} />;
  }

  const fields = [
    {
      label: '凭据',
      node: relay && !multiKey && credential.startsWith('尾号 ')
        ? <Tooltip title={credentialValue}><Text ellipsis><span className="hint-prefix">尾号 </span>{credential.slice(3)}</Text></Tooltip>
        : <Text ellipsis={{ tooltip: credentialValue }}>{credentialValue}</Text>,
    },
    relay
      ? { label: 'API Key 倍率', node: keyValue }
      : { label: '到期时间', node: <Tooltip title={profile.expires_at || '—'}><Text ellipsis>{profile.expires_at || '—'}</Text></Tooltip> },
    { label: balanceLabel, node: <Tooltip title={catalog?.balanceWarning || balanceValue}><Text ellipsis>{balanceValue}</Text></Tooltip> },
  ];

  return <Flex vertical className="account-facts" gap={9}>
    <div className={`fact-grid${relay ? ' relay-facts' : ''}`}>
      {fields.map((field) => <Flex key={field.label} vertical gap={2}>
        <Text type="secondary" className="fact-label">{field.label}</Text>
        {field.node}
      </Flex>)}
    </div>
  </Flex>;
}
