import test from 'node:test';
import assert from 'node:assert/strict';
import {
  formatCompactTokens,
  formatDurationSec,
  parseRouteSnapshot,
} from './traceRoute.mjs';

const sampleRow = {
  status_code: 200,
  account_id: 22,
  account_name: 'odi0011',
  model: 'fuck-deepseek',
  native_model: 'deepseek-v4.1-flash-sg',
  native_app: 'workbuddy_ai',
  native_label: 'WorkBuddy AI',
  native_icon: '/static/icons/workbuddy.png',
  group_apps: [
    { id: 'workbuddy_ai', short: 'WorkBuddy AI', icon: '/static/icons/workbuddy.png' },
  ],
};

test('formatDurationSec and formatCompactTokens format concisely', () => {
  assert.equal(formatDurationSec(45), '45 秒');
  assert.equal(formatDurationSec(1524), '25 分 24 秒');
  assert.equal(formatDurationSec(3660), '1 小时 1 分');
  assert.equal(formatCompactTokens(500), '500');
  assert.equal(formatCompactTokens(128000), '128K');
  assert.equal(formatCompactTokens(218314), '218.3K');
  assert.equal(formatCompactTokens(1000000), '1M');
});

test('parseRouteSnapshot separates cooldown skips, ranked candidates, failover attempts, and variant metadata', () => {
  const route = {
    steps: [
      { account: 22, app: 'workbuddy_ai', reason: '模型冷却 RATE_LIMITED · 剩余 1524 秒 · deepseek-v4.1-flash' },
      { account: 22, app: 'workbuddy_ai', reason: 'smart 候选 1 · deepseek-v4.1-flash' },
      { account: 22, app: 'workbuddy_ai', reason: 'smart 候选 2 · deepseek-v4.1-flash-sg' },
      { account: 24, app: 'workbuddy_ai', reason: 'smart 候选 3 · deepseek-v4.1-flash-sg' },
      {
        account: 22,
        model: 'deepseek-v4.1-flash',
        reason: '调用 · 推理 high · thinking 未指定 · 上限 128000 · 工具 55 · 回传 224 · 选择 auto · 并行 未指定 · 请求 128000 → 实际 128000 · 目录上限 128000 · 原样',
        output_plan: { requested: 128000, effective: 128000, maximum: 128000, input_limit: 1000000, estimated_input: 218314, reason: '原样' },
      },
      { account: 22, model: 'deepseek-v4.1-flash', reason: 'upstream_throttled · 上游请求号 req_123' },
      {
        account: 22,
        model: 'deepseek-v4.1-flash-sg',
        reason: '调用 · 推理 high · thinking 未指定 · 上限 128000 · 工具 55 · 回传 224 · 选择 auto · 并行 未指定 · 请求 128000 → 实际 128000 · 目录上限 128000 · 原样',
        output_plan: { requested: 128000, effective: 128000, maximum: 128000, input_limit: 1000000, estimated_input: 218314, reason: '原样' },
      },
    ],
    variant: {
      alias: 'fuck-deepseek',
      base: 'deepseek-flash',
      template: 'card',
      channel: 'system',
      action: 'reanchor_switch',
      turn: 7,
      template_switches: 3,
      skills: ['root-cause-debug'],
    },
  };

  const parsed = parseRouteSnapshot(route, sampleRow);
  assert.equal(parsed.skips.length, 1);
  assert.equal(parsed.skips[0].tag, '冷却中');
  assert.equal(parsed.skips[0].remainingText, '剩余 25 分 24 秒');
  assert.equal(parsed.skips[0].model, 'deepseek-v4.1-flash');
  assert.equal(parsed.skips[0].app.label, 'WorkBuddy AI');

  assert.equal(parsed.candidates.length, 3);
  assert.equal(parsed.candidates[0].status, 'failed');
  assert.equal(parsed.candidates[0].failLabel, '上游限流');
  assert.equal(parsed.candidates[1].status, 'selected');
  assert.equal(parsed.candidates[2].status, 'standby');

  assert.equal(parsed.attempts.length, 2);
  assert.equal(parsed.attempts[0].status, 'failed');
  assert.equal(parsed.attempts[0].errorLabel, '上游限流');
  assert.equal(parsed.attempts[0].upstreamReqId, 'req_123');
  assert.equal(parsed.attempts[0].app.icon, '/static/icons/workbuddy.png');
  assert.equal(parsed.attempts[1].status, 'ok');
  assert.equal(parsed.attempts[1].effort, 'high');
  assert.equal(parsed.attempts[1].toolsCount, 55);
  assert.equal(parsed.attempts[1].toolResultsCount, 224);
  assert.equal(parsed.attempts[1].toolChoice, 'auto');
  assert.equal(parsed.attempts[1].thinking, '');

  assert.equal(parsed.winningAttempt.model, 'deepseek-v4.1-flash-sg');
  assert.equal(parsed.failedAttempts, 1);
  assert.equal(parsed.variant.actionLabel, '切换重锚');
  assert.deepEqual(parsed.variant.skills, ['root-cause-debug']);
});

test('parseRouteSnapshot handles pre-route body validation error cleanly', () => {
  const parsed = parseRouteSnapshot(
    { steps: [{ account: '—', reason: 'body · 请求体必须是有效的 JSON · 请求 ID chatcmpl-123' }] },
    { status_code: 400 },
  );
  assert.equal(parsed.attempts.length, 0);
  assert.equal(parsed.errors.length, 1);
  assert.equal(parsed.errors[0].label, '请求体格式错误');
});
