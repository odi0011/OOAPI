import React, { useEffect, useMemo, useState } from 'react';
import { App } from 'antd';
import { ArrowRight, Check, Copy, KeyRound, Layers, Terminal, Code2 } from 'lucide-react';
import { api } from './api';
import LoadingIcon from './LoadingIcon';
import { clientIcon } from './clientIcons';

const PROTOCOLS = [
  { label: 'Chat', path: '/chat/completions' },
  { label: 'Responses', path: '/responses' },
  { label: 'Claude', path: '/messages' },
  { label: 'Images', path: '/images/generations' },
];

const CLIENT_TABS = [
  { id: 'claude-code', label: 'Claude Code', iconId: 'claude-code' },
  { id: 'codex', label: 'Codex', iconId: 'codex' },
  { id: 'opencode', label: 'OpenCode', iconId: 'opencode' },
  { id: 'openai-sdk', label: 'OpenAI SDK', fallbackIcon: 'code' },
  { id: 'curl', label: 'cURL', fallbackIcon: 'terminal' },
];

function buildSnippet(tabId, originBase, apiBase, keyHint, model) {
  const token = keyHint || 'sk-od-你的API_KEY';
  const m = model || 'deepseek-flash';
  switch (tabId) {
    case 'claude-code':
      return [
        `export ANTHROPIC_BASE_URL="${originBase}"`,
        `export ANTHROPIC_AUTH_TOKEN="${token}"`,
        `claude --model ${m}`,
      ].join('\n');
    case 'codex':
      return [
        `# ~/.codex/config.toml`,
        `model_provider = "odai"`,
        `model = "gpt-5.4"`,
        ``,
        `[model_providers.odai]`,
        `name = "ODAI"`,
        `base_url = "${apiBase}"`,
        `wire_api = "responses"`,
        `env_key = "ODAI_API_KEY"`,
        ``,
        `# 终端环境变量`,
        `export ODAI_API_KEY="${token}"`,
      ].join('\n');
    case 'opencode':
      return JSON.stringify(
        {
          provider: {
            odai: {
              npm: '@ai-sdk/openai-compatible',
              options: {
                baseURL: apiBase,
                apiKey: token,
              },
              models: {
                [m]: { name: m },
              },
            },
          },
        },
        null,
        2,
      );
    case 'openai-sdk':
      return [
        `from openai import OpenAI`,
        ``,
        `client = OpenAI(`,
        `    base_url="${apiBase}",`,
        `    api_key="${token}",`,
        `)`,
        ``,
        `res = client.chat.completions.create(`,
        `    model="${m}",`,
        `    messages=[{"role": "user", "content": "Hello ODAI"}],`,
        `)`,
        `print(res.choices[0].message.content)`,
      ].join('\n');
    case 'curl':
    default:
      return [
        `curl ${apiBase}/chat/completions \\`,
        `  -H "Authorization: Bearer ${token}" \\`,
        `  -H "Content-Type: application/json" \\`,
        `  -d '{"model":"${m}","messages":[{"role":"user","content":"Hello ODAI"}]}'`,
      ].join('\n');
  }
}

