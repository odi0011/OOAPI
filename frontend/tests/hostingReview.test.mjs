import test from 'node:test';
import assert from 'node:assert/strict';
import { canBindGroup, reviewActions } from '../src/hostingReview.mjs';

test('group controls require affirmative evidence and respect a pending flag', () => {
  for (const row of [{}, { group_assignable: false }, { pending: true, group_assignable: true }]) {
    assert.equal(canBindGroup(row), false);
  }
  assert.equal(canBindGroup({ group_assignable: true, pending: false }), true);
});

test('draft, submitted and withdrawn have distinct actions', () => {
  const row = { shared: true, pending_by: 7 };
  assert.equal(reviewActions({ ...row, draft: true }).pending, false);
  assert.equal(reviewActions({ ...row, state: 'pending' }).pending, true);
  assert.equal(reviewActions({ ...row, state: 'pending' }).live, false);
  for (const state of ['withdrawn', 'rejected']) {
    assert.deepEqual(reviewActions({ ...row, state }), {
      draft: false, pending: false, live: false, reopen: true, withdraw: false,
    });
    assert.equal(reviewActions({ state, stopped: true }).reopen, false);
  }
  assert.equal(reviewActions({ state: 'pending', pending_by: null }).live, false);
  assert.equal(reviewActions({ state: 'active', shared: true }).withdraw, true);
  assert.equal(reviewActions({ state: 'paused' }).live, true);
});
