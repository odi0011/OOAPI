import {startCommunityPoll} from './communityPoll.mjs';
import useCommunityClock from './useCommunityClock';
import { finalFrameKey, afterFinalFrame, personalResult } from './communitySettlement.mjs';
import React,{useCallback,useEffect,useRef,useState} from 'react';
import {Modal} from 'antd';
import {communityRequest as api} from './communityRequest';
import {measureDealtHand,animateDealtHand} from './communityDealMotion';
import {card,cardSpeech,publicCardGroup} from './communityCards.mjs';
import {CardArt,Cover} from './CommunityArt';
import CommunityLobby,{PlayerIcon,roomIntent} from './CommunityLobby';
import { seatName } from './communityIdentity.mjs';
import './community.css';
import './communityHub.css';
import './communityVisual.css';
import './communityPattern.css';
import {handDragState} from './communityHand.mjs';
const SiteUser=React.createContext(null);
const fmt=n=>Number(n??0).toLocaleString('zh-CN');
const labels={join:'立即匹配',leave:'取消匹配',reveal:'明牌',call:'叫地主',decline:'不叫',rob:'抢地主',no_rob:'不抢',double0:'不加倍',double2:'加倍 ×2',double4:'超级加倍 ×4',play:'出牌',pass:'过',auto_on:'托管',auto_off:'取消托管'};
const compact=n=>new Intl.NumberFormat('en-US',{notation:'compact',maximumFractionDigits:1}).format(Number(n||0));
function membershipIntent(action,mode){
 return action==='leave'?(mode==='queued'?'cancel_queue':'cancel_seat'):(mode==='join'?'seat_now':'queue_next');
}
function useFeed(url,ms,enabled=true,actorId){
 const [value,set]=useState(null),[error,setError]=useState(''),[tick,reload]=useState(0);
 const refresh=useCallback(()=>reload(x=>x+1),[]);
 useEffect(()=>{if(!enabled||!url)return;let dead=false,ctl=new AbortController();
 async function read(){try{const d=await api(url,{signal:ctl.signal,actorId});if(!dead){set(d);setError('')}}catch(e){if(!dead)setError(e.message)}}
 const stop=startCommunityPoll(read,ms);return()=>{dead=true;stop();ctl.abort()}},[url,ms,enabled,tick,actorId]);
 return {value,error,refresh,set,markStale:setError};
}
function Status({room,error}){return <span className={'odc-status '+(error?'offline':room?.phase||'offline')}><i/>{error?'同步暂停':!room?'连接中':room.phase==='cooldown'?'局间休息':room.phase==='playing'?'对局中':'等待入座'}</span>}
const phaseName={waiting:'匹配候场',deal:'发牌',bid:'叫地主',rob:'抢地主',double:'选择加倍',play:'出牌',settling:'本局结束',done:'局间休息'};
const roleName=v=>({landlord:'地主',farmer:'农民',地主:'地主',农民:'农民'})[v]||'';
function Cards({values=[],back=false,className='',label}){const speech=publicCardGroup(label,values,back);return <div className={className} role={speech?'img':undefined} aria-label={speech} aria-hidden={speech?undefined:true}>{values.map((c,i)=><CardArt key={String(c)+'_'+i} {...(!back?card(c):{})} back={back}/>)}</div>}
function Pill({p,active,self,role,stage,roundMult}){const user=React.useContext(SiteUser);return <div className={'odc-pill '+(active?'odc-turn':'')}><PlayerIcon player={p} user={user} size={32}/><div><b>{seatName(p,user)}</b>{p?.mine&&p.tokens!=null?<small className="odc-person-usage" title={'今日 API 用量：'+fmt(p.tokens)+' Token'} aria-label={'今日 API 用量：'+fmt(p.tokens)+' Token'}><span className="odc-usage-today">今日</span>用量 {compact(p.tokens)}</small>:<small>{p?.bot?'系统补位':p?'牌桌玩家':'等待玩家'}</small>}{p&&<small className="odc-role">{role?roleName(p.role)+' · ':''}{self?('本局 ×'+(roundMult||1)+(p.mult>1?' · 个人加倍 ×'+p.mult:'')):stage==='waiting'?'已入座':(p.count??0)+' 张'}{p.auto?' · 托管':''}</small>}</div></div>}
function lineText(v){return ({'不出':'过',pass:'过',no_rob:'不抢',rob:'抢地主',call:'叫地主',decline:'不叫',double0:'不加倍',double2:'加倍',double4:'超级加倍'})[v]||v||''}
function Slot({p,active,seconds,role,stage,right}){const name=seatName(p,React.useContext(SiteUser));return <div className={'odc-slot '+(right?'right':'')}>{p?.revealed&&p?.public_hand?.length>0&&<Cards className="odc-mini" label={name+'的明牌'} values={p.public_hand}/>}<Pill p={p} role={role} active={active} stage={stage}/><div className="odc-line">{p?.played?.length>0?<Cards className="odc-playcards" label={name+'的出牌'} values={p.played}/>:<span className={'odc-utter '+(['不出','过','pass','no_rob','decline','不出','不抢','不叫'].includes(p?.label)?'muted':'')}>{lineText(p?.label)}</span>}{active&&<span className={'odc-delay '+(seconds<=3?'urgent':'')}>{seconds}s</span>}</div></div>}
function Table({id,close,onUpdate,onMini,wake,visible}){
 const user=React.useContext(SiteUser);
 const [mini,minimize]=useState(false),[hint,showHint]=useState(''),[busy,wait]=useState(false),[sel,choose]=useState([]),[note,say]=useState(''),[confirm,confirmLeave]=useState(false),[hiddenEnd,hideEnd]=useState(null),[flash,setFlash]=useState('');
 useEffect(()=>{minimize(false)},[wake]);
 useEffect(()=>{if(!visible)minimize(true)},[visible]);useEffect(()=>{onMini(mini)},[mini,onMini]);
 const feed=useFeed('/api/community/rooms/'+encodeURIComponent(id),1000,!busy,user?.id),r=feed.value,locks=useRef(false),drag=useRef(null),lastBomb=useRef(null),mounted=useRef(true);
 useEffect(()=>{mounted.current=true;const end=()=>{drag.current=null};window.addEventListener('pointerup',end);window.addEventListener('pointercancel',end);window.addEventListener('blur',end);return()=>{mounted.current=false;window.removeEventListener('pointerup',end);window.removeEventListener('pointercancel',end);window.removeEventListener('blur',end)}},[]);
 const clock=useCommunityClock(r?.now,!!r,250);
 useEffect(()=>{if(!note)return;const t=setTimeout(()=>say(''),2600);return()=>clearTimeout(t)},[note]);
 const seats=r?.players||[],me=seats.find(x=>x.mine),base=me?.seat??0,prev=seats.find(x=>x.seat===(base+1)%3),next=seats.find(x=>x.seat===(base+2)%3),stage=r?.stage||'waiting',showRole=['double','play','settling','done'].includes(stage),playing=r?.phase==='playing',queued=Number(r?.position)>0,member=!!r?.seated,cool=r?.phase==='cooldown',acts=r?.valid_actions||[],cards=(r?.hand||[]),picks=sel.filter(c=>cards.includes(c)),now=clock,seconds=Math.max(0,Math.ceil((r?.deadline||now)-now)),mine=r?.turn!=null&&r.turn===me?.seat,dealing=stage==='deal',free=r?.phase==='waiting',endID=r?.round_id??r?.cooldown_until;
 const finalKey=finalFrameKey(r,mini);
 const [frameReady,setFrameReady]=useState(null);
 useEffect(()=>{setFrameReady(null);return afterFinalFrame(finalKey,setFrameReady)},[finalKey]);
 useEffect(()=>{showHint('')},[r?.round_id,r?.turn,stage]);useEffect(()=>{if(stage==='waiting'||stage==='deal'){choose([]);confirmLeave(false);hideEnd(null)}},[stage]);
 // Only animate newly dealt cards; slide the existing, keyed cards into their
 // sorted positions. Snapshot polling must never replay a deal animation.
 const handNode=useRef(null),dealState=useRef(null),handKey=cards.join(',');
 React.useLayoutEffect(()=>{
   if(!dealing||mini||!handNode.current){dealState.current=null;return}
   const frame=measureDealtHand(handNode.current),old=dealState.current;
   dealState.current={round:r.round_id,frame};
   if(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)return;
   const playing=animateDealtHand(old?.round===r.round_id?old.frame:new Map(),frame);
   return ()=>playing.forEach(a=>a.cancel());
 },[dealing,mini,handKey,r?.round_id]);
 const showKitty=['play','settling','done'].includes(stage)&&r?.kitty?.length===3;
 const fingerprints=JSON.stringify(seats.map(p=>[p.seat,(p.played||[]).join(','),p.played_name||'']));
 useEffect(()=>{
   const rows=JSON.parse(fingerprints),old=lastBomb.current;lastBomb.current={round:r?.round_id,bySeat:new Map(rows.map(([seat,cards])=>[seat,cards]))};
   if(!old||old.round!==r?.round_id){setFlash('');return}
   const move=rows.find(([seat,cards])=>cards&&old.bySeat.get(seat)!==cards);
   if(!move)return;
   const name=move[2];setFlash(name&&!['单张','对子','三张','三条'].includes(name)?{name,key:move[1]}:'');
 },[fingerprints,r?.round_id]);
 useEffect(()=>{if(!flash)return;const t=setTimeout(()=>setFlash(''),1200);return()=>clearTimeout(t)},[flash]);
 async function act(action){if(!r||locks.current)return;locks.current=true;wait(true);say('');try{let body={action,version:r.version,round_id:r.round_id,stage:r.stage,deal_round:r.deal_round};if(action==='join'||action==='leave')body.membership_intent=membershipIntent(action,roomIntent(r));if(action==='play')body.cards=picks;const s=await api('/api/community/rooms/'+id+'/action',{method:'POST',body,actorId:user?.id});if(!mounted.current)return;feed.set(s);if(['leave','play','pass'].includes(action))choose([]);confirmLeave(false);onUpdate()}catch(e){if(mounted.current){if(e.uncertain)feed.markStale(e.message);say(e.status===409?'牌桌刚更新，请再操作一次。':e.message)}}finally{locks.current=false;if(mounted.current){wait(false);feed.refresh()}}}
 function select(c,enabled){choose(v=>enabled?[...new Set([...v,c])]:v.filter(x=>x!==c))}
 const canSelect=stage==='play'&&member,hand=cards;const fillRemain=r?.bot_fill_at?Math.max(0,Math.ceil(r.bot_fill_at-now)):null;let entry=queued?'退出队列':member?'取消匹配':(cool||playing||r?.occupied>=r?.capacity)?'加入候场队列':'立即匹配';
 return <>{mini&&<button type="button" className="odc-pip" onClick={()=>minimize(false)} aria-label="恢复斗地主窗口"><span>♠</span><div><b>斗地主</b><small>{feed.error?'同步中断':!r?'连接中':queued?'候场第 '+r.position+' 位':playing&&mine?'轮到你 · '+seconds+'s':phaseName[stage]||'连接中'}</small></div><i>↗</i></button>}<Modal open={!mini} zIndex={900} onCancel={close} title={<div className="odc-titlebar"><span>斗地主 · 游戏窗口</span><button type="button" className="odc-min" onClick={()=>minimize(true)} aria-label="最小化牌桌">最小化</button></div>} footer={null} width={820} centered className="odc-modal"><div className="odc-window"><div className="odc-stagehead"><Status room={r} error={feed.error}/><span>{r?(r.occupied+' / 3 席 · '+r.queued+' 人候场'):'连接中'}</span></div>
 <section className={'odc-stage '+(r&&!free?'odc-playing':'')} aria-label="斗地主牌桌">{(!r||free)&&<><Cover/><div className="odc-scrim"/></>}{!r?<div className="odc-mask" role="status">{feed.error?<><b>暂时连不上这桌</b><button onClick={feed.refresh}>重新连接</button></>:<><span className="odc-spinner"/><b>正在连接牌桌</b></>}</div>:<>
 <Cards label="底牌" className={'odc-kitty '+(showKitty?'reveal':'')} values={showKitty?r.kitty:[0,1,2]} back={!showKitty}/>
 <div className="odc-opponents"><Slot p={prev} active={!!prev&&playing&&stage!=='double'&&r.turn===prev.seat} seconds={seconds} role={showRole} stage={stage}/><Slot p={next} right active={!!next&&playing&&stage!=='double'&&r.turn===next.seat} seconds={seconds} role={showRole} stage={stage}/></div>
 <div className="odc-middle">{free?<><b>{member?'正在匹配':'等你入座'} · {r.occupied}/3</b><small>{fillRemain===null?(r.bot_enabled===false?'仅真人匹配，坐满即开局':'先到先入座，坐满即开局'):('已匹配 '+Math.max(0,Math.floor(now-(r.matched_at||now)))+'s · '+fillRemain+' 秒后系统补位')}</small></>:cool?<><b>本局已结束</b><small>下一局开放 · {Math.max(0,Math.ceil(r.cooldown_until-now))}s</small></>:<><b>总倍率 ×{r.multiplier??1}</b><small>{phaseName[stage]||'进行中'}{dealing?' · 第 '+r.deal_round+' 轮':''}</small></>}{flash&&<b key={flash.key} className={'odc-stamp '+(flash.name==='王炸'?'rocket':flash.name==='炸弹'?'bomb':'')}>{flash.name}</b>}</div>
 {!member&&seats.some(x=>x.seat===base)&&<Slot p={seats.find(x=>x.seat===base)} role={showRole} stage={stage} seconds={seconds} active={playing&&r.turn===base}/>}
 {member&&<>{hint&&mine&&stage==='play'&&<div className="odc-hint" role="status">{hint}</div>}{me?.played?.length>0?<Cards className="odc-playcards odc-ownplay" label="我的出牌" values={me.played}/>:me?.label?<div className="odc-ownplay">{lineText(me.label)}</div>:null}
 <div className="odc-actions">{mine&&stage==='play'&&Array.isArray(r.hint_cards)&&<button type="button" className="odc-secondary" disabled={busy||!!feed.error} onClick={()=>{choose(r.hint_cards);showHint(r.hint_cards.length?'已选可出的牌，确认后再出。':'没有能压过上一手的牌。')}}>提示</button>}{acts.filter(a=>labels[a]&&!['join','leave','auto_on','auto_off'].includes(a)).map(a=><button key={a} className={['double4','reveal'].includes(a)?'odc-gold':['double2','call','rob','play'].includes(a)?'odc-primary':'odc-secondary'} disabled={busy||!!feed.error||(a==='play'&&!picks.length)} onClick={()=>act(a)}>{a==='reveal'?'明牌 ×'+(dealing?Math.max(2,5-r.deal_round):2):labels[a]}</button>)}{stage==='play'&&!mine&&<small>等待对手出牌 · 可先选牌</small>}{!!r.deadline&&(mine||stage==='double')&&playing&&<span className={'odc-delay '+(seconds<=3?'urgent':'')}>{seconds}s</span>}</div>
 <div className="odc-me"><div className="odc-own-nameplate">{me?.revealed&&!!me?.public_hand?.length&&<Cards className="odc-mini odc-own-mini" values={me.public_hand}/>}<Pill p={me} active={mine&&playing} self roundMult={r.multiplier} role={showRole} stage={stage}/></div><div ref={handNode} className={'odc-hand '+(dealing?'dealing':'')} aria-label="我的手牌" onPointerMove={e=>{if(!canSelect)return;const mode=handDragState(drag.current,e);if(mode==='end')drag.current=null;if(mode!=='sweep')return;const el=document.elementFromPoint(e.clientX,e.clientY)?.closest('[data-card]');if(!el||!e.currentTarget.contains(el))return;const c=Number(el.dataset.card);const from=hand.indexOf(drag.current.last),to=hand.indexOf(c);if(from<0||to<0)return;const group=hand.slice(Math.min(from,to),Math.max(from,to)+1);const enabled=drag.current.enabled;choose(v=>enabled?[...new Set([...v,...group])]:v.filter(x=>!group.includes(x)));drag.current.last=c}}>{hand.map((c,i)=><button data-card={c} key={c} style={{'--odc-i':i%6}} aria-label={cardSpeech(c)} aria-pressed={picks.includes(c)} aria-disabled={!canSelect} onPointerDown={e=>{if(!canSelect||e.button!==0)return;if(e.pointerType==='touch')return;e.preventDefault();const enabled=!picks.includes(c);drag.current={last:c,enabled,pointerId:e.pointerId};select(c,enabled)}} onPointerUp={e=>{if(canSelect&&e.pointerType==='touch')select(c,!picks.includes(c))}} onClick={e=>{if(canSelect&&e.detail===0)select(c,!picks.includes(c))}}><CardArt {...card(c)}/></button>)}</div></div></>}
 </>}</section>
 {feed.error&&r&&<div className="odc-warn" role="alert">同步中断，当前是上次牌局。<button onClick={feed.refresh}>重新连接</button></div>}
 {r&&<div className="odc-control"><div><small>我的位置</small><b>{queued?'排队第 '+r.position+' 位':member?'已入座':'旁观中'}</b></div><span className="odc-scoreline">仅记录本局分数，不影响 OD 币余额。</span><div className="odc-menu">{(!playing||!member)&&<button className={queued||member?'odc-secondary':'odc-primary'} disabled={busy||!!feed.error||!acts.includes(queued||member?'leave':'join')} onClick={()=>act(queued||member?'leave':'join')}>{entry}</button>}{acts.filter(a=>a.startsWith('auto_')).map(a=><button key={a} className="odc-secondary" disabled={busy||!!feed.error} onClick={()=>act(a)}>{labels[a]}</button>)}{playing&&member&&acts.includes('leave')&&<button className="odc-discreet" disabled={busy||!!feed.error} onClick={()=>confirm?act('leave'):confirmLeave(true)}>{confirm?'确认离开':'离开牌桌'}</button>}</div></div>}
 {note&&<div role="status" className="odc-note">{note}</div>}<details className="odc-rules"><summary>玩法与系统补位</summary><p>先叫地主，再抢地主，地主独自对抗两位农民。轮到你时出牌或选择不出；率先出完手牌的一方获胜。{r?.bot_enabled===false?'本桌仅限真人匹配。':'匹配超过 '+(r?.fill_seconds||15)+' 秒后，空位由标记为「系统」的玩家补齐。'}关闭窗口不等于离座。</p><p>底分为 15。每位农民单独与地主计分：公共倍率 × 地主个人加倍 × 该农民个人加倍。两位农民互不影响，局分不动 OD 币或 API 余额。</p></details>
 <Modal zIndex={950} open={!!(!mini&&r&&cool&&finalKey!=null&&frameReady===finalKey&&r.settlement?.some(p=>p.mine)&&hiddenEnd!==endID)} onCancel={()=>hideEnd(endID)} title="本局结算" footer={<button className="odc-primary" onClick={close}>返回大厅</button>}><div className="odc-end"><h3>{personalResult(r?.my_delta)}</h3><p>{r?.result} · 总倍率 ×{r?.multiplier??1}</p></div><ol className="odc-scores">{r?.settlement?.map(x=><li key={x.seat}><b>{seatName(x,user)}{x.mine?'（我）':''}</b><span>{x.delta>0?'+':''}{x.delta} 分</span></li>)}</ol></Modal>
 </div></Modal></>}
