import assert from 'node:assert/strict';
import {cardSpeech, publicCardGroup} from '../frontend/src/communityCards.mjs';
assert.deepEqual([0,1,2,3,48,51,52,53].map(cardSpeech), ['黑桃3','红桃3','梅花3','方块3','黑桃2','方块2','小王','大王']);
assert.equal(new Set(Array.from({length:54},(_,id)=>cardSpeech(id))).size,54);
assert.equal(publicCardGroup('底牌',[0,1,2],true),'底牌：3 张牌背');
assert.equal(publicCardGroup('底牌',[12,52,53],true),'底牌：3 张牌背');
assert.equal(publicCardGroup('雪松的明牌',[1,52,53]),'雪松的明牌：红桃3、小王、大王');
assert.equal(publicCardGroup('',[0,11,23]),undefined); // own mini stack is redundant
assert.equal(publicCardGroup('出牌',[]),undefined);
assert.equal(publicCardGroup('出牌',[null,56]),undefined);
