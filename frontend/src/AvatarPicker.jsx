import React, { useCallback, useEffect, useState } from 'react';
import { Avatar, Button, Flex, theme, Typography } from 'antd';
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

export default function AvatarPicker({ library = [], count = 6, value, onChange, disabled = false }) {
  const { token } = theme.useToken();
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
    if (next.length && (!value || !library.includes(value))) {
      const randomItem = next[Math.floor(Math.random() * next.length)];
      onChange?.(randomItem);
    }
  }, [libraryKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const refreshBatch = useCallback(() => {
    const next = pickBatch(library, limit, choices);
    setChoices(next);
    if (next.length && !next.includes(value)) {
      onChange?.(next[Math.floor(Math.random() * next.length)]);
    }
  }, [library, limit, choices, value, onChange]);

  if (!choices.length) return null;

  return (
    <Flex vertical gap={8}>
      <Flex align="center" justify="space-between">
        <Typography.Text type="secondary">选择头像</Typography.Text>
        {canRefresh && (
          <Button
            size="small"
            type="link"
            disabled={disabled}
            icon={<ReloadOutlined aria-hidden />}
            onClick={refreshBatch}
          >
            换一批
          </Button>
        )}
      </Flex>
      <Flex wrap gap={10} role="radiogroup" aria-label="选择头像">
        {choices.map((src, index) => {
          const selected = value === src;
          return (
            <Button
              key={src}
              type="text"
              role="radio"
              disabled={disabled}
              aria-label={`头像 ${index + 1}`}
              tabIndex={(selected || (!choices.includes(value) && index === 0)) ? 0 : -1}
              onKeyDown={(event) => {
                const move = { ArrowLeft: -1, ArrowUp: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
                if (!move) return;
                event.preventDefault();
                const next = (index + move + choices.length) % choices.length;
                onChange?.(choices[next]);
                event.currentTarget.parentElement.querySelectorAll('[role="radio"]')[next]?.focus();
              }}
              aria-checked={selected}
              onClick={() => onChange?.(src)}
              style={{
                padding: 3,
                height: 'auto',
                borderRadius: '50%',
                position: 'relative',
                border: `2px solid ${selected ? token.colorPrimary : 'transparent'}`,
              }}
            >
              <Avatar size={46} alt="" src={src} />
              {selected && (
                <CheckCircleFilled
                  aria-hidden
                  style={{
                    position: 'absolute',
                    right: 0,
                    bottom: 0,
                    color: token.colorPrimary,
                    background: '#fff',
                    borderRadius: '50%',
                    fontSize: 15,
                  }}
                />
              )}
            </Button>
          );
        })}
      </Flex>
    </Flex>
  );
}
