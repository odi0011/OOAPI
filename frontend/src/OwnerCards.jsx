import {useRef,useState,useEffect} from 'react'
import {Select,Table,Button,Checkbox,Empty,Tag,Pagination,Space} from 'antd'
import {Image as ImageIcon,Activity,Layers,Database,ChevronLeft,ChevronRight} from 'lucide-react'
import {GroupFactor,GroupIcon,GroupAccessBadge} from './GroupIcon'
import LoadingIcon from './LoadingIcon'
import CacheRing from './CacheRing'
import {LogGroup,Tokens,Timing} from './UsageCells'
import {CheckinTag} from './Dashboard'
import {QuotaRing} from './StatusBars'
import {accountBalance} from './AccountFacts'
import {runState} from './shared'
import {ModelRow,ModelIcon} from './Models'
import {NativeModel} from './LogDetail'
import './owner-cards.css'

const compact=n=>Intl.NumberFormat('en',{notation:'compact',maximumFractionDigits:2}).format(n||0)
function Group({name,b={}}){
  return <span className="oc-group" data-access={b.visibility}>
    {!!b.apps?.length&&<GroupIcon apps={b.apps} size={21}/>}
    <span title={name}>{name}</span><GroupFactor value={b.factor}/><GroupAccessBadge visibility={b.visibility}/>
  </span>
}
function Balance({a,c,app}){
  if(!a)return null
  const [label,value]=accountBalance(a,app?.login_mode==='relay',c?.balance)
  const v=c?.balance?.values||{}
  return <div className="oc-quota">
    {(!v.windows?.length||label==='点数')&&<Tag bordered={false} color="cyan">{label} {value}</Tag>}
    {v.windows?.map((w,i)=><QuotaRing key={i} period={w}/>)}
    {Number.isInteger(v.image_gen_remaining)&&v.image_gen_remaining>=0&&<span className="quota-period image-quota" aria-label={`生图剩余${v.image_gen_remaining}次`}><ImageIcon size={14}/>{v.image_gen_remaining}次</span>}
  </div>
}
function wheel(e){
  const el=e.currentTarget
  if(e.ctrlKey)return
  const delta=Math.abs(e.deltaX)>Math.abs(e.deltaY)?e.deltaX:e.deltaY
  const max=el.scrollWidth-el.clientWidth
  const group=el.classList.contains('oc-groups')
  if(!delta||max<=0)return
  if(group&&!e.shiftKey&&!e.deltaX){
    const strip=el.closest('.oc-strip')
    if(strip&&strip.scrollWidth>strip.clientWidth)return
  }
  const target=Math.min(max,Math.max(0,el.scrollLeft+delta*(e.deltaMode===1?32:e.deltaMode===2?el.clientWidth:1)))
  if(el.classList.contains('oc-groups')&&Math.abs(target-el.scrollLeft)<1)return
  e.preventDefault()
  e.stopPropagation()
  el.scrollLeft=target<2?0:max-target<2?max:target
}
function Rail({className,children}){
  const ref=useRef()
  useEffect(()=>{
    const el=ref.current
    const update=()=>{
      el.classList.toggle('fade-left',el.scrollLeft>1)
      el.classList.toggle('fade-right',el.scrollLeft+el.clientWidth<el.scrollWidth-1)
    }
    const ro=new ResizeObserver(update)
    ro.observe(el)
    for(const child of el.children)ro.observe(child)
    el.addEventListener('scroll',update,{passive:true})
    el.addEventListener('wheel',wheel,{passive:false})
    update()
    return()=>{ro.disconnect();el.removeEventListener('scroll',update);el.removeEventListener('wheel',wheel)}
  },[children])
  return <div ref={ref} className={className} tabIndex={0}>{children}</div>
}
export default function OwnerCards({load,today,openAccount,catalogs,settings,rows,accounts,apps,admin,manage,ids,I,state,actions,amount,who,aid,selectAccount,open,page:serverPage,P,totalRows}){
  const [page,setPage]=useState(1)
  const [order,sort]=useState('default')
  const rail=useRef()
  const list=order==='default'?rows:[...rows].sort((a,b)=>b[order]-a[order])
  const current=Math.min(page,Math.ceil(rows.length/24)||1)
  const shown=manage?list.slice((current-1)*24,current*24):list
  const lookup=new Map(accounts.map(a=>[a.id,a]))
  const move=n=>{
    const el=rail.current.querySelector('.oc-strip')
    const edges=Array.from(el.children,item=>item.offsetLeft-el.firstElementChild.offsetLeft)
    const left=n>0?edges.find(x=>x>el.scrollLeft+1):edges.reverse().find(x=>x<el.scrollLeft-1)
    el.scrollTo({left:left??(n>0?el.scrollWidth:0),behavior:'smooth'})
  }
  const all=rows.length>0&&rows.every(r=>ids.includes(r.aid))
  const details=r=>{const a=lookup.get(r.aid);if(a)openAccount(a,'overview')}
  const fact=(title,width,render)=>({title,width,render:(_,r)=>{
    const a=lookup.get(r.aid)
    return a?render(a,catalogs[a.id],apps.find(x=>x.id===a.app)||{},r):<span aria-label="加载中">…</span>
  }})
  if(manage)return <Table className="usage-table" size="small" rowKey="aid" dataSource={rows} scroll={{x:1780}}
    onRow={r=>({style:{cursor:'pointer'},onClick:e=>{
      if(!e.target.closest('button,a,input,label,.ant-table-selection-column,[data-models]')&&e.currentTarget.contains(e.target))details(r)
    }})}
    rowSelection={{fixed:true,selectedRowKeys:ids,onChange:I}} pagination={{current:serverPage,pageSize:25,total:totalRows,showSizeChanger:false,onChange:v=>{I([]);P(v)}}}
    columns={[
      {title:'账户',width:198,fixed:'left',render:(_,r)=><div className="log-identity"><LoadingIcon src={apps.find(x=>x.id===r.app)?.icon} fallback={r.app} size={26}/><div className="log-pair">
        <Button type="text" size="small" style={{padding:0,height:'auto',maxWidth:144}} disabled={!lookup.has(r.aid)} onClick={()=>details(r)}><b style={{overflow:'hidden',textOverflow:'ellipsis'}} title={r.name}>{r.name}</b></Button>
        <small>{apps.find(x=>x.id===r.app)?.short||r.app} · #{r.aid} {state(r)!=='已启用'&&<Tag color={r.suspended?'red':'gold'}>{state(r)}</Tag>}</small></div></div>},
      {title:'所有者',width:116,render:(_,r)=>who(r)},
      fact('积分 / 余额 / 额度',160,(a,c,app)=><Balance a={a} c={c} app={app}/>),
      fact('签到 / 下次签到',138,a=>a.checkin_supported===false?<Tag bordered={false}>不支持</Tag>:<div className="log-pair">
        <span><CheckinTag account={a} today={today}/></span><small>{a.next_tasks?.checkin?.display||'—'}</small></div>),
      fact('测试 / 下次测试',138,(a,c,app,r)=>{
        const last=[a.latest_test,a.latest_chat,r.test].filter(Boolean).sort((x,y)=>String(y.created_at).localeCompare(String(x.created_at)))[0]
        const [color,label]=runState(last)
        return <div className="log-pair"><span title={last?.created_at}><Tag bordered={false} color={color}>{label}</Tag></span><small>{a.next_tasks?.test?.display||'—'}</small></div>
      }),
      {title:'分组',width:186,render:(_,r)=>r.pending_by?r.requested_name||'待分配':r.groups.length?r.groups.map(g=><LogGroup key={g} showSensitive row={{account_name:r.name,account_id:r.aid,group_name:g,group_apps:r.badges?.[g]?.apps,group_factor:r.badges?.[g]?.factor}}/>):'未分组'},
      fact('模型',254,(a,c,app)=><div data-models="" style={{width:236}}><ModelRow account={a} app={app} icons={settings.model_icons} catalog={c} onReload={()=>load(a.id,true)} onTest={m=>openAccount(a,'test',m)} onManageKeys={()=>openAccount(a,'overview')}/></div>),
      fact('代理',125,a=><Tag>{a.proxy_route||'—'}</Tag>),
      {title:'今日调用',width:100,render:(_,r)=>r.calls+' 次'},
      {title:'用量',width:190,render:(_,r)=><Tokens row={{prompt_tokens:r.inputs,completion_tokens:r.tokens-(r.inputs||0),cache_read_tokens:r.cached,cache_write_tokens:r.writes}}/>},
      {title:'今日共计（OD币）',width:148,render:(_,r)=><div data-tone="good">{amount(r.revenue)}{r.shared?<div>手续费 {amount(r.commission)}</div>:null}</div>},
      {title:'创建时间',width:128,render:(_,r)=><div className="log-pair">{r.created_at?.slice(0,10)}<small>{r.created_at?.slice(11,19)}</small></div>}
    ]}/>
  if(!rows.length)return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无匹配账户"/>
  return <div ref={rail} className="oc-host">
    <div className="oc-toolbar">
      {manage&&<Checkbox checked={all} indeterminate={!all&&ids.length>0} onChange={e=>I(e.target.checked?rows.map(r=>r.aid):[])}>全选筛选结果 ({rows.length})</Checkbox>}
      <Select aria-label="账户排序" size="small" style={{width:128}} value={order} onChange={sort} options={Object.entries({default:'默认排序',calls:'调用最多',tokens:'用量最高',cached:'缓存读取最多',...(admin?{revenue:'扣费最多'}:{earned:'收益最高'})}).map(([value,label])=>({value,label}))}/>
      {!manage&&<Space size={4}>{[-1,1].map(n=><Button key={n} size="small" aria-label={n<0?'上一个账户':'下一个账户'} onClick={()=>move(n)} icon={n<0?<ChevronLeft size={14}/>:<ChevronRight size={14}/>}/>)}</Space>}
    </div>
    <Rail className={manage?'oc-grid':'oc-strip'}>{shown.map(r=>{
      const a=lookup.get(r.aid),app=apps.find(x=>x.id===r.app),checked=manage?ids.includes(r.aid):aid===r.aid
      const rate=r.inputs?Math.min(100,r.cached*100/r.inputs):null
      const success=['success','already'].includes(r.test?.status)
      return <article onClick={e=>{if(!e.target.closest('button'))open(r)}} className="oc-item" data-selected={checked} key={r.aid}>
        <header>
          {manage&&<Checkbox aria-label={'选择 '+r.name} checked={checked} onChange={e=>I(e.target.checked?[...ids,r.aid]:ids.filter(id=>id!==r.aid))}/>}
          <LoadingIcon size={32} src={app?.icon} fallback={r.app}/>
          <div className="oc-name"><button type="button" onClick={()=>manage?I(checked?ids.filter(x=>x!==r.aid):[...ids,r.aid]):open(r)} aria-pressed={checked} title={r.name}>{r.name}</button><small>{app?.short||app?.name||r.app} · #{r.aid}</small></div>
          <Tag bordered={false} color={r.pending_by?'gold':r.suspended?'red':state(r)==='已启用'?'green':'default'}>{state(r)}</Tag>
        </header>
        <div className="oc-owner">
          {manage&&who(r)}
          <Tag color={r.shared?'purple':'blue'} bordered={false}>{r.shared?'托管 '+r.percent+'%':'自营'}</Tag>
          {a?.proxy_route&&<Tag bordered={false} color={a.proxy_route==='代理不可用'?'red':'default'}>{a.proxy_route}</Tag>}
        </div>
        <Balance a={a} c={catalogs[r.aid]} app={app}/>
        <Rail className="oc-groups">{r.pending_by?'申请 · '+(r.requested_name||'待分配'):r.groups?.length?r.groups.map(g=><Group key={g} name={g} b={r.badges?.[g]}/>):'未分配分组'}</Rail>
        <div className="oc-stats daily-usage">
          <span><Activity size={13}/>{compact(r.calls)} 次</span>
          <span><Layers size={13}/>{compact(r.tokens)}</span>
          <span><Database size={13}/>{compact(r.cached)}</span>
          <span data-tone={rate==null?undefined:rate<30?'bad':rate<80?'warn':'good'}><CacheRing ratio={rate}/>{rate==null?'—':rate.toFixed(1)+'%'}</span>
          <span className="oc-money" title={(admin?'今日共计':'累计收益')+' · OD币 '+amount(admin?r.revenue:r.earned)}>OD币 {amount(admin?r.revenue:r.earned)}</span>

        </div>
      </article>
    })}</Rail>
    {manage&&rows.length>24&&<Pagination style={{marginTop:14}} current={current} pageSize={24} total={rows.length} showSizeChanger={false} onChange={setPage}/>}
  </div>
}

export function recordColumns(who,admin,amount,pair){
  const column=(title,width,render,fixed)=>({title,width,key:title,fixed,render:(_,r)=>render(r)})
  return [
    column('时间',108,r=>pair(r.created_at.slice(11),r.created_at.slice(0,10)),'left'),
    column('调用用户',132,who),
    column('分组 / 上游',198,r=><LogGroup row={{...r,account_id:r.aid}} showSensitive/>),
    column('模型 / 上游 ID',220,r=><div className="log-identity"><ModelIcon app={{id:r.native_app,icon:r.native_icon}} model={{id:r.model||'',name:r.model}} icons={r.model_icons||{}} size={21}/><div className="log-pair"><b>{r.model||'—'}</b>{r.native_model&&r.native_model!==r.model&&<NativeModel row={r} showRate={admin}/>}</div></div>),
    column('用量',184,r=>r.protocol==='openai_images'?<Tag color="purple">生图 · {r.status_code===200?1:0} 张</Tag>:<Tokens row={r}/>),
    column('上游扣减',132,r=>r.debit_raw!=null?pair(r.debit_raw+' '+(r.debit_unit||''),'余额'):r.debit_credits!=null?<Tag bordered={false} color="cyan">积分 {r.debit_credits}</Tag>:<span style={{color:'#697b96'}}>未回传</span>),
    column('耗时',150,r=><Timing row={r}/>),
    column(admin?'扣费（OD 币）':'收益（OD 币）',admin?155:228,r=>pair(<b data-tone="good">{amount(admin?r.charge:r.income)}</b>,admin?r.profit==null?'毛利未核实':<span data-tone={r.profit<0?'bad':'good'}>毛利 {amount(r.profit)}</span>:'原扣费 '+amount(r.charge)+' · 手续费 '+amount(r.commission))),
    column('状态',77,r=><Tag color={r.status_code>=200&&r.status_code<300?'green':r.status_code===429?'gold':'red'}>{r.status_code||'—'}</Tag>,'right')
  ]
}