export default function StartPage({ user, canManageKeys, onNavigate }) {
  const { message } = App.useApp();
  const [activeTab, setActiveTab] = useState('claude-code');
  const [copiedId, setCopiedId] = useState('');
  const [gateway, setGateway] = useState({ public_base_url: '', api_prefix: '/v1' });
  const [keys, setKeys] = useState([]);
  const [groups, setGroups] = useState([]);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let alive = true;
    const reqs = [
      api('/api/my/groups').catch(() => null),
      canManageKeys ? api('/api/my/keys').catch(() => null) : Promise.resolve(null),
    ];
    Promise.all(reqs).then(([gRes, kRes]) => {
      if (!alive) return;
      if (gRes?.gateway) setGateway(gRes.gateway);
      if (Array.isArray(gRes?.groups)) setGroups(gRes.groups.filter((g) => g.enabled !== false));
      if (Array.isArray(kRes?.keys)) setKeys(kRes.keys);
      setLoaded(true);
    });
    return () => { alive = false; };
  }, [canManageKeys]);

  const originBase = useMemo(() => {
    const configured = String(gateway?.public_base_url || '').trim().replace(/\/+$/, '');
    if (configured) return configured;
    if (typeof window !== 'undefined' && window.location?.origin) return window.location.origin;
    return 'https://od10.chat';
  }, [gateway]);

  const apiPrefix = useMemo(() => {
    const raw = String(gateway?.api_prefix || '/v1').trim();
    const cleaned = '/' + raw.replace(/^\/+|\/+$/g, '');
    return cleaned === '/' ? '/v1' : cleaned;
  }, [gateway]);

  const apiBase = `${originBase}${apiPrefix}`;
  const activeKey = useMemo(() => keys.find((k) => k.enabled !== false) || keys[0] || null, [keys]);
  const sampleModel = useMemo(() => {
    for (const g of groups) {
      if (Array.isArray(g.allowed_models) && g.allowed_models.length) {
        const first = g.allowed_models.find((m) => m && !String(m).includes('*'));
        if (first) return first;
      }
    }
    return 'deepseek-flash';
  }, [groups]);

  const snippet = useMemo(
    () => buildSnippet(activeTab, originBase, apiBase, activeKey ? `${activeKey.key_prefix}***` : '', sampleModel),
    [activeTab, originBase, apiBase, activeKey, sampleModel],
  );

  const copyText = async (id, text, okMsg = '已复制') => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(id);
      message.success(okMsg);
      window.setTimeout(() => setCopiedId((prev) => (prev === id ? '' : prev)), 1800);
    } catch {
      message.error('复制失败，请手动选中复制');
    }
  };

  const balance = Number(user?.balance_od || 0);

  return (
    <section className="start-stage" aria-label="开始使用 ODAI">
      <header className="start-hero">
        <h1 className="start-title">开始使用 ODAI</h1>
        <p className="start-lead">统一网关入口，兼容 OpenAI、Claude、Responses 与 Gemini 协议</p>
        <div className="start-actions">
          {canManageKeys ? (
            <button
              type="button"
              className="start-btn start-btn-primary"
              onClick={() => onNavigate('keys')}
            >
              <KeyRound size={16} strokeWidth={1.9} aria-hidden="true" />
              <span>{keys.length ? '管理 API Key' : '创建 API Key'}</span>
              <ArrowRight size={15} strokeWidth={2} aria-hidden="true" />
            </button>
          ) : (
            <button
              type="button"
              className="start-btn start-btn-primary"
              onClick={() => onNavigate('accounts')}
            >
              <Layers size={16} strokeWidth={1.9} aria-hidden="true" />
              <span>查看可用账户</span>
              <ArrowRight size={15} strokeWidth={2} aria-hidden="true" />
            </button>
          )}
          <button
            type="button"
            className="start-btn start-btn-glass"
            onClick={() => onNavigate(canManageKeys ? 'accounts' : 'logs')}
          >
            <span>{canManageKeys ? '浏览可用账户' : '查看调用日志'}</span>
          </button>
          {balance <= 0 && (
            <button
              type="button"
              className="start-btn start-btn-glass"
              onClick={() => onNavigate('redeem')}
            >
              <span>兑换 OD 币</span>
            </button>
          )}
        </div>
      </header>

      <div className="start-dock" role="region" aria-label="快速接入配置">
        <div className="start-dock-head">
          <div className="start-endpoint-bar">
            <span className="start-field-label">网关地址</span>
            <code className="start-endpoint-value">{apiBase}</code>
            <button
              type="button"
              className="start-icon-copy"
              onClick={() => copyText('base', apiBase, '已复制网关地址')}
              aria-label="复制网关地址"
            >
              {copiedId === 'base' ? <Check size={14} strokeWidth={2.2} /> : <Copy size={14} strokeWidth={1.9} />}
              <span>{copiedId === 'base' ? '已复制' : '复制'}</span>
            </button>
          </div>
          {canManageKeys && (
            <button
              type="button"
              className="start-key-pill"
              onClick={() => onNavigate('keys')}
            >
              <KeyRound size={13} strokeWidth={1.9} aria-hidden="true" />
              <span>
                {!loaded
                  ? '加载密钥…'
                  : activeKey
                    ? `${activeKey.name} · ${activeKey.key_prefix}`
                    : '暂无 Key，点击创建'}
              </span>
            </button>
          )}
        </div>

        <div className="start-tabs" role="tablist" aria-label="客户端配置示例">
          {CLIENT_TABS.map((tab) => {
            const active = tab.id === activeTab;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                className={`start-tab${active ? ' is-active' : ''}`}
                onClick={() => setActiveTab(tab.id)}
              >
                {tab.iconId ? (
                  <LoadingIcon
                    className="start-tab-icon"
                    src={clientIcon(tab.iconId)}
                    fallback={tab.label}
                    size={15}
                  />
                ) : tab.fallbackIcon === 'code' ? (
                  <Code2 size={14} strokeWidth={1.9} aria-hidden="true" />
                ) : (
                  <Terminal size={14} strokeWidth={1.9} aria-hidden="true" />
                )}
                <span>{tab.label}</span>
              </button>
            );
          })}
        </div>

        <div className="start-code-wrap">
          <pre className="start-code"><code>{snippet}</code></pre>
          <button
            type="button"
            className="start-code-copy"
            onClick={() => copyText(`code-${activeTab}`, snippet, '已复制配置代码')}
            aria-label="复制配置代码"
          >
            {copiedId === `code-${activeTab}` ? <Check size={14} strokeWidth={2.2} /> : <Copy size={14} strokeWidth={1.9} />}
            <span>{copiedId === `code-${activeTab}` ? '已复制' : '复制'}</span>
          </button>
        </div>

        <div className="start-protocols" aria-label="支持的接口路径">
          {PROTOCOLS.map((item) => {
            const full = `${apiBase}${item.path}`;
            const id = `proto-${item.label}`;
            return (
              <button
                key={item.label}
                type="button"
                className="start-proto-chip"
                onClick={() => copyText(id, full, `已复制 ${item.label} 接口地址`)}
                title={`点击复制 ${full}`}
              >
                <b>{item.label}</b>
                <span>{apiPrefix}{item.path}</span>
              </button>
            );
          })}
        </div>
      </div>
    </section>
  );
}
