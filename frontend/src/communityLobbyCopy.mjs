function matchingNote(r,now,stale=false){
  if(stale||!r||r.phase!=='waiting'||r.position>0)return '';
  if(r.bot_enabled===false)return '仅限真人，满 3 人开局';
  if(r.bot_enabled!==true)return '';
  if(!r.occupied&&Number.isFinite(r.fill_seconds)&&r.fill_seconds>0)return '首位入座后 '+r.fill_seconds+' 秒未满，系统补位';
  if(r.bot_fill_at>0&&Number.isFinite(now)){const left=Math.ceil(r.bot_fill_at-now);return left>0?'未满时，'+left+' 秒后系统补位':'正在同步开局状态';}
  return '';
}
function rankDisplayName(row,user){
  if(row.mine)return user?.username||row.name;
  return typeof row.name==='string'?row.name.replace(/^牌友·([0-9A-F]{8})$/,'用户·$1'):'匿名用户';
}
export {matchingNote,rankDisplayName};
