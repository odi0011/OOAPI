import React from 'react';
import { Button, Select, Tag, Typography } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { CloseOutlined } from '@ant-design/icons';

export const REGION_PRESETS = [
  '美国', '香港', '日本', '新加坡', '台湾', '韩国', '英国', '德国', '荷兰', '加拿大', '法国', '本地',
];

const REGION_PALETTE = [
  { keywords: ['美', 'us', 'usa', '北美', '加州', '洛杉矶', '纽约'], color: 'blue' },
  { keywords: ['加', 'ca', 'canada'], color: 'geekblue' },
  { keywords: ['港', 'hk', 'hong'], color: 'magenta' },
  { keywords: ['台', 'tw', 'taiwan'], color: 'volcano' },
  { keywords: ['日', 'jp', 'japan', '东京', '大阪'], color: 'purple' },
  { keywords: ['韩', 'kr', 'korea', '首尔'], color: 'cyan' },
  { keywords: ['新', 'sg', 'singapore', '狮城'], color: 'green' },
  { keywords: ['德', 'de', 'germany', '法兰克福'], color: 'gold' },
  { keywords: ['英', 'uk', 'gb', '伦敦'], color: 'orange' },
  { keywords: ['荷', 'nl', '法', 'fr', '欧', 'eu'], color: 'lime' },
  { keywords: ['本地', 'local', '中', 'cn'], color: 'default' },
];

const FALLBACK_COLORS = ['blue', 'cyan', 'green', 'geekblue', 'purple', 'magenta', 'orange', 'gold', 'volcano', 'lime'];

export function regionColor(region) {
  const text = String(region || '').trim().toLowerCase();
  if (!text) return 'default';
  for (const band of REGION_PALETTE) {
    if (band.keywords.some((kw) => text.includes(kw))) return band.color;
  }
  let hash = 0;
  for (let i = 0; i < text.length; i += 1) hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
  return FALLBACK_COLORS[hash % FALLBACK_COLORS.length];
}

export function parseProxyPort(url) {
  try {
    const parsed = new URL(String(url || '').trim());
    if (parsed.port) return Number(parsed.port);
  } catch { /* ignore */ }
  return null;
}

export function formatProxyLabel(proxy) {
  if (!proxy) return '直连';
  const region = proxy.region || '节点';
  const port = proxy.port ?? parseProxyPort(proxy.url);
  return port ? `${region} :${port}` : region;
}

export function ProxyTag({ proxy, closable = false, onClose, onClick, style }) {
  if (!proxy) return null;
  const label = formatProxyLabel(proxy);
  const tip = [proxy.note, onClick && '点击修改'].filter(Boolean).join(' · ');
  const tag = (
    <Tag
      color={regionColor(proxy.region)}
      style={{
        marginInlineEnd: 0,
        cursor: onClick ? 'pointer' : undefined,
        userSelect: 'none',
        ...style,
      }}
    >
      {onClick ? <Button size="small" type="link" style={{ paddingInline: 0, color: 'inherit' }}
        aria-label={`${label} 修改代理`} onClick={onClick}>{label}</Button> : label}
      {closable && <Button size="small" type="text" aria-label={`移除 ${label}`} onClick={onClose}
        icon={<CloseOutlined aria-hidden />} />}
    </Tag>
  );
  return tip ? <Tooltip title={tip}>{tag}</Tooltip> : tag;
}

export function ProxySelect({ proxies = [], value, onChange, disabled, placeholder = '不选即直连', ...field }) {
  return (
    <Select
      {...field}
      allowClear
      disabled={disabled}
      value={value || undefined}
      onChange={(next) => onChange?.(next || '')}
      placeholder={placeholder}
      notFoundContent={<Typography.Text type="secondary">暂无可用代理，请前往「设置 → 代理设置」添加</Typography.Text>}
      optionLabelProp="label"
      options={proxies.map((proxy) => ({
        value: proxy.id,
        label: <ProxyTag proxy={proxy} />,
      }))}
      optionRender={(opt) => {
        const proxy = proxies.find((item) => item.id === opt.value);
        if (!proxy) return opt.label;
        return (
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
            <ProxyTag proxy={proxy} />
            <Typography.Text type="secondary" ellipsis style={{ fontSize: 12, maxWidth: 220 }}>
              {proxy.note}
            </Typography.Text>
          </div>
        );
      }}
    />
  );
}
