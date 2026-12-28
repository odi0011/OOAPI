import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  budgetAdviceTone,
  formatWaitDuration,
  qualityComponentRows,
  qualityFaultItems,
} from '../frontend/src/hostingInsights.mjs';

test('wait duration formatting handles seconds, minutes, hours and days', () => {
  assert.equal(formatWaitDuration(0), '0 秒');
  assert.equal(formatWaitDuration(45), '45 秒');
  assert.equal(formatWaitDuration(90), '2 分钟');
  assert.equal(formatWaitDuration(3600), '1.0 小时');
  assert.equal(formatWaitDuration(90000), '1.0 天');
  assert.equal(formatWaitDuration(null), '—');
  assert.equal(formatWaitDuration(-1), '—');
  assert.equal(formatWaitDuration('bad'), '—');
});

test('budget advice tone maps increase/decrease/no_data safely', () => {
  assert.equal(budgetAdviceTone('increase'), 'good');
  assert.equal(budgetAdviceTone('decrease'), 'warn');
  assert.equal(budgetAdviceTone('no_data'), 'muted');
  assert.equal(budgetAdviceTone('keep'), 'neutral');
  assert.equal(budgetAdviceTone(undefined), 'neutral');
});

test('quality explanation helpers expose component breakdown and attributed faults', () => {
  const quality = {
    explanation: {
      components: {
        success_rate: {
          label: '成功率', weight: 0.6, contribution: 48.2, neutral: false,
          explanation: '归因后有效成功率 80%',
        },
        ttft: {
          label: 'TTFT 延迟', weight: 0.2, contribution: 16.4, neutral: false,
          explanation: '中位数 800ms',
        },
        budget: {
          label: '预算余量', weight: 0.1, contribution: 7, neutral: true,
          explanation: '中性值',
        },
        concurrency: {
          label: '并发占用', weight: 0.1, contribution: 9, neutral: false,
          explanation: '占用 10%',
        },
      },
      faults: {
        owner_faults_24h: 2,
        upstream_faults_24h: 3,
        unknown_faults_24h: 1,
      },
    },
  };
  const rows = qualityComponentRows(quality);
  assert.deepEqual(rows.map((row) => row.key), ['success_rate', 'ttft', 'budget', 'concurrency']);
  assert.equal(rows[0].weightText, '60%');
  assert.equal(rows[0].contributionText, '48.2');
  assert.equal(rows[2].neutral, true);
  assert.deepEqual(qualityComponentRows(null), []);
  const faults = qualityFaultItems(quality);
  assert.deepEqual(faults.map((item) => item.value), [2, 3, 1]);
  assert.match(faults[1].label, /不计入分母/);
});

test('Hosting page wires forecast, guidance, quality explanation and SLA UI', () => {
  const source = readFileSync(
    fileURLToPath(new URL('../frontend/src/Hosting.jsx', import.meta.url)),
    'utf8',
  );
  assert.match(source, /function EarningsInsights/);
  assert.match(source, /qualityExplanation/);
  assert.match(source, /oc-health-guidance/);
  assert.match(source, /review_sla/);
  assert.match(source, /formatWaitDuration/);
});
