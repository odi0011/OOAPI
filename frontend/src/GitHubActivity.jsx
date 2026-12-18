import React, { useMemo, useState } from 'react';
import { formatTokens } from './logAnalytics';

function ModelAvatar({ item, size = 22 }) {
  return (
    <span className="gh-avatar" style={{ width: size, height: size }} title={item.name}>
      {item.icon || <span>{String(item.name || '?').slice(0, 1).toUpperCase()}</span>}
    </span>
  );
}

export default function GitHubActivity({
  items = [],
  contributions = [],
  title = '消耗最多的模型',
  defaultOpen = false,
}) {
  const [open, setOpen] = useState(defaultOpen);
  const weeks = useMemo(() => {
    const out = [];
    for (let i = 0; i < contributions.length; i += 7) out.push(contributions.slice(i, i + 7));
    return out;
  }, [contributions]);
  const top = items.slice(0, 8);
  const total = items.reduce((sum, item) => sum + (Number(item.tokens) || 0), 0);

  return (
    <section className="logs-widget gh-activity" aria-label={title}>
      <div className="gh-head">
        <div>
          <p className="gh-title">{title}</p>
          <small title={`${formatTokens(total)} Token`}>{formatTokens(total, true)} Token</small>
        </div>
        <span className="gh-count">{items.length} 模型</span>
      </div>

      <div className="gh-grid" role="img" aria-label={`${title} Token 活跃度`}>
        {weeks.map((week, weekIndex) => (
          <div className="gh-week" key={weekIndex}>
            {week.map(day => (
              <span
                key={day.date}
                className={`gh-cell gh-level-${day.level}`}
                title={`${day.date} · ${formatTokens(day.count)} Token`}
              />
            ))}
          </div>
        ))}
      </div>

      {top.length > 0 ? (
        <div className={`gh-panel${open ? ' is-open' : ''}`}>
          <div className="gh-panel-head">
            {open ? (
              <span className="gh-panel-label">模型排行</span>
            ) : (
              <div className="gh-panel-preview">
                <ModelAvatar item={top[0]} size={24} />
                <div className="gh-preview-text">
                  <b title={top[0].name}>{top[0].name}</b>
                  <small title={`${formatTokens(top[0].tokens)} Token`}>{formatTokens(top[0].tokens, true)} Token</small>
                </div>
              </div>
            )}
            <div className="gh-panel-actions">
              {!open && top.length > 1 && (
                <span className="gh-avatar-stack">
                  {top.slice(1, 3).map((item, index) => <ModelAvatar key={index} item={item} size={22} />)}
                </span>
              )}
              <button
                type="button"
                className="gh-chevron"
                aria-expanded={open}
                aria-label={open ? '收起模型排行' : '展开模型排行'}
                onClick={() => setOpen(value => !value)}
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
                  strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <circle cx="12" cy="12" r="9.5" />
                  <path d="m15.5 10.2-3.5 3.6-3.5-3.6" />
                </svg>
              </button>
            </div>
          </div>
          {open && (
            <div className="gh-model-list">
              {top.map((item, index) => (
                <div className="gh-model-row" key={`${item.name}-${index}`}>
                  <ModelAvatar item={item} size={22} />
                  <span className="gh-model-name" title={item.name}>{item.name}</span>
                  <span className="gh-model-tokens" title={`${formatTokens(item.tokens)} Token`}>
                    {formatTokens(item.tokens, true)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : (
        <div className="gh-empty">暂无调用记录</div>
      )}
    </section>
  );
}
