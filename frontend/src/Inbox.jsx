import React,{useState,useEffect,useRef,useCallback} from 'react'
import {App,Button,Modal,Empty,Form,Input,Flex,Tag,Spin,Segmented} from 'antd'
import {NotificationBell} from './NotificationBell'
import {api} from './api'
import './inbox.css'

export default function Inbox({admin,reload}) {
  const {notification,message}=App.useApp()
  const [items,setItems]=useState(null), [open,show]=useState(false)
  const [editing,edit]=useState(false), [busy,setBusy]=useState(false)
  const [tab,select]=useState('全部'), [error,fail]=useState('')
  const [form]=Form.useForm()
  const seq=useRef(0), seen=useRef(0)
  const refresh=useCallback(async()=>{
    const id=++seq.current
    try {
      const {items:list}=await api('/api/notices')
      if(id!==seq.current)return
      fail('')
      setItems(list)
      const fresh=list.filter(x=>x.id>seen.current && x.unread && (x.kind==='site'||x.kind==='hosting'||x.action||x.kind==='active'||x.kind==='off'))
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
    const timer=setInterval(check,30000)
    document.addEventListener('visibilitychange',check)
    return ()=>{seq.current++;clearInterval(timer);document.removeEventListener('visibilitychange',check);notification.destroy('od-notices')}
  },[refresh,notification])
  async function run(path,body,done){
    setBusy(true)
    try{await api(path,{method:'POST',body}); await done?.()}
    catch(e){message.error(e.message)}
    finally{await refresh();setBusy(false)}
  }
  const list=items||[], count=list.filter(x=>x.unread).length
  const visible=list.filter(x=>tab==='全部'||(tab==='公告'?x.kind==='site':x.kind!=='site')).sort((a,b)=>Number(!!b.action)-Number(!!a.action))
  return <>
    <NotificationBell className="account-filter-button od-bell" count={count} onClick={()=>{select('全部');show(true)}}/>
    <Modal title="通知中心" open={open} width={520} footer={null} onCancel={()=>show(false)}>
      <Flex align="center" wrap gap={8} style={{marginBlock:'16px 10px'}}>
        <Segmented options={['全部','公告','系统']} value={tab} onChange={select}/>
        <Button type="link" size="small" style={{marginLeft:'auto'}} disabled={!count||busy}
          onClick={()=>run('/api/notices/read/'+list[0].id+'?all_before=true')}>全部已读</Button>
        {admin&&<Button size="small" onClick={()=>edit(true)}>发布公告</Button>}
      </Flex>
      <div className="od-inbox">
        {error?<Button onClick={refresh}>加载失败，重试</Button>:!items?<Spin/>:!visible.length?<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无通知"/>:
          visible.map(x=><article key={x.id}>
            <Flex align="center" gap={6}>
              {x.unread===1&&<i aria-label="未读"/>}
              <strong>{x.title}</strong>
              <Tag bordered={false} color={x.kind==='site'?'blue':'default'}>{x.kind==='site'?'公告':'系统'}</Tag>
            </Flex>
            <p>{x.body}</p>
            <Flex align="center" gap={8} wrap>
              <time>{new Date(x.created*1000).toLocaleString('zh-CN',{hour12:false})}</time>
              {!!x.unread&&<Button type="link" size="small" disabled={busy} onClick={()=>run('/api/notices/read/'+x.id)}>标为已读</Button>}
              {admin&&x.kind==='hosting'&&<Button size="small" disabled={busy} onClick={async()=>{
                if(x.unread) await run('/api/notices/read/'+x.id)
                window.location.assign('/admin/accounts?review=pending')
              }}>查看待审核账户</Button>}
              {x.action&&<Button type="primary" size="small" disabled={busy} onClick={()=>run('/api/auth/audit-notice?notice_id='+x.id,undefined,async()=>{await reload();message.success('已确认开启内容审计')})}>同意并开启</Button>}
            </Flex>
          </article>)}
      </div>
    </Modal>
    {admin&&<Modal title="发布站点公告" open={editing} okText="发布给所有用户" confirmLoading={busy} onOk={()=>form.submit()} onCancel={()=>edit(false)}>
      <Form layout="vertical" form={form} onFinish={data=>run('/api/notices',data,()=>{edit(false);form.resetFields();select('全部');message.success('公告已发布')})}>
        <Form.Item name="title" label="标题" rules={[{required:true,whitespace:true,message:'请填写标题'}]}><Input maxLength={60}/></Form.Item>
        <Form.Item name="body" label="正文" rules={[{required:true,whitespace:true,message:'请填写正文'}]}><Input.TextArea rows={6} showCount maxLength={2000}/></Form.Item>
      </Form>
    </Modal>}
  </>
}