export default function CommunityPage({user,visible=true,onWindowOwner}){
 const [game,open]=useState(null),[mini,setMini]=useState(false),[wake,restore]=useState(0),[info,showInfo]=useState(false),[pending,setPending]=useState(''),[notice,say]=useState('');
 const opener=useRef(null),lock=useRef(false),mounted=useRef(true),feed=useFeed('/api/community/lobby',5000,visible&&(!game||mini)&&!pending,user?.id);
 useEffect(()=>{mounted.current=true;return()=>{mounted.current=false}},[]);
 useEffect(()=>{if(!notice)return;const t=setTimeout(()=>say(''),2600);return()=>clearTimeout(t)},[notice]);
 useEffect(()=>{if(!visible)showInfo(false)},[visible]);
 const view=(r,node)=>{opener.current=node;onWindowOwner?.(user.id);open(r.id);restore(n=>n+1)};
 async function action(r,desired,node){
   if(lock.current||feed.error)return;
   lock.current=true;setPending(r.id);say('');const url='/api/community/rooms/'+encodeURIComponent(r.id);
   try{
     const fresh=await api(url,{actorId:user.id});if(!mounted.current)return;
     const need=roomIntent(fresh);
     if(desired==='leave'&&(need!==roomIntent(r)||!['queued','matching'].includes(need))){say('牌桌状态已变化，请确认当前位置。');return}
     if(desired!=='leave'&&need!==desired){if(fresh.seated||fresh.position>0){view(fresh,node);return}say('牌桌状态刚刚变化，请按最新状态选择。');return}
     const verb=desired==='leave'?'leave':'join';
     if(!fresh.valid_actions?.includes(verb)){say('当前不能执行此操作，请刷新牌桌。');return}
     const out=await api(url+'/action',{method:'POST',actorId:user.id,body:{action:verb,membership_intent:membershipIntent(verb,need),version:fresh.version,round_id:fresh.round_id,stage:fresh.stage,deal_round:fresh.deal_round}});
     if(!mounted.current)return;
     if(verb==='leave')say('已退出匹配或候场。');
     else {if(out.position>0)say('已排到第 '+out.position+' 位。');view(out,node)}
   }catch(e){if(mounted.current){if(e.uncertain)feed.markStale(e.message);say(e.status===409?'座位发生变化，请重新确认。':e.message)}}
   finally{lock.current=false;if(mounted.current){setPending('');feed.refresh()}}
 }
 return <SiteUser.Provider value={user}>{visible&&<CommunityLobby data={feed.value} err={feed.error} user={user} retry={feed.refresh} busy={pending} act={action} view={view} notice={notice} rules={()=>showInfo(true)}/>}
 <Modal title="斗地主玩法" open={visible&&info} onCancel={()=>showInfo(false)} footer={null} className="odc-community-rules"><p><b>入座与等待</b>　先到先入座，满桌可排队。每局结束后休息 20 秒，再按队列开放下一局。系统补位会明确标记，不算作真人。</p><p><b>对局</b>　一位地主对两位农民，先出完牌的一方获胜。关闭窗口不等于离座；暂离可在牌桌开启托管。</p><p><b>计分</b>　按本局倍率记分，不使用账户 OD 币。</p></Modal>
 {game&&<Table key={game} id={game} onMini={setMini} wake={wake} visible={visible} close={()=>{onWindowOwner?.(null);open(null);setMini(false);feed.refresh();requestAnimationFrame(()=>(opener.current?.isConnected?opener.current:document.querySelector('main h1[tabindex="-1"]'))?.focus())}} onUpdate={feed.refresh}/>}</SiteUser.Provider>
}
