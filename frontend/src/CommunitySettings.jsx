import React, {useEffect,useState} from 'react';
import {Alert,Button,Flex,Input,InputNumber,Spin,Switch,Typography} from 'antd';
import {communityRequest as api} from './communityRequest';

export default function CommunitySettings({actorId}){
  const [cfg,set]=useState(null),[baseline,setBaseline]=useState(null),[names,setNames]=useState(''),[conflict,setConflict]=useState(false),[error,fail]=useState(''),[status,note]=useState(''),[busy,lock]=useState(false),[reload,retry]=useState(0);
  useEffect(()=>{let alive=true;fail('');set(null);setBaseline(null);setConflict(false);note('');api('/api/community/settings',{actorId}).then(c=>{if(alive){set(c);setBaseline(c);setNames(c.names.join('，'));}}).catch(e=>{if(alive)fail(e.message)});return()=>{alive=false}},[reload,actorId]);
  const change=(k,v)=>{note('');set(c=>({...c,[k]:v}))};
  async function save(){if(busy||conflict||!baseline)return;lock(true);fail('');note('');try{const c=await api('/api/community/settings',{method:'PUT',actorId,body:{...cfg,expected:baseline,names:names.split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean)}});set(c);setBaseline(c);setNames(c.names.join('，'));note('游戏设置已保存');}catch(e){setConflict(e.status===409);fail(e.message)}finally{lock(false)}}
  return <Flex vertical gap={14}>
    <Typography.Title level={5}>斗地主 · 系统陪玩</Typography.Title>
    <Typography.Text type="secondary">仅用于缺席补位，不占真人排行榜。调整不会重新发牌或更改余额。</Typography.Text>
    {error&&<Alert type="error" message={error} action={(!cfg||conflict)&&<Button onClick={()=>retry(x=>x+1)}>{conflict?'放弃草稿并重新载入':'重试'}</Button>}/>}
    {status&&<Alert type="success" message={status}/>}
    {!cfg&&!error&&<Spin/>}
    {cfg&&<>
      <Flex gap={10} align="center"><Switch disabled={busy} aria-label="允许系统陪玩补位" checked={cfg.enabled} onChange={v=>change('enabled',v)}/>允许系统陪玩补位</Flex>
      {[['fill_seconds','真人匹配等待（秒）',5,60],['bot_min_ms','最短行动延迟（毫秒）',400,5000],['bot_max_ms','最长行动延迟（毫秒）',400,5000]].map(([k,label,min,max])=><Flex key={k} gap={10} align="center"><label htmlFor={'cc-'+k}>{label}</label><InputNumber disabled={busy} id={'cc-'+k} value={cfg[k]} min={min} max={max} precision={0} onChange={v=>change(k,v)}/></Flex>)}
      <label htmlFor="cc-names">陪玩昵称池（用逗号分开）</label><Input.TextArea disabled={busy} id="cc-names" rows={2} maxLength={416} value={names} onChange={e=>{setNames(e.target.value);note('')}}/>
      <div><Button type="primary" loading={busy} disabled={conflict} onClick={save}>保存游戏设置</Button></div>
    </>}
  </Flex>;
}
