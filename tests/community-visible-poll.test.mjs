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
test('consecutive failures back off to 15s cap and recover after success',async()=>{
 const doc=new EventTarget();doc.hidden=false;
 const results=[false,false,false,false,false,true];let i=0,next=null;const delays=[];
 const timers={setTimeout(f,delay){next=f;delays.push(delay);return delays.length},clearTimeout(){next=null}};
 const stop=startCommunityPoll(()=>results[i++],1000,doc,timers);
 await flush();
 for(let n=0;n<results.length-1;n++){assert.equal(typeof next,'function');next();await flush()}
 assert.deepEqual(delays,[2000,4000,8000,15000,15000,1000]);
 stop();assert.equal(next,null);
});
test('thrown read errors back off the same way',async()=>{
 const doc=new EventTarget();doc.hidden=false;
 let i=0,next=null;const delays=[];
 const timers={setTimeout(f,delay){next=f;delays.push(delay);return delays.length},clearTimeout(){next=null}};
 const stop=startCommunityPoll(()=>{if(i++<5)throw new Error('offline');return true},1000,doc,timers);
 await flush();
 for(let n=0;n<5;n++){assert.equal(typeof next,'function');next();await flush()}
 assert.equal(i,6);
 assert.deepEqual(delays,[2000,4000,8000,15000,15000,1000]);
 stop();assert.equal(next,null);
});
