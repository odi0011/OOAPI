import test from 'node:test';
import assert from 'node:assert/strict';
import {finalFrameKey,afterFinalFrame,personalResult} from '../src/communitySettlement.mjs';

const room = {round_id:9,players:[{mine:true}],stage:'settling'};
test('one observation key for final play and settlement, even if poll skips settling',() => {
  for(const stage of ['settling','done']) assert.equal(finalFrameKey({...room,stage},false),9);
  assert.equal(finalFrameKey(room,true),null);
  assert.equal(finalFrameKey({...room,stage:'deal'},false),null);
  assert.equal(finalFrameKey({...room,players:[{mine:false}]},false),null);
});
test('hold observed final board for a second, ignore callbacks after close or a new round',() => {
  let job,wait,ready=null,cancelled=false;
  const arm=()=>afterFinalFrame(9,k=>{ready=k;},(cb,ms)=>{job=cb;wait=ms;return 5;},token=>{assert.equal(token,5);cancelled=true;});
  const close=arm();assert.equal(wait,1000);assert.equal(ready,null);
  close();job();assert.equal(cancelled,true);assert.equal(ready,null);
  arm();job();assert.equal(ready,9);
});
test('loser sees own result rather than only naming the winning side',() => {
  assert.equal(personalResult(-30),'本局落败');
  assert.equal(personalResult(30),'本局获胜');
});
