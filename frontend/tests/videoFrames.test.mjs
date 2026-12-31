import { test } from 'node:test';
import assert from 'node:assert/strict';
import { sampleTimes, timestamp } from '../src/videoFrames.mjs';

test('ordered samples stay away from the end of the video', () => {
  assert.deepEqual(sampleTimes(9, 3), [1.5, 4.5, 7.5]);
  for (const count of [3, 6, 9]) {
    const times = sampleTimes(0.05, count);
    assert.ok(times[0] > 0 && times.at(-1) < 0.05);
    assert.equal(times.length, count);
  }
  for (const n of [0, NaN, Infinity]) assert.throws(() => sampleTimes(n, 6));
  assert.throws(() => sampleTimes(5, 30));
  assert.equal(timestamp(62.57), '01:02.5');
});
