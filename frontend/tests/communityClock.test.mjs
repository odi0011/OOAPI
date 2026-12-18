import {test} from 'node:test';
import assert from 'node:assert/strict';
import {clockAnchor,clockRead} from '../src/communityClockCore.js';
test('cooldown first render uses its server snapshot even after an idle lobby',()=>{
  const anchor=clockAnchor(10000,900000);
  assert.equal(Math.ceil(10020-clockRead(anchor,900000)),20);
  assert.equal(Math.ceil(10020-clockRead(anchor,917200)),3);
});
test('wall-clock jumps do not advance or rewind the turn; next snapshot reanchors',()=>{
  const saved=Date.now, anchor=clockAnchor(10000,3);
  try {
    for(const bad of [0,9e12]) {
      Date.now=()=>bad;
      assert.equal(Math.ceil(10025-clockRead(anchor,23003)),2);
    }
    assert.equal(clockRead(clockAnchor(11000,24003),25003),11001);
  } finally {Date.now=saved}
});
