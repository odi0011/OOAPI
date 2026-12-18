import {test} from 'node:test';
import assert from 'node:assert/strict';
import {measureDealtHand,animateDealtHand} from '../src/communityDealMotion.js';
test('animate only additions in arrival order; existing cards only slide into sorted positions',()=>{
 const seen=[];
 const c=(id,x)=>({offsetLeft:x,dataset:{card:id},animate(frames,opts){seen.push([id,frames[0],opts]);return {cancel(){}}}});
 const prior=measureDealtHand({children:[c('3',0),c('K',23)]});
 const next=measureDealtHand({children:[c('3',0),c('5',23),c('8',46),c('K',69)]});
 assert.equal(animateDealtHand(prior,next).length,3);
 assert.deepEqual(seen.map(x=>x[0]),['5','8','K']);
 assert.deepEqual(seen.slice(0,2).map(x=>x[2].delay),[0,34]);
 assert.deepEqual(seen[2][1],{transform:'translateX(-46px)'});
 assert.deepEqual(animateDealtHand(next,next),[]);
});
