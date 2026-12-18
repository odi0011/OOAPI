import React, { useEffect, useState } from 'react';
import { GroupIcon } from './GroupIcon';
import { fmtOD } from './shared';
import { formatTokens } from './logAnalytics';

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

const startOfMonth = date => new Date(date.getFullYear(), date.getMonth(), 1);

function Chevron({ direction }) {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {direction === 'left' ? <path d="m14.5 6-6 6 6 6" /> : <path d="m9.5 6 6 6-6 6" />}
    </svg>
  );
}

export default function SubscriptionCalendar({ groups = [] }) {
  const [month, setMonth] = useState(() => startOfMonth(new Date()));
  const [expanded, setExpanded] = useState(null);

  useEffect(() => {
    if (!expanded) return undefined;
    const onKey = event => { if (event.key === 'Escape') setExpanded(null); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [expanded]);

  const year = month.getFullYear();
  const monthIndex = month.getMonth();
  const monthLabel = month.toLocaleString('en-US', { month: 'short' }).toUpperCase();
  const leading = month.getDay();
  const daysInMonth = new Date(year, monthIndex + 1, 0).getDate();
  const cellCount = Math.ceil((leading + daysInMonth) / 7) * 7;
  const cells = Array.from({ length: cellCount }, (_, index) => {
    const day = index - leading + 1;
    return day >= 1 && day <= daysInMonth ? new Date(year, monthIndex, day) : null;
  });
  const byDay = new Map(groups.slice(0, daysInMonth).map((group, index) => [index + 1, group]));
  const shiftMonth = step => setMonth(current => new Date(current.getFullYear(), current.getMonth() + step, 1));

  return (
    <section
      className="logs-widget sub-cal"
      aria-label="分组日历"
      onKeyDown={event => { if (event.key === 'Escape') setExpanded(null); }}
    >
      <div className="sub-cal-head">
        <div className="sub-cal-month">
          <h3><span>{monthLabel}</span> <em>{year}</em></h3>
          <div className="sub-cal-nav">
            <button type="button" aria-label="上个月" onClick={() => shiftMonth(-1)}><Chevron direction="left" /></button>
            <button type="button" aria-label="下个月" onClick={() => shiftMonth(1)}><Chevron direction="right" /></button>
          </div>
        </div>
        <div className="sub-cal-summary">
          <small>分组</small>
          <b>{groups.length}</b>
        </div>
      </div>

      <div className="sub-cal-weekdays" aria-hidden="true">
        {WEEKDAYS.map(day => <span key={day}>{day}</span>)}
      </div>

      <div className="sub-cal-grid" role="grid" aria-label={`${monthLabel} ${year} 分组`}>
        {cells.map((date, index) => {
          if (!date) return <span key={`blank-${index}`} className="sub-cal-blank" aria-hidden="true" />;
          const day = date.getDate();
          const group = byDay.get(day);
          if (!group) {
            return <span key={day} className="sub-cal-day" aria-hidden="true">{String(day).padStart(2, '0')}</span>;
          }
          return (
            <button
              key={day}
              type="button"
              className={`sub-cal-tile${expanded?.id === group.id ? ' is-active' : ''}`}
              aria-label={`${group.name}，查看分组明细`}
              title={group.name}
              onClick={() => setExpanded(group)}
            >
              <GroupIcon apps={group.apps} size={20} />
            </button>
          );
        })}
      </div>

      {expanded && (
        <div className="sub-cal-sheet" role="dialog" aria-modal="true" aria-label={`${expanded.name} 分组明细`}>
          <div className="sub-cal-sheet-head">
            <div className="sub-cal-sheet-title">
              <small>GROUP</small>
              <h4 title={expanded.name}>{expanded.name}</h4>
            </div>
            <button type="button" className="sub-cal-close" aria-label="关闭分组明细" onClick={() => setExpanded(null)}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2"
                strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M6 6l12 12M18 6 6 18" />
              </svg>
            </button>
          </div>
          <div className="sub-cal-detail">
            <div><small>分组</small><span>{expanded.name}</span></div>
            <div><small>KEY</small><span title={(expanded.keys || []).join('、')}>{(expanded.keys || []).join('、') || '—'}</span></div>
            <div><small>模型</small><span title={(expanded.models || []).join('、')}>{(expanded.models || []).join('、') || '—'}</span></div>
            <div className="sub-cal-pair">
              <div><small>总 Token</small><b>{formatTokens(expanded.tokens)}</b></div>
              <div><small>总消耗 OD币</small><b>{fmtOD(expanded.cost)}</b></div>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
