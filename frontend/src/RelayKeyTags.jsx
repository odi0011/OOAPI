import React from 'react';
import { CheckOutlined } from '@ant-design/icons';
import { Flex, Tag } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { brandFor, brandImage, brands } from './modelIcons';
import { factorClass, fmtFactor } from './shared';

const { CheckableTag } = Tag;

const PLATFORM_BRANDS = {
  openai: 'openai', anthropic: 'anthropic', claude: 'anthropic', gemini: 'gemini', google: 'google',
  deepseek: 'deepseek', grok: 'grok', xai: 'grok', zhipu: 'zhipu', glm: 'zhipu', qwen: 'qwen',
  alibaba: 'qwen', moonshot: 'kimi', kimi: 'kimi', minimax: 'minimax', stepfun: 'stepfun',
  baichuan: 'baichuan', doubao: 'doubao', bytedance: 'bytedance', hunyuan: 'hunyuan', tencent: 'tencent',
  baidu: 'baidu', wenxin: 'wenxin', spark: 'spark', yi: 'yi', internlm: 'internlm',
  sensenova: 'sensenova', nvidia: 'nvidia', microsoft: 'microsoft', meta: 'meta', mistral: 'mistral',
  cohere: 'cohere', groq: 'groq', gemma: 'gemma', chatglm: 'chatglm', openrouter: 'openrouter',
};

const BRAND_COLORS = {
  openai: 'green', anthropic: 'volcano', gemini: 'blue', google: 'blue', deepseek: 'purple',
  grok: 'cyan', zhipu: 'geekblue', chatglm: 'geekblue', qwen: 'orange', kimi: 'magenta',
  minimax: 'red', doubao: 'blue', bytedance: 'blue', hunyuan: 'blue', tencent: 'blue',
  baidu: 'geekblue', wenxin: 'geekblue', spark: 'blue', yi: 'cyan', internlm: 'purple',
  sensenova: 'cyan', nvidia: 'green', microsoft: 'blue', meta: 'blue', mistral: 'orange',
  cohere: 'purple', groq: 'red', openrouter: 'purple',
};

const FALLBACK_COLORS = ['blue', 'cyan', 'geekblue', 'purple', 'magenta', 'gold', 'green', 'orange', 'volcano', 'lime', 'red'];

function groupMeta(item, fallbackIcon) {
  const platform = String(item.platform || '').trim().toLowerCase();
  const group = String(item.group || '').trim();
  let brand = PLATFORM_BRANDS[platform];
  if (!brand && platform && Object.hasOwn(brands, platform)) brand = platform;
  if (!brand) brand = brandFor({ id: `${platform} ${group}`.trim(), name: group || platform });
  if (brand && !Object.hasOwn(brands, brand)) brand = null;
  if (!brand) {
    const key = group || platform || 'default';
    let hash = 0;
    for (let i = 0; i < key.length; i += 1) hash = (hash * 31 + key.charCodeAt(i)) >>> 0;
    return { icon: fallbackIcon || null, color: FALLBACK_COLORS[hash % FALLBACK_COLORS.length] };
  }
  return { icon: brandImage(brand), color: BRAND_COLORS[brand] || FALLBACK_COLORS[brand.length % FALLBACK_COLORS.length] };
}

export default function RelayKeyTags({ keys = [], selected = [], onChange, disabled = false, fallbackIcon, label = '绑定 API Key' }) {
  function toggle(id) {
    if (disabled) return;
    onChange?.(selected.includes(id) ? selected.filter((item) => item !== id) : [...selected, id]);
  }

  return (
    <Flex wrap gap={6} role="group" aria-label={label} className="relay-key-tags">
      {keys.map((item) => {
        const checked = selected.includes(item.id);
        const group = groupMeta(item, fallbackIcon);
        const groupName = item.group || item.platform || '默认分组';
        return (
          <Tooltip key={item.id} title={[item.name, item.hint].filter(Boolean).join(' · ')}>
            <CheckableTag
              checked={checked}
              onChange={disabled ? undefined : () => toggle(item.id)}
              className={`relay-key-tag${disabled ? ' is-disabled' : ''}`}
              role="checkbox"
              aria-checked={checked}
              aria-disabled={disabled}
              tabIndex={disabled ? -1 : 0}
              onKeyDown={(event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault();
                  toggle(item.id);
                }
              }}
            >
              {checked && <CheckOutlined aria-hidden />}
              <span className="relay-key-name">{item.name}</span>
              <Tag
                className="relay-key-group"
                color={group.color}
                bordered={false}
                icon={group.icon ? <img className="key-group-icon" src={group.icon} alt="" /> : undefined}
              >
                {groupName}
              </Tag>
              {item.multiplier != null && (
                <span className={`factor-text ${factorClass(item.multiplier)}`}>{fmtFactor(item.multiplier)}</span>
              )}
            </CheckableTag>
          </Tooltip>
        );
      })}
    </Flex>
  );
}
