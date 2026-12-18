import {test} from 'node:test';
import assert from 'node:assert/strict';
import {communityRequest} from '../src/communityRequest.js';

const stall=(_path,{signal})=>new Promise((_resolve,reject)=>{
  if(signal.aborted)reject(new DOMException('aborted','AbortError'));
  else signal.addEventListener('abort',()=>reject(new DOMException('aborted','AbortError')),{once:true});
});

test('read timeout bounds the entire request including slow JSON',async t=>{
  t.mock.method(globalThis,'fetch',async (_url,opts)=>({ok:true,status:200,json:()=>stall(null,opts)}));
  await assert.rejects(communityRequest('/lobby',{},15),{message:'连接超时，请重试。'});
});
test('unknown mutation outcome is not replayed',async t=>{
  const fetch=t.mock.method(globalThis,'fetch',stall);
  await assert.rejects(communityRequest('/action',{method:'POST'},15),{uncertain:true});
  assert.equal(fetch.mock.callCount(),1);
});
test('preserve definitive 409 as opposed to an unknown 5xx',async t=>{
  let status=409;t.mock.method(globalThis,'fetch',async()=>({ok:false,status,json:async()=>({detail:'stale'})}));
  await assert.rejects(communityRequest('/action',{method:'POST'}),{status:409,message:'stale'});
  status=503;await assert.rejects(communityRequest('/action',{method:'POST'}),{uncertain:true});
});
test('parent cancellation does not signal timeout',async t=>{
  t.mock.method(globalThis,'fetch',stall);const c=new AbortController();
  const pending=communityRequest('/lobby',{signal:c.signal},1000);c.abort();
  await assert.rejects(pending,{name:'AbortError'});
});
