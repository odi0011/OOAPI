import test from 'node:test';
import assert from 'node:assert/strict';
import {applyResults, reconcileStatus} from './liveStatus.mjs';

test('live failure replaces oldest success and survives stale dashboard refresh', () => {
  const runs = Array.from({length:60}, (_,i) => ({id:i+1,status:'success'}));
  const old = {accounts:[{id:14,runs}]};
  const event = {14:{done:true,run:{id:61,status:'failed'},dispatch_paused:true,auth_paused:true}};
  const current = applyResults(old,event);
  const row = reconcileStatus(current,old).accounts[0];
  assert.equal(row.runs.length,60);
  assert.equal(row.runs.at(-1).status,'failed');
  assert.equal(row.runs.filter(r=>r.status==='success').length,59);
  assert.equal(row.auth_paused,true);
  assert.deepEqual(applyResults(current,event),current);
  const recovered = applyResults(current,{14:{done:true,run:{id:62,status:'success'},dispatch_paused:false,auth_paused:false}});
  assert.equal(recovered.accounts[0].dispatch_paused,false);
  assert.deepEqual(reconcileStatus(current,{accounts:[]}).accounts,[]);
});
