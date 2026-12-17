import React, { useCallback, useEffect, useState } from 'react';
import { Avatar, Button, Flex, Typography } from 'antd';
import { CheckCircleFilled, ReloadOutlined } from '@ant-design/icons';

function pickBatch(library, count, previous = []) {
  if (!library.length) return [];
  const limit = Math.min(Math.max(1, count), library.length);
  const shuffle = (list) => {
    const copy = [...list];
    for (let i = copy.length - 1; i > 0; i -= 1) {
      const j = Math.floor(Math.random() * (i + 1));
      [copy[i], copy[j]] = [copy[j], copy[i]];
    }
    return copy;
  };
  if (library.length <= limit) return [...library];
  const prevSet = new Set(previous);
  const unseen = shuffle(library.filter((item) => !prevSet.has(item)));
  const seen = shuffle(library.filter((item) => prevSet.has(item)));
  return [...unseen, ...seen].slice(0, limit);
}

export default function AvatarPicker({
  library = [],
  count = 6,
  value,
  onChange,
  disabled = false,
  preserveSelection = false,
  label = '选择头像',
}) {
  const limit = Math.max(1, Number(count) || 6);
  const canRefresh = library.length > limit;
  const libraryKey = `${limit}|${library.join('\n')}`;

  const [choices, setChoices] = useState(() => pickBatch(library, limit));

  useEffect(() => {
    let next = pickBatch(library, limit);
    if (value && library.includes(value) && !next.includes(value)) {
      next = [value, ...next.slice(0, Math.max(0, limit - 1))];
    }
    setChoices(next);
    if (!preserveSelection && next.length && (!value || !library.includes(value))) {
      const randomItem = next[Math.floor(Math.random() * next.length)];
      onChange?.(randomItem);
    }
  }, [libraryKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const refreshBatch = useCallback(() => {
    const next = pickBatch(library, limit, choices);
    setChoices(next);
    if (!preserveSelection && next.length && !next.includes(value)) {
      onChange?.(next[Math.floor(Math.random() * next.length)]);
    }
  }, [library, limit, choices, value, onChange, preserveSelection]);

  if (!choices.length) return null;

  return (
    <div className="avatar-picker">
      <Flex align="center" justify="space-between" className="avatar-picker-head">
        <Typography.Text className="avatar-picker-label">{label}</Typography.Text>
        {canRefresh && (
          <Button
            size="small"
            type="text"
            className="avatar-picker-refresh"
            disabled={disabled}
            icon={<ReloadOutlined aria-hidden />}
            onClick={refreshBatch}
          >
            换一批
          </Button>
        )}
      </Flex>
      <div className="avatar-picker-grid" role="radiogroup" aria-label={label}>
        {choices.map((src, index) => {
          const selected = value === src;
          return (
            <button
              key={src}
              type="button"
              role="radio"
              disabled={disabled}
              aria-label={`头像 ${index + 1}`}
              aria-checked={selected}
              className={`avatar-picker-item${selected ? ' is-selected' : ''}`}
              tabIndex={(selected || (!choices.includes(value) && index === 0)) ? 0 : -1}
              onKeyDown={(event) => {
                const move = { ArrowLeft: -1, ArrowUp: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
                if (!move) return;
                event.preventDefault();
                const next = (index + move + choices.length) % choices.length;
                onChange?.(choices[next]);
                event.currentTarget.parentElement.querySelectorAll('[role="radio"]')[next]?.focus();
              }}
              onClick={() => onChange?.(src)}
            >
              <Avatar size={46} alt="" src={src} className="avatar-picker-img" />
              {selected && <CheckCircleFilled aria-hidden className="avatar-picker-check" />}
            </button>
          );
        })}
      </div>
    </div>
  );
}
