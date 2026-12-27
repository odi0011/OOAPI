import React, { useEffect, useState } from 'react'
import { App, Button, Collapse, Flex, InputNumber, Modal, Popconfirm, Progress, Skeleton, Slider, Typography } from 'antd'
import { ReloadOutlined } from '@ant-design/icons'
import LoadingIcon from './LoadingIcon'
import { api } from './api'
import { hostingLimitsError } from './formValidation.mjs'
import { formatNumber } from './formatters.mjs'

const format = value => formatNumber(value, { maximumFractionDigits: 8 })
function period(seconds) {
  if (!seconds) return '订阅额度'
  if (seconds % 86400 === 0) return seconds / 86400 + ' 天'
  if (seconds % 3600 === 0) return seconds / 3600 + ' 小时'
  return Math.ceil(seconds / 60) + ' 分钟'
}

export default function HostingLimits({account, app, onClose, onDone}) {
  const {message} = App.useApp()
  const {aid, draft} = account
  const [snapshot, setSnapshot] = useState()
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [version, reload] = useState(0)
  const [limits, setLimits] = useState({})
  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError('')
    api('/api/hosting/'+aid+'/quota'+(version?'?refresh=true':''), {method:'POST',signal:controller.signal})
      .then(data => {
        if (controller.signal.aborted) return
        setSnapshot(data)
        setLimits(prev => Object.keys(prev).length ? prev : {...data.limits,percent:draft?100:data.limits.percent})
      })
      .catch(e => {if (!controller.signal.aborted) setError(e.message)})
      .finally(() => {if (!controller.signal.aborted) setLoading(false)})
    return () => controller.abort()
  }, [aid,draft,version])

  const quota = snapshot?.quota
  const base = draft ? quota?.amount : limits.total
  const canScale = quota?.kind==='subscription'||(quota?.kind==='amount'&&base>0)
  const update = (key,value) => setLimits(prev=>({...prev,[key]:value}))
  const daily = [['calls','调用次数'],['tokens','Token 数'],['images','生图次数']]
  const limitsError = snapshot && !loading && !error ? hostingLimitsError(limits, { canScale }) : ''
  const invalid = !snapshot || loading || !!error || limits.percent==null || Boolean(limitsError)
  async function save(action) {
    if (saving || invalid) return
    if (limitsError) { message.error(limitsError); return }
    setSaving(true)
    try {
      const {percent,calls,tokens,images}=limits
      await api('/api/hosting/action',{method:'POST',body:{
        ids:[aid], action, percent,calls,tokens,images,fee:snapshot?.fee
      }})
      message.success(action==='submit'?'已提交审核':action==='withdraw'?'已删除草稿':'已保存共享限额')
      onDone()
    } catch(e) {
      message.error(e.message)
      setSaving(false)
    }
  }

  return <Modal open centered title={draft?'设置共享额度':'共享限额'} width={460}
    onCancel={onClose} closable={!saving} maskClosable={!saving} keyboard={!saving}
    footer={<Flex align="center" gap={8}>
      {draft&&<Popconfirm title="删除这份托管草稿？" onConfirm={()=>save('withdraw')} okText="删除" cancelText="取消">
        <Button type="text" danger disabled={saving}>删除草稿</Button>
      </Popconfirm>}
      <Button style={{marginLeft:'auto'}} onClick={onClose} disabled={saving}>{draft?'稍后设置':'取消'}</Button>
      <Button type="primary" loading={saving} disabled={invalid} onClick={()=>save(draft?'submit':'limits')}>
        {draft?'提交审核':'保存'}
      </Button>
    </Flex>}>
    <Flex vertical gap={16} style={{marginBlock:18}}>
      <Flex gap={9} align="center">
        <LoadingIcon src={app?.icon} size={28} fallback={account.app}/>
        <Typography.Text strong ellipsis>{account.name}</Typography.Text>
        <Button type="text" aria-label="刷新额度" style={{marginLeft:'auto'}} icon={<ReloadOutlined aria-hidden />}
          loading={loading} disabled={saving} onClick={()=>reload(x=>x+1)}/>
      </Flex>
      {draft&&<Flex vertical gap={4} style={{padding:'9px 12px',borderRadius:10,background:'#f5f8ff'}}>
        <Typography.Text strong>三步完成托管设置</Typography.Text>
        <Typography.Text type="secondary">1 确认额度 · 2 设置每日让出预算 · 3 提交审核</Typography.Text>
      </Flex>}
      {loading?<div role="status" aria-label="正在加载额度" aria-busy="true"><Skeleton active paragraph={{rows:3}}/></div>:error?
        <Typography.Text type="danger">{error}</Typography.Text>:<>
        {quota.kind==='subscription' && quota.windows.map((w,i)=>
          <div key={i}>
            <Flex justify="space-between"><span>{period(w.seconds)}</span><b>剩余 {format(w.remaining)}%</b></Flex>
            <Progress size="small" percent={w.remaining} showInfo={false}/>
          </div>)}
        {quota.kind==='amount' && <Flex justify="space-between"><span>当前{quota.unit}</span><b>{format(quota.amount)}</b></Flex>}
        {canScale?<div>
          <Flex align="center" justify="space-between">
            <strong>{draft?'每日让出预算（按余额比例）':'最多共享'}</strong>
            <InputNumber aria-label={draft?'每日让出预算比例':'共享比例'} suffix="%" precision={0} min={0} max={100}
              value={limits.percent} onChange={v=>update('percent',v)}/>
          </Flex>
          <Slider aria-label={draft?'每日让出预算比例':'共享比例'} min={0} max={100} value={limits.percent??0} onChange={v=>update('percent',v)}/>
          <Typography.Text type="secondary">
            {draft ? (
              limits.percent===0?'每日让出预算为 0（暂停共享）'
                :limits.percent==null?'请输入每日让出预算比例'
                  :quota.kind==='subscription'
                    ?'订阅额度按剩余份额与周期折算日预算，单日上限 5 OD币/天；任一周期剩余不超过 '+(100-limits.percent)+'% 时停止分配新请求'
                  :limits.percent===100?'按余额比例每日让出全部可用额度'
                    :'按余额比例每日让出预算；以'+quota.unit+' '+format(base)+' 为基数，保留 '+format(base*(100-limits.percent)/100)
            ) : (
              limits.percent===0?'暂停共享':limits.percent==null?'请输入共享比例':quota.kind==='subscription'?
                '订阅额度按剩余份额与周期折算日预算，单日上限 5 OD币/天；任一周期剩余不超过 '+(100-limits.percent)+'% 时停止分配新请求':
                limits.percent===100?'共享全部可用额度':
                '按'+(draft?'当前':'提交时')+quota.unit+' '+format(base)+' 计算，保留 '+format(base*(100-limits.percent)/100)
            )}
          </Typography.Text>
        </div>:<Typography.Text type="secondary">
          {quota.kind==='unknown'?'上游未提供可核实的额度':'暂无可计算的额度基数'}，无法按比例保护。每日上限留空或为 0 时不限量。
        </Typography.Text>}
        <Collapse ghost size="small" defaultActiveKey={!canScale||daily.some(([k])=>limits[k])?['daily']:[]}
          items={[{key:'daily',label:'每日上限',children:<Flex vertical gap={8}>
            {daily.map(([k,label])=><Flex key={k} align="center" justify="space-between">
              {label}<InputNumber aria-label={label} min={0} max={1e15} precision={0} placeholder="不限" style={{width:148}}
                value={limits[k]||null} onChange={v=>update(k,v??0)}/>
            </Flex>)}
          </Flex>}]}/>
        {limitsError && <Typography.Text type="danger" role="alert">{limitsError}</Typography.Text>}
        {draft&&<Typography.Text type="secondary">平台手续费 {snapshot.fee}% · 审核通过后自动启用</Typography.Text>}
      </>}
    </Flex>
  </Modal>
}
