import {test} from 'node:test';
import assert from 'node:assert/strict';
import {matchingNote,rankDisplayName} from '../src/communityLobbyCopy.mjs';
const waiting={phase:'waiting',occupied:0,position:0,bot_enabled:true,fill_seconds:15};
test('pre-join policy mirrors actual configuration and never invents timing',()=>{
 assert.match(matchingNote(waiting,20),/15 秒/);assert.match(matchingNote({...waiting,fill_seconds:27},20),/27 秒/);assert.match(matchingNote({...waiting,bot_enabled:false},20),/仅限真人/);assert.equal(matchingNote({...waiting,bot_enabled:undefined},20),'');assert.equal(matchingNote({...waiting,fill_seconds:null},20),'');
});
test('do not present queue ETA, false starts, or moving stale timers',()=>{
 const started={...waiting,occupied:2,bot_fill_at:111};
 assert.equal(matchingNote(started,100.2),'未满时，11 秒后系统补位');assert.equal(matchingNote(started,115),'正在同步开局状态');assert.equal(matchingNote(started,115,true),'');
 for(const phase of ['playing','cooldown'])assert.equal(matchingNote({...started,phase},105),'');
 assert.equal(matchingNote({...started,position:1},105),'');
});
test('API users are not described as card players; self always uses own profile',()=>{
 const id={mine:false,name:'牌友·A0123BCD'};
 assert.equal(rankDisplayName(id,{}),'用户·A0123BCD');assert.equal(rankDisplayName({...id,mine:true},{username:'牌友·A0123BCD'}),'牌友·A0123BCD');assert.equal(rankDisplayName({...id,name:'特殊化名'},{}),'特殊化名');
});
