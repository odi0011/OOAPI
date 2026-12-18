import assert from 'node:assert/strict';
import {test} from 'node:test';
import {startCommunityPoll} from '../frontend/src/communityPoll.mjs';
const flush=()=>new Promise(resolve=>setImmediate(resolve));
test('visible tab refreshes immediately without duplicate reads or after-unmount timers',async()=>{
 const doc=new EventTarget();doc.hidden=true;
 let timer=null,lastDelay,calls=0,finish;
 const timers={setTimeout(f,delay){timer=f;lastDelay=delay;return 1},clearTimeout(){timer=null}};
 const stop=startCommunityPoll(()=>{calls++;return new Promise(resolve=>finish=resolve)},1000,doc,timers);
 assert.equal(calls,1);finish();await flush();assert.equal(lastDelay,5000);
 doc.hidden=false;doc.dispatchEvent(new Event('visibilitychange'));assert.equal(calls,2);assert.equal(timer,null);
 doc.dispatchEvent(new Event('visibilitychange'));assert.equal(calls,2);
 finish();await flush();assert.equal(lastDelay,1000);
 doc.hidden=true;doc.dispatchEvent(new Event('visibilitychange'));assert.equal(calls,2);
 timer();assert.equal(calls,3);stop();finish();await flush();assert.equal(timer,null);
 doc.hidden=false;doc.dispatchEvent(new Event('visibilitychange'));assert.equal(calls,3);
});
