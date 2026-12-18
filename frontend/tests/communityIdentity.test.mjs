import test from 'node:test';
import assert from 'node:assert/strict';
import {avatarSource, seatName} from '../src/communityIdentity.mjs';

test('only self uses their current site profile, never another player', () => {
  const user={username:'newName',avatar:'https://avatar.example.test/self.png'};
  const row={name:'oldName',avatar:'/static/avatars/lorelei-01.svg'};
  assert.equal(avatarSource({...row,mine:true},user),user.avatar);
  assert.equal(seatName({...row,mine:true},user),'newName');
  assert.equal(avatarSource(row,user),row.avatar);
  assert.equal(seatName(row,user),'oldName');
  assert.equal(avatarSource({avatar:user.avatar},user),undefined);
});

test('system aliases stay labelled even when matching a human name', () => {
  const bot={name:'Lee',bot:true,avatar:'/static/avatars/lorelei-01.svg'};
  assert.equal(seatName(bot),'Lee · 系统');
  assert.equal(seatName({...bot,bot:false}),'Lee');
  assert.equal(avatarSource(bot),undefined);
  assert.equal(seatName(null),'空座');
});
