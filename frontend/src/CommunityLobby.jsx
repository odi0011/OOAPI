import useCommunityClock from './useCommunityClock';
import React,{useEffect,useState} from 'react';
import './communityLobbyLayout.css';
import {Avatar, Skeleton} from 'antd';
import {UserOutlined, TeamOutlined, ClockCircleOutlined, RightOutlined, QuestionCircleOutlined, CalendarOutlined, EyeOutlined} from '@ant-design/icons';

import {matchingNote,rankDisplayName} from './communityLobbyCopy.mjs';
import { avatarSource } from './communityIdentity.mjs';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { formatMonthDay, formatNumber } from './formatters.mjs';
export function PlayerIcon({player,user,size=28}){const src=avatarSource(player,user);return <Avatar size={size} className={'hub-avatar'+(player?.bot?' system':'')} src={player?.bot?undefined:src} icon={player?.bot?<TeamOutlined aria-hidden/>:<UserOutlined aria-hidden/>} aria-hidden/>}
export function roomIntent(r){if(r.position>0)return 'queued';if(r.seated)return r.phase==='playing'?'play':'matching';return r.phase==='waiting'&&r.occupied<r.capacity?'join':'queue'}
function prettyDate(day){return formatMonthDay(day)}
function Ranking({data,err,user,retry}){
 const [expanded,more]=useState(false),rank=data?.ranking,failed=rank?.state==='unavailable',limit=rank?.limit||20,list=data?.leaders||[],max=Math.max(1,...list.map(x=>Number(x.tokens)||0)),me=list.find(x=>x.mine),rows=expanded?list:list.slice(0,8);
 return <section className="hub-rank" aria-label="今日 Token 排行"><div className="hub-heading"><h2>今日 API 用量榜 <small style={{fontSize:12,fontWeight:400}}>前 {limit} 名</small></h2>{data?.date&&<span className="hub-date"><CalendarOutlined aria-hidden/>{prettyDate(data.date)}</span>}</div>
 {err&&data&&!failed&&<div role="status" className="hub-warning">榜单未更新，显示上次同步的记录。</div>}
 <div className="hub-rankhead"><span>排名</span><span>用户</span><span>Token 用量</span></div>
 {!data&&!err?<div className="hub-skeleton" role="status" aria-label="正在加载今日榜单" aria-busy="true"><Skeleton active title={false} paragraph={{rows:3}}/></div>:(err&&!data||failed)?<div className="hub-empty" role="alert">榜单读取失败。<button onClick={retry} className="hub-link">重试</button></div>:!list.length?<div className="hub-empty"><strong>还没有今日记录</strong><span>有成功的 API 请求后，Token 用量会显示在这里。</span></div>:<ol className="hub-rows">{rows.map((p,i)=><li key={p.rank+'-'+i} className={p.mine?'hub-mine':''}><span className={'hub-no tier-'+Math.min(4,p.rank)}>{String(p.rank).padStart(2,'0')}</span><span className="hub-person">{p.mine?<PlayerIcon player={p} user={user}/>:<span aria-hidden className="hub-anon">匿</span>}<Tooltip title={rankDisplayName(p,user)}><span className="hub-personname">{rankDisplayName(p,user)}</span></Tooltip>{p.mine&&<small>我</small>}</span><span className="hub-usage"><b>{formatNumber(p.tokens)}</b><i><span style={{width:Math.max(1,Math.min(100,100*Number(p.tokens)/max))+'%'}}/></i></span></li>)}</ol>}
 {list.length>8&&<button className="hub-more" aria-expanded={expanded} onClick={()=>more(!expanded)}>{expanded?'收起榜单':'查看其余 '+(list.length-8)+' 人'} <RightOutlined aria-hidden rotate={expanded?-90:90}/></button>}
 <div className="hub-rankfoot">
 {data&&!failed&&<div>{me&&me.rank>rows.length?<span>我的排名 <b>#{me.rank}</b> · {formatNumber(me.tokens)} Token</span>:!me&&rank?.state==='ready'?<span>{rank.my_tokens==null?'我的用量暂不可用':rank.my_tokens>0?'我未进本次前 '+limit+' 名 · 今日 '+formatNumber(rank.my_tokens)+' Token':'我今日计入 0 Token'}</span>:null}</div>}
 <span>北京时间 00:00 起 · 成功请求的输入和输出 · 其他用户以化名展示</span></div></section>
}
function DeckIcon(){return <svg className="hub-deck" viewBox="0 0 52 54" aria-hidden><g transform="rotate(-12 20 29)"><rect x="5" y="8" width="31" height="40" rx="3" fill="#dbe4da" stroke="#8ba78f"/><rect x="8" y="11" width="25" height="34" rx="2" fill="none" stroke="#a7b9a5"/></g><g transform="rotate(7 32 26)"><rect x="18" y="4" width="29" height="42" rx="3" fill="#fffdf5" stroke="#9da99d"/><text x="21" y="15" fontSize="9" fontWeight="bold" fill="#345643">A</text><path d="M32.5 17c-1.3 4-7 7-7 11 0 3 3.8 4.5 6.1 2l-1.1 4h4l-1-4c2 2.4 6.1 1 6.1-2 0-4-5.9-7.7-7.1-11" fill="#42624c"/></g></svg>}
function StatusText({room:r,now}){const mode=roomIntent(r);if(mode==='queued')return <>你在候场队列第 <b>{r.position}</b> 位</>;if(mode==='play')return <>你正在这桌对局</>;if(mode==='matching')return <>你已入座，还差 <b>{Math.max(0,r.capacity-r.occupied)}</b> 人</>;if(r.phase==='cooldown')return <>局间休息，<b>{Math.max(0,Math.ceil(r.cooldown_until-now))}</b> 秒后开放</>;if(r.phase==='playing')return <>对局中，下一局可排队</>;if(r.occupied===0)return <>空桌，等你入座</>;return <>还差 <b>{Math.max(0,r.capacity-r.occupied)}</b> 人开局</>}
function RoomRow({r,now,busy,stale,act,view,rules}){const mode=roomIntent(r),active=['play','matching','queued'].includes(mode),action=active?'view':mode;const primary=({play:'返回牌桌',matching:'查看牌桌',queued:'查看牌桌',join:r.occupied?'入座':'开始匹配',queue:'排下一局'})[mode];
 const policy=matchingNote(r,now,stale);
 return <article className="hub-room"><div className="hub-room-title"><DeckIcon/><div><h3>{r.name||'斗地主'}</h3><span>经典三人<button className="hub-rule hub-rule-inline" onClick={rules}><QuestionCircleOutlined aria-hidden/> 玩法</button></span></div></div><div className="hub-roomline"><strong><span className={'hub-phase '+(stale?'stale':r.phase)}>{stale?'待同步':r.phase==='playing'?'进行中':r.phase==='cooldown'?'休息中':'待开局'}</span><span><StatusText room={r} now={now}/></span></strong><div className="hub-counts"><span><TeamOutlined aria-hidden/> {r.occupied}/{r.capacity} 席</span>{(r.queued>0||r.phase!=='waiting')&&<span><ClockCircleOutlined aria-hidden/> {r.queued} 人候场</span>}{r.robots>0&&<span>含 {r.robots} 位系统玩家</span>}{policy&&<span className="hub-match-policy">{policy}</span>}</div></div><div className="hub-room-actions"><button className="hub-primary" disabled={busy||stale} onClick={e=>action==='view'?view(r,e.currentTarget):act(r,action,e.currentTarget)}>{busy?'处理中…':primary} <RightOutlined aria-hidden/></button>{['queued','matching'].includes(mode)?<button className="hub-link" disabled={busy||stale} onClick={e=>act(r,'leave',e.currentTarget)}>{mode==='queued'?'退出队列':'取消匹配'}</button>:!active&&<button className="hub-watch" disabled={busy||stale} onClick={e=>view(r,e.currentTarget)}><EyeOutlined aria-hidden/>{r.phase==='playing'?'旁观':'看桌'}</button>}</div></article>}
export default function CommunityLobby({data,err,user,retry,busy,act,view,notice,rules}){
 const ticking=!err&&data?.rooms?.some(r=>r.phase==='cooldown'||(r.phase==='waiting'&&r.bot_fill_at>0));
 const clock=useCommunityClock(data?.now,!!ticking,500);
 const rooms=data?.rooms||[];
 return <div className="hub hub--dispatch"><div className="hub-surface"><section className="hub-games" aria-label="游戏大厅"><h2 className={'hub-games-label'+(rooms.length?' has-tables':'')}>游戏大厅</h2>
 {err&&<div className="hub-warning" role="alert">连接中断，{data?'当前是上次同步状态。':'未取到牌桌。'}<button className="hub-link" onClick={retry}>重连</button></div>}
 {!data&&!err?<div className="hub-skeleton" role="status" aria-label="正在加载游戏大厅" aria-busy="true"><Skeleton active title={false} paragraph={{rows:3}}/></div>:data&&!rooms.length?<div className="hub-empty"><strong>暂无开放牌桌</strong><span>稍后可刷新查看。</span></div>:rooms.map(r=><RoomRow key={r.id} r={r} now={clock} busy={!!busy} stale={!!err} act={act} view={view} rules={rules}/>)}
 {notice&&<div role="status" className="hub-notice">{notice}</div>}</section><Ranking data={data} err={err} user={user} retry={retry}/></div></div>
}
