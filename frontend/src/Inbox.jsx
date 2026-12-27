import React,{useState,useEffect,useRef,useCallback} from 'react'
import {App,Button,Modal,Empty,Form,Input,Flex,Tag,Spin,Segmented} from 'antd'
import {NotificationBell} from './NotificationBell'
import {api} from './api'
import {formatDateTime, formatRelativeTime} from './formatters.mjs'
import './inbox.css'

const PAGE_SIZE=20, PAGE_STEP=50

export default function Inbox({admin,reload}) {
  const {notification,message}=App.useApp()
  const [items,setItems]=useState(null), [open,show]=useState(false)
  const [editing,edit]=useState(false), [busy,setBusy]=useState(false)
  const [tab,select]=useState('全部'), [error,fail]=useState('')
  const [unreadCount,setUnreadCount]=useState(null), [limit,setLimit]=useState(PAGE_SIZE)
  const [form]=Form.useForm()
  const seq=useRef(0), seen=useRef(0)
  const refresh=useCallback(async()=>{
    const id=++seq.current
    try {
      const data=await api('/api/notices')
      if(id!==seq.current)return
      const list=data.items||[]
      fail('')
      setItems(list)
      setUnreadCount(typeof data.unread_count==='number'?data.unread_count:list.filter(x=>x.unread).length)
      const fresh=list.filter(x=>x.id>seen.current && x.unread && (x.kind==='site'||x.kind==='hosting'||x.kind==='account'||x.action||x.kind==='active'||x.kind==='off'))
      seen.current=list[0]?.id||0
      if(!open && fresh.length){
        const x=fresh.find(x=>x.action)||fresh[0]
        notification.info({key:'od-notices',placement:'topRight',duration:6,
          message:x.title,description:x.body.slice(0,95)+(x.body.length>95?'…':''),
          actions:<Button size="small" onClick={()=>{notification.destroy('od-notices');show(true)}}>查看通知</Button>})
      }
    }catch(e){if(id===seq.current)fail(e.message)}
  },[notification,open])
  useEffect(()=>{
    refresh()
    const check=()=>{if(!document.hidden)refresh()}
    const timer=setInterval(check,15000)
    document.addEventListener('visibilitychange',check)
    window.addEventListener('focus',check)
    return ()=>{seq.current++;clearInterval(timer);document.removeEventListener('visibilitychange',check);window.removeEventListener('focus',check);notification.destroy('od-notices')}
  },[refresh,notification])
  async function run(path,body,done){
    setBusy(true)
    try{await api(path,{method:'POST',body}); await done?.()}
    catch(e){message.error(e.message)}
    finally{await refresh();setBusy(false)}
  }
  const list=items||[], count=typeof unreadCount==='number'?unreadCount:list.filter(x=>x.unread).length
  const visible=list.filter(x=>tab==='全部'||(tab==='公告'?x.kind==='site':x.kind!=='site')).sort((a,b)=>Number(!!b.action)-Number(!!a.action))
  const shown=visible.slice(0,limit), remaining=visible.length-shown.length
  const emptyText=tab==='公告'?'暂无公告':tab==='系统'?'暂无系统通知':'暂无通知'
  return <>
    <NotificationBell className="account-filter-button od-bell" count={count} onClick={()=>{select('全部');setLimit(PAGE_SIZE);show(true)}}/>
    <Modal title="通知中心" open={open} width={520} rootClassName="od-inbox-modal" footer={null} onCancel={()=>show(false)}>
      <Flex align="center" wrap gap={8} style={{marginBlock:'16px 10px'}}>
        <Segmented options={['全部','公告','系统']} value={tab} onChange={v=>{select(v);setLimit(PAGE_SIZE)}}/>
        <Button type="link" size="small" style={{marginLeft:'auto'}} disabled={!count||busy}
          onClick={()=>run('/api/notices/read-all')}>全部已读</Button>
        {admin&&<Button size="small" onClick={()=>edit(true)}>发布公告</Button>}
      </Flex>
      <div className="od-inbox">
        {error?<div className="od-inbox-state"><span>{error}</span><Button size="small" onClick={refresh}>重试</Button></div>:!items?<div className="od-inbox-state"><Spin/></div>:!visible.length?<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText}/>:
          <>{shown.map(x=><article key={x.id} className={x.unread?'od-unread':'od-read'}>
            <Flex align="center" gap={6} wrap>
              {!!x.unread&&<i aria-label="未读"/>}
              <strong>{x.title}</strong>
              <Tag bordered={false} color={x.kind==='site'?'blue':'default'}>{x.kind==='site'?'公告':'系统'}</Tag>
            </Flex>
            <p>{x.body}</p>
            <Flex align="center" gap={8} wrap>
              <time title={formatRelativeTime(x.created)}>{formatDateTime(x.created)}</time>
              {!!x.unread&&<Button type="link" size="small" disabled={busy} onClick={()=>run('/api/notices/read/'+x.id)}>标为已读</Button>}
              {admin&&x.kind==='hosting'&&<Button size="small" disabled={busy} onClick={async()=>{
                if(x.unread) await run('/api/notices/read/'+x.id)
                window.location.assign('/admin/accounts?review=pending')
              }}>查看待审核账户</Button>}
              {x.action&&<Button type="primary" size="small" disabled={busy} onClick={()=>run('/api/auth/audit-notice?notice_id='+x.id,undefined,async()=>{await reload();message.success('已确认开启内容审计')})}>同意并开启</Button>}
            </Flex>
          </article>)}
          {remaining>0&&<div className="od-inbox-more"><Button size="small" onClick={()=>setLimit(v=>v+PAGE_STEP)}>显示更多（剩余 {remaining} 条）</Button></div>}</>}
      </div>
    </Modal>
    {admin&&<Modal title="发布站点公告" open={editing} okText="发布给所有用户" confirmLoading={busy} onOk={()=>form.submit()} onCancel={()=>edit(false)}>
      <Form layout="vertical" form={form} onFinish={data=>run('/api/notices',data,()=>{edit(false);form.resetFields();select('全部');setLimit(PAGE_SIZE);message.success('公告已发布')})}>
        <Form.Item name="title" label="标题" rules={[{required:true,whitespace:true,message:'请填写标题'}]}><Input maxLength={60}/></Form.Item>
        <Form.Item name="body" label="正文" rules={[{required:true,whitespace:true,message:'请填写正文'}]}><Input.TextArea rows={6} showCount maxLength={2000}/></Form.Item>
      </Form>
    </Modal>}
  </>
}
