import {Dropdown} from 'antd'
import {GroupIcon} from './GroupIcon'
import OwnerCards,{recordColumns} from './OwnerCards'
const OwnerDetail=React.lazy(()=>import('./AccountDetail'))
import AccountBatch from './AccountBatch'
import React,{useEffect,useState} from 'react'
import {App,Card,Space,Button,Select,Input,InputNumber,Modal,Table,Switch,Tag,Flex,Avatar,Skeleton,Checkbox} from 'antd'
import {CloudUploadOutlined,TeamOutlined} from '@ant-design/icons'
import {api} from './api'
import LoadingIcon from './LoadingIcon'

const url='/api/hosting'
const groupOptions=c=>c.choices.map(g=>({value:g.id,label:<Space><GroupIcon apps={g.apps||[]} size={21}/>{g.name}</Space>}))
const appOption=a=>({value:a.id,keywords:[a.name,a.short,a.id].join(' '),label:<Space><LoadingIcon src={a.icon} size={18} fallback={a.short}/>{a.short||a.name}</Space>})
const who=r=><Space><LoadingIcon size={22} src={r.avatar} fallback={r.username||'—'}/>{r.username}</Space>
const col=(title,dataIndex,render)=>({title,dataIndex,render,ellipsis:true})
const amount=v=>Number(Number(v||0).toFixed(8))
const options=values=>values.map(value=>({value,label:value}))
function usePolicy(){
  const [c,set]=useState()
  const {message}=App.useApp()
  useEffect(()=>{api(url+'/policy').then(set).catch(e=>message.error(e.message))},[])
  return [c,v=>set(old=>({...old,...v})),message]
}
export function Policy({apps}){
  const [c,set,message]=usePolicy()
  if(!c)return <Skeleton active/>
  return <Flex vertical gap={14} style={{maxWidth:640}}>
    <strong>账户托管</strong>
    允许上传的应用
    <Select mode="multiple" placeholder="暂不开放" value={c.apps} options={apps.map(appOption)} onChange={apps=>set({apps})}/>
    可申请的分组
    <Select mode="multiple" placeholder="由超管分配" value={c.groups} options={groupOptions(c)} onChange={groups=>set({groups})}/>
    <Space wrap>手续费 <InputNumber min={0} max={100} suffix="%" value={c.fee} onChange={fee=>set({fee})}/>
    每人上限 <InputNumber min={0} precision={0} value={c.limit} onChange={limit=>set({limit})}/> 0 不限，含待审核</Space>
    <div><Button type="primary" onClick={()=>api(url+'/policy',{method:'PUT',body:c}).then(()=>message.success('托管设置已保存')).catch(e=>message.error(e.message))}>保存托管设置</Button></div>
  </Flex>
}
export function Invite({uid,go}){
  const [c]=usePolicy()
  const key='hosting-invite-'+uid
  const [open,set]=useState(()=>Number(localStorage.getItem(key)||0)<Date.now())
  if(!open||!c?.apps.length)return null
  function close(){localStorage.setItem(key,String(Date.now()+86400000));set(false)}
  return <Modal open centered width={420} footer={null} onCancel={close}>
    <div style={{background:'radial-gradient(ellipse at top,#e0ebff,transparent 75%)',textAlign:'center',padding:'32px 12px 12px'}}>
      <Avatar size={56} style={{background:'#355ce6'}} icon={<CloudUploadOutlined/>}/>
      <h2>让闲置额度变成 OD 币</h2>
      <p>托管账户通过审核后，每收到 100 OD 币调用费，<br/>你可获得 <b>{amount(100-c.fee)} OD 币</b>，平台收取 {c.fee}%。</p>
      <Button type="primary" onClick={()=>{close();go('hosting')}}>查看我的托管</Button>
      <Button type="text" onClick={()=>{close();localStorage.setItem(key,'9999999999999')}}>不再提醒</Button>
    </div>
  </Modal>
}
const state=r=>r.pending_by?'待审核':r.stopped?'管理停用':r.paused?'已暂停':r.suspended?'探测恢复中':!r.groups?.some(g=>!g.endsWith('（停用）'))?'未分配':'已启用'
export default function Hosting({load:loadModels,today,setSubset,manage,settings,catalogs,apps,accounts,add,openAccount,refresh,run}){
  const [batch,setBatch]=useState(false)
  const [origin,O]=useState(),[group,H]=useState()
  const [c,,message]=usePolicy()
  const [percent,setPercent]=useState(100),[total,setTotal]=useState(0)
  const {modal}=App.useApp()
  const [d,set]=useState(),[page,P]=useState(1),[ids,I]=useState([]),[q,Q]=useState(''),[status,S]=useState(),[app,A]=useState(),[gid,G]=useState(),[limit,L]=useState(),[upload,U]=useState(false),[agree,B]=useState(false),[runs,R]=useState()
  const [aid,D]=useState(0)
  const selectAccount=id=>{P(1);D(id===aid?0:id)}
  const [focus,F]=useState(null)
  const path=url+'?'+new URLSearchParams({manage,page,account:aid,...(manage?{q,app:app||'',group:group||'',origin:origin||'',status:status||''}:{})})
  const accept=res=>{set(res);if(manage)setSubset(res.accounts.map(r=>r.aid).join(','))}
  const load=()=>api(path).then(accept).catch(e=>message.error(e.message))
  const revision=accounts.map(a=>a.id+':'+a.name+':'+a.pending).join(',')
  useEffect(()=>{let current=true;const timer=setTimeout(()=>api(path).then(res=>{if(current)accept(res)}).catch(e=>message.error(e.message)),q?240:0);return()=>{current=false;clearTimeout(timer)}},[path,revision])
  useEffect(()=>{if(manage)P(1)},[q,app,status,group,origin])
  if(!c||!d)return <Skeleton active/>
  const act=async(action,list=ids,params={})=>{
    try{
      await api(url+'/action',{method:'POST',body:{...params,action,ids:list,gid}})
      I([]);L(null);message.success('已更新');await load();refresh(true)
    }catch(e){message.error(e.message)}
  }
  const confirm=(title,action,list=ids)=>modal.confirm({title:title+' '+list.length+' 个账户？',okText:title,cancelText:'取消',onOk:()=>act(action,list)})
  const admin=d.admin
  const compact=n=>Intl.NumberFormat('en',{notation:'compact',maximumFractionDigits:2}).format(n||0)
  const pair=(v,s)=><div>{v}<div style={{fontSize:11,color:'#697995',marginTop:3}}>{s}</div></div>
  const rows=manage?d.accounts:d.accounts.filter(r=>(!origin||origin===(r.shared?'托管':'自营'))&&(!group||r.groups?.includes(group))&&(!status||state(r)===status)&&(!app||r.app===app)&&[r.username,r.name,r.requested_name,...(r.groups||[]),String(r.aid),r.shared?'托管':'自营'].some(x=>x?.toLowerCase().includes(q.trim().toLowerCase())))
  const actions=r=>{
      const a=accounts.find(a=>a.id===r.aid),one=[r.aid],paused=admin?r.stopped:r.paused
      return <Space size={2}>
        {admin&&a&&<><Button size="small" type="link" onClick={()=>openAccount(a,'overview')}>管理</Button><Button size="small" type="link" onClick={()=>openAccount(a,'test')}>测试</Button></>}
        {!admin&&<><Button size="small" type="link" onClick={()=>L(r)}>限额</Button><Button size="small" type="link" onClick={()=>api(url+'/'+r.aid+'/runs').then(R).catch(e=>message.error(e.message))}>自检</Button></>}
        {admin&&r.pending_by?<Button size="small" type="link" onClick={()=>act('approve',one)}>通过</Button>:<Button size="small" type="link" onClick={()=>act(paused?'resume':'pause',one)}>{paused?'恢复':'暂停'}</Button>}
        <Button danger type="link" size="small" onClick={()=>confirm(admin?r.pending_by?'驳回':'删除':'撤回',admin?r.pending_by?'reject':'delete':'withdraw',one)}>{admin?r.pending_by?'驳回':'删除':'撤回'}</Button>
      </Space>
    }
  return <Flex vertical gap={12} className="oc-page">
    <Card size="small" className={manage?"oc-admin":"oc-top"} title={manage?'账户 · '+d.totalRows:'我的账户 · '+d.accounts.length+(!admin&&c.limit?' / '+c.limit:'')} extra={<Button type="primary" disabled={!admin&&(!c.apps.length||!!c.limit&&d.accounts.length>=c.limit)} onClick={()=>admin?add():U(true)}>{admin?'添加账户':'提交托管'}</Button>}>
      <Space wrap size={6} className="oc-filters">
        <Input.Search allowClear placeholder="名称、编号、所有者、来源" onChange={e=>{I([]);Q(e.target.value)}}/>
        <Select allowClear placeholder="全部应用" style={{width:150}} showSearch optionFilterProp="keywords" options={apps.filter(a=>manage||d.accounts.some(r=>r.app===a.id)).map(appOption)} onChange={v=>{I([]);A(v)}}/>
        <Select allowClear placeholder="全部状态" style={{width:128}} options={options(['待审核','已启用','未分配','管理停用','已暂停','探测恢复中'])} onChange={v=>{I([]);S(v)}}/>
        <Select allowClear placeholder="全部分组" style={{width:158}} showSearch optionFilterProp="value" popupMatchSelectWidth={230} options={(manage?[...c.choices,...(c.disabled||[])]:[...new Set(d.accounts.flatMap(a=>a.groups||[]))].map(name=>({name,apps:d.accounts.find(r=>r.badges?.[name])?.badges[name].apps}))).map(g=>({value:g.name,label:<Space><GroupIcon apps={g.apps||[]} size={21}/>{g.name}</Space>}))} onChange={v=>{I([]);H(v)}}/>
        {manage&&<Select allowClear placeholder="全部来源" style={{width:120}} options={options(['自营','托管'])} onChange={v=>{I([]);O(v)}}/>}
        <Button onClick={()=>{load();refresh(true)}}>刷新</Button>
        {!admin&&<>允许调用自己的账户 <Switch checked={d.own} onChange={allowed=>act('own',[],{allowed})}/> 自用也收取 {c.fee}% 手续费</>}
        {manage&&<Dropdown disabled={!ids.length} trigger={['click']} menu={{items:Object.entries({edit:'批量修改',test:'批量测试',approve:'通过',reject:'驳回',pause:'停用',resume:'恢复',delete:'删除'}).map(([key,label])=>({key,label,danger:key==='delete',onClick:async()=>{
          if(key==='edit')setBatch(true)
          else if(key==='test'){for(const a of accounts.filter(a=>ids.includes(a.id)))await run(a,'test',{auto:true})}
          else confirm(label,key)
        }}))}}><Button type="primary">批量操作 ({ids.length}) ▾</Button></Dropdown>}
      </Space>
      {batch&&manage&&<AccountBatch {...{ids,accounts,settings,catalogs}} config={c} onClose={()=>setBatch(false)} onDone={()=>{setBatch(false);I([]);load();refresh(true)}}/>}
      <OwnerCards {...{load:loadModels,today,openAccount,catalogs,settings,rows,accounts,apps,admin,manage,ids,I,state,actions,amount,who,aid,selectAccount,compact,page,P,totalRows:d.totalRows,open:r=>{P(1);D(r.aid);const a=accounts.find(a=>a.id===r.aid);if(admin&&a)openAccount(a,'overview');else F(r)}}}/>
      {!manage&&d.decisions.map((r,i)=><div key={i}>{r.created_at} · {r.name} · {r.reason}</div>)}
    </Card>
    {!manage&&<Card size="small" title={<Space>使用记录{aid>0&&<Tag closable color="blue" onClose={()=>selectAccount(0)}>{d.accounts.find(a=>a.aid===aid)?.name||'#'+aid}</Tag>}</Space>} extra={<b>{admin?'累计扣费':'累计收益'} {amount(d.total)} OD 币</b>}>
      <Table size="small" className="usage-table" scroll={{x:1500,y:'max(240px,calc(100dvh - 478px))'}} rowKey="log_id" dataSource={d.logs} pagination={{pageSize:25,current:page,total:d.count,onChange:P,showSizeChanger:false}} columns={recordColumns(who,admin,amount,pair)}/>
    </Card>}
    {focus&&<OwnerDetail key={focus.aid} account={{profile:{},rules:{},...accounts.find(a=>a.id===focus.aid),id:focus.aid,name:focus.name,app:focus.app}}
      app={apps.find(a=>a.id===focus.app)||{id:focus.app,short:focus.app}} settings={settings} catalog={catalogs[focus.aid]}
      onReload={()=>refresh(true)} onClose={()=>F(null)} canUpdate={false} canExecute={false} canDelete={false}
      ownerActions={<div onClick={e=>{if(e.target.closest('button'))F(null)}}>{actions(focus)}</div>}/>}
    <Modal title="提交托管" open={upload} onCancel={()=>U(false)} okText="选择应用" okButtonProps={{disabled:!agree||percent==null}} onOk={()=>{U(false);B(false);add({apps:c.apps,gid,percent,total})}}>
      <Select style={{width:'100%',marginBlock:16}} allowClear placeholder="申请分组（可由管理员分配）" options={groupOptions(c)} onChange={G}/>
      <Flex vertical gap={12} style={{marginBottom:16}}>
        <Flex align="center" justify="space-between">最多使用总额度<InputNumber suffix="%" min={0} max={100} precision={0} value={percent} onChange={setPercent}/></Flex>
        {percent<100&&<><Flex align="center" justify="space-between">余额或积分总额<InputNumber min={0} value={total} onChange={setTotal}/></Flex><small>订阅自动读取剩余额度。无法核实时暂停分配。单次请求可能跨过保护线。</small></>}
      </Flex>
      <Checkbox checked={agree} onChange={e=>B(e.target.checked)}>我有权共享该账户，授权平台审核、测试并向其他用户提供调用。调用会消耗上游额度，平台收取 {c.fee}% 手续费。</Checkbox>
    </Modal>
    <Modal title="共享限额" open={!!limit} onCancel={()=>L(null)} onOk={()=>act('limits',[limit.aid],limit)}>
      {limit&&[['percent','最多使用总额度 (%)'],['total','余额或积分总额（订阅窗口自动读取）'],['calls','每日调用上限'],['tokens','每日 Token 上限'],['images','每日生图上限']].map(([k,v])=><Flex justify="space-between" style={{marginBlock:12}} key={k}>{v}<InputNumber min={0} max={k==='percent'?100:undefined} value={limit[k]} onChange={x=>L({...limit,[k]:x})}/></Flex>)}
      每日上限为 0 表示不限。每次调度前检查，单次请求可能跨过限制。比例低于 100% 且额度无法核实时暂停分配。
    </Modal>
    <Modal title="自检记录" open={!!runs} footer={null} onCancel={()=>R(null)}><Table size="small" rowKey="id" dataSource={runs} columns={[col('时间','created_at'),col('任务','kind'),col('状态','status'),col('耗时','duration_ms')]}/></Modal>
  </Flex>
}
