import {useRef,useState,useEffect} from 'react'
import {Select,Table,Button,Checkbox,Empty,Tag,Pagination,Space} from 'antd'
import {Activity,Layers,Database,ChevronLeft,ChevronRight} from 'lucide-react'
import {GroupFactor,GroupIcon,GroupAccessBadge} from './GroupIcon'
import LoadingIcon from './LoadingIcon'
import CacheRing from './CacheRing'
import {LogGroup,Tokens,Timing} from './UsageCells'
import {ModelIcon} from './Models'
import {NativeModel} from './LogDetail'
import './owner-cards.css'

const compact=n=>Intl.NumberFormat('en',{notation:'compact',maximumFractionDigits:2}).format(n||0)
function Group({name,b={}}){
  return <span className="oc-group" data-access={b.visibility}>
    {!!b.apps?.length&&<GroupIcon apps={b.apps} size={21}/>}
    <span title={name}>{name}</span><GroupFactor value={b.factor}/><GroupAccessBadge visibility={b.visibility}/>
  </span>
}
function wheel(e){
  const el=e.currentTarget
  if(!e.deltaY||e.ctrlKey||Math.abs(e.deltaX)>Math.abs(e.deltaY))return
  if(e.deltaY<0?el.scrollLeft<=1:el.scrollLeft+el.clientWidth>=el.scrollWidth-1)return
  e.preventDefault()
  e.stopPropagation()
  el.scrollLeft+=e.deltaY*(e.deltaMode?32:2)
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
export default function OwnerCards({rows,accounts,apps,admin,manage,ids,I,state,actions,amount,who,aid,selectAccount,open,page:serverPage,P,totalRows}){
  const [page,setPage]=useState(1)
  const [order,sort]=useState('default')
  const rail=useRef()
  const list=order==='default'?rows:[...rows].sort((a,b)=>b[order]-a[order])
  const current=Math.min(page,Math.ceil(rows.length/24)||1)
  const shown=manage?list.slice((current-1)*24,current*24):list
  const lookup=new Map(accounts.map(a=>[a.id,a]))
  const move=n=>{const el=rail.current.querySelector('.oc-strip');el.scrollBy({left:n*(el.firstElementChild.offsetWidth+12),behavior:'smooth'})}
  const all=rows.length>0&&rows.every(r=>ids.includes(r.aid))
  if(manage)return <Table className="usage-table" size="small" rowKey="aid" dataSource={rows} scroll={{x:1510}}
    rowSelection={{selectedRowKeys:ids,onChange:I}} pagination={{current:serverPage,pageSize:25,total:totalRows,showSizeChanger:false,onChange:v=>{I([]);P(v)}}}
    columns={[
      {title:'账户',width:198,fixed:'left',render:(_,r)=><div className="log-identity"><LoadingIcon src={apps.find(x=>x.id===r.app)?.icon} fallback={r.app} size={26}/><div className="log-pair"><b title={r.name}>{r.name}</b><small>{apps.find(x=>x.id===r.app)?.short||r.app} · #{r.aid}</small></div></div>},
      {title:'所有者',width:138,render:(_,r)=><div>{who(r)}<div><Tag bordered={false} color={r.shared?'purple':'blue'}>{r.shared?'托管 '+r.percent+'%':'自营'}</Tag></div></div>},
      {title:'分组',width:194,render:(_,r)=>r.pending_by?r.requested_name||'待分配':r.groups.map(g=><LogGroup key={g} showSensitive row={{group_name:g,group_apps:r.badges?.[g]?.apps,group_factor:r.badges?.[g]?.factor}}/>)},
      {title:'代理',width:125,render:(_,r)=><Tag>{lookup.get(r.aid)?.proxy_route||'—'}</Tag>},
      {title:'调度 / 最近测试',width:148,render:(_,r)=><div><Tag color={r.suspended?'red':state(r)==='已启用'?'green':'gold'}>{state(r)}</Tag>{r.test&&<div data-tone={r.test.status==='failed'?'bad':'good'}>{r.test.status==='failed'?'失败':'成功'} · {r.test.created_at.slice(5,16)}</div>}</div>},
      {title:'今日调用',width:100,render:(_,r)=>r.calls+' 次'},
      {title:'用量',width:190,render:(_,r)=><Tokens row={{prompt_tokens:r.inputs,completion_tokens:r.tokens-(r.inputs||0),cache_read_tokens:r.cached,cache_write_tokens:r.writes}}/>},
      {title:'今日收入 · OD',width:136,render:(_,r)=><div data-tone="good">{amount(r.revenue)}{r.shared?<div>手续费 {amount(r.commission)}</div>:null}</div>},
      {title:'操作',width:222,fixed:'right',render:(_,r)=>actions(r)}
    ]}/>
  if(!rows.length)return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无匹配账户"/>
  return <div ref={rail} className="oc-host">
    <div className="oc-toolbar">
      {manage&&<Checkbox checked={all} indeterminate={!all&&ids.length>0} onChange={e=>I(e.target.checked?rows.map(r=>r.aid):[])}>全选筛选结果 ({rows.length})</Checkbox>}
      <Select aria-label="账户排序" size="small" style={{width:128}} value={order} onChange={sort} options={Object.entries({default:'默认排序',calls:'调用最多',tokens:'用量最高',cached:'缓存读取最多',...(admin?{revenue:'收入最高'}:{earned:'收益最高'})}).map(([value,label])=>({value,label}))}/>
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
        <Rail className="oc-groups">{r.pending_by?'申请 · '+(r.requested_name||'待分配'):r.groups?.length?r.groups.map(g=><Group key={g} name={g} b={r.badges?.[g]}/>):'未分配分组'}</Rail>
        <div className="oc-stats daily-usage">
          <span><Activity size={13}/>{compact(r.calls)} 次</span>
          <span><Layers size={13}/>{compact(r.tokens)}</span>
          <span><Database size={13}/>{compact(r.cached)}</span>
          <span data-tone={rate==null?undefined:rate<30?'bad':rate<80?'warn':'good'}><CacheRing ratio={rate}/>{rate==null?'—':rate.toFixed(1)+'%'}</span>
          <span className="oc-money" title={(admin?'今日收入':'累计收益')+' · OD币 '+amount(admin?r.revenue:r.earned)}>OD币 {Number(amount(admin?r.revenue:r.earned).toPrecision(3))}</span>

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
    column('耗时',150,r=><Timing row={r}/>),
    column(admin?'扣费（OD 币）':'收益（OD 币）',admin?155:228,r=>pair(<b data-tone="good">{amount(admin?r.charge:r.income)}</b>,admin?r.profit==null?'毛利未核实':<span data-tone={r.profit<0?'bad':'good'}>毛利 {amount(r.profit)}</span>:'原扣费 '+amount(r.charge)+' · 手续费 '+amount(r.commission))),
    column('状态',77,r=><Tag color={r.status_code>=200&&r.status_code<300?'green':r.status_code===429?'gold':'red'}>{r.status_code||'—'}</Tag>,'right')
  ]
}
