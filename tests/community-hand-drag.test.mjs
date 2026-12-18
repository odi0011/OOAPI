import assert from 'node:assert/strict';
import test from 'node:test';
import {handDragState} from '../frontend/src/communityHand.mjs';

test('sweep only while the initiating pointer still holds the primary button', () => {
  const state = {pointerId: 3};
  const event = {pointerId:3, pointerType:'mouse', buttons:1};
  assert.equal(handDragState(state,event), 'sweep');
  assert.equal(handDragState(state,{...event, buttons:0}), 'end');
  assert.equal(handDragState(state,{...event, buttons:2}), 'end');
  assert.equal(handDragState(state,{...event, pointerId:4}), 'ignore');
  assert.equal(handDragState(state,{...event, pointerType:'touch'}), 'ignore');
  assert.equal(handDragState(null,event), 'ignore');
});
