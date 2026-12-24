import AccountBatch from './AccountBatch'
import React,{useEffect,useState} from 'react'
import {App,Card,Space,Button,Select,Input,InputNumber,Modal,Table,Switch,Tag,Flex,Avatar,Skeleton,Checkbox} from 'antd'
import {CloudUploadOutlined,TeamOutlined} from '@ant-design/icons'
import {api} from './api'
import LoadingIcon from './LoadingIcon'

const url='/api/hosting'
const groupOptions=c=>c.choices.map(g=>({value:g.id,label:g.name}))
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
    <Select mode="multiple" placeholder="暂不开放" value={c.apps} options={apps.map(a=>({label:a.name||a.short,value:a.id}))} onChange={apps=>set({apps})}/>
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
export default function Hosting({manage,settings,catalogs,apps,accounts,add,openAccount,refresh,run}){
  const [batch,setBatch]=useState(false)
  const [origin,O]=useState(),[group,H]=useState()
  const [c,,message]=usePolicy()
  const [percent,setPercent]=useState(100),[total,setTotal]=useState(0)
  const {modal}=App.useApp()
  const [d,set]=useState(),[page,P]=useState(1),[ids,I]=useState([]),[q,Q]=useState(''),[status,S]=useState(),[app,A]=useState(),[gid,G]=useState(),[limit,L]=useState(),[upload,U]=useState(false),[agree,B]=useState(false),[runs,R]=useState()
  const load=()=>api(url+'?manage='+manage+'&page='+page).then(set).catch(e=>message.error(e.message))
  const revision=accounts.map(a=>a.id+':'+a.name+':'+a.pending).join(',')
  useEffect(()=>{let current=true;api(url+'?manage='+manage+'&page='+page).then(res=>{if(current)set(res)}).catch(e=>message.error(e.message));return()=>{current=false}},[page,manage,revision])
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
  const rows=d.accounts.filter(r=>(!origin||origin===(r.shared?'托管':'自营'))&&(!group||r.groups?.includes(group))&&(!status||state(r)===status)&&(!app||r.app===app)&&[r.username,r.name,r.requested_name,...(r.groups||[]),String(r.aid),r.shared?'托管':'自营'].some(x=>x?.toLowerCase().includes(q.trim().toLowerCase())))
  const columns=[
    col('账户','name',(v,r)=><Space><LoadingIcon size={24} src={apps.find(a=>a.id===r.app)?.icon} fallback={r.app}/><span>{v}<br/><small>{r.app} · #{r.aid}</small></span></Space>),
    ...(manage?[{title:'所有者',width:142,render:(_,r)=>pair(who(r),r.shared?'用户托管 · '+r.percent+'%':'平台自营')}]:[]),
    ...(manage?[{title:'代理节点',width:150,render:(_,r)=>accounts.find(a=>a.id===r.aid)?.proxy_route||'—'}]:[]),
    {title:'所属分组',width:175,render:(_,r)=>r.pending_by?'申请 · '+(r.requested_name||'待分配'):r.groups?.length?r.groups.map(g=><Tag key={g} style={{marginBlock:2,whiteSpace:'normal'}}>{g}</Tag>):'—'},
    {title:'调度状态',width:114,render:(_,r)=><Tag color={r.pending_by?'orange':r.suspended?'red':state(r)==='已启用'?'green':'default'}>{state(r)}</Tag>},
    {title:'最近对话测试',width:135,render:(_,r)=>r.test?pair(<span style={{color:r.test.status==='failed'?'#cc3c49':'#078761'}}>{r.test.status==='failed'?'失败':['success','already'].includes(r.test.status)?'成功':r.test.status}</span>,r.test.created_at.slice(5,16)):'—'},
    {title:'今日调用',width:125,sorter:(a,b)=>a.calls-b.calls,render:(_,r)=>pair(r.calls+' 次',compact(r.tokens)+' Token')},
    {title:'缓存读取',width:114,sorter:(a,b)=>a.cached-b.cached,render:(_,r)=>compact(r.cached)},
    ...(admin?[{title:'今日收入 · OD',width:150,sorter:(a,b)=>a.revenue-b.revenue,render:(_,r)=>pair(amount(r.revenue),r.shared?'手续费 '+amount(r.commission):'自营流水')}]:[col('共享上限','percent',v=>v+'%'),col('累计收益','earned',amount)]),
    {title:'操作',fixed:'right',width:245,render:(_,r)=>{
      const a=accounts.find(a=>a.id===r.aid),one=[r.aid],paused=admin?r.stopped:r.paused
      return <Space size={2}>
        {admin&&a&&<><Button size="small" type="link" onClick={()=>openAccount(a,'overview')}>管理</Button><Button size="small" type="link" onClick={()=>openAccount(a,'test')}>测试</Button></>}
        {!admin&&<><Button size="small" type="link" onClick={()=>L(r)}>限额</Button><Button size="small" type="link" onClick={()=>api(url+'/'+r.aid+'/runs').then(R).catch(e=>message.error(e.message))}>自检</Button></>}
        {admin&&r.pending_by?<Button size="small" type="link" onClick={()=>act('approve',one)}>通过</Button>:<Button size="small" type="link" onClick={()=>act(paused?'resume':'pause',one)}>{paused?'恢复':'暂停'}</Button>}
        <Button danger type="link" size="small" onClick={()=>confirm(admin?r.pending_by?'驳回':'删除':'撤回',admin?r.pending_by?'reject':'delete':'withdraw',one)}>{admin?r.pending_by?'驳回':'删除':'撤回'}</Button>
      </Space>
    }}
  ]
  return <Flex vertical gap={16}>
    <Card title={manage?'全部账户 · '+d.accounts.length:'我的账户 · '+d.accounts.length+(!admin&&c.limit?' / '+c.limit:'')} extra={<Button type="primary" disabled={!admin&&(!c.apps.length||!!c.limit&&d.accounts.length>=c.limit)} onClick={()=>admin?add():U(true)}>{admin?'添加账户':'提交托管'}</Button>}>
      <Space wrap style={{marginBottom:14}}>
        <Input.Search allowClear placeholder="名称、编号、所有者、来源" onChange={e=>{I([]);Q(e.target.value)}}/>
        <Select allowClear placeholder="全部应用" style={{width:150}} options={options([...new Set(d.accounts.map(r=>r.app))])} onChange={v=>{I([]);A(v)}}/>
        <Select allowClear placeholder="全部状态" style={{width:128}} options={options(['待审核','已启用','未分配','管理停用','已暂停','探测恢复中'])} onChange={v=>{I([]);S(v)}}/>
        <Select allowClear placeholder="全部分组" style={{width:158}} options={options([...new Set(d.accounts.flatMap(a=>a.groups||[]))])} onChange={v=>{I([]);H(v)}}/>
        {manage&&<Select allowClear placeholder="全部来源" style={{width:120}} options={options(['自营','托管'])} onChange={v=>{I([]);O(v)}}/>}
        <Button onClick={()=>{load();refresh(true)}}>刷新</Button>
        {!admin&&<>允许调用自己的账户 <Switch checked={d.own} onChange={allowed=>act('own',[],{allowed})}/> 自用也收取 {c.fee}% 手续费</>}
      </Space>
      {manage&&ids.length>0&&<div style={{marginBottom:12}}><Space wrap>
        已选 {ids.length}
        <Button type="primary" onClick={()=>setBatch(true)}>批量修改</Button>
        {Object.entries({approve:'通过',reject:'驳回',pause:'停用',resume:'恢复',delete:'删除'}).map(([k,v])=><Button key={k} onClick={()=>confirm(v,k)}>{v}</Button>)}
        <Button onClick={async()=>{for(const a of accounts.filter(a=>ids.includes(a.id)))await run(a,'test',{auto:true})}}>批量测试</Button>
      </Space></div>}
      {batch&&manage&&<AccountBatch {...{ids,accounts,settings,catalogs}} config={c} onClose={()=>setBatch(false)} onDone={()=>{setBatch(false);I([]);load();refresh(true)}}/>}
      <Table size="small" scroll={{x:manage?1570:1270}} rowSelection={manage?{selectedRowKeys:ids,onChange:I}:undefined} rowKey="aid" columns={columns} dataSource={rows}/>
      {!manage&&d.decisions.map((r,i)=><div key={i}>{r.created_at} · {r.name} · {r.reason}</div>)}
    </Card>
    {!manage&&<Card title="使用记录" extra={<b>{admin?'累计调用收入':'累计收益'} {amount(d.total)} OD 币</b>}>
      <Table size="small" scroll={{x:1100}} rowKey="log_id" dataSource={d.logs} pagination={{pageSize:25,current:page,total:d.count,onChange:P,showSizeChanger:false}}
        columns={[col('时间','created_at'),col('调用用户','username',(_,r)=>who(r)),col('账户','account_name',(v,r)=>v||'#'+r.aid),col('分组','group_name'),
        col('模型','model',(v,r)=><><b>{v}</b>{r.native_model&&r.native_model!==v&&<div>↳ {r.native_model}</div>}</>),
        col('输入 / 输出','prompt_tokens',(v,r)=>v+' / '+r.completion_tokens),col('缓存读取','cache_read_tokens'),col('耗时','latency_ms',v=>v+' ms'),col('状态','status_code'),
        admin?{title:'扣费（OD 币）',width:165,render:(_,r)=>pair(amount(r.charge),r.profit==null?'毛利未核实':'毛利 '+amount(r.profit))}:{title:'收益（OD 币）',width:225,render:(_,r)=><><strong style={{color:'#078761'}}>{amount(r.income)}</strong><div>原扣费 {amount(r.charge)} · 手续费 {amount(r.commission)}</div></>}]}/>
    </Card>}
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
