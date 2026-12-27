import React, { useEffect, useState } from 'react';
import { App, Button, Flex, Input, Modal, Select, Table, Tag, Typography } from 'antd';
import { api } from './api';
import { ModelIcon } from './Models';
import { AppIcon } from './shared';

function Results({data}) {
  return Object.entries(data).map(([name, entry]) => (
    <Flex key={name} gap={8} align="center" wrap>
      <span>{name}</span>
      <Tag color={/^(200|已通过)/.test(entry.result) ? 'success' : /11128/.test(entry.result) ? 'warning' : 'error'}>{entry.result}</Tag>
      <Typography.Text type="secondary">{entry.ms} ms · {entry.time}</Typography.Text>
    </Flex>
  ));
}

export default function RouteChecks({ apps = [], icons = {} }) {
  const {message,modal} = App.useApp();
  const [data,setData] = useState({items:[],cases:[]});
  const [busy,setBusy] = useState(false);
  const [query,setQuery] = useState('');
  const [selected,select] = useState(null);
  const [scenario,setScenario] = useState('普通');
  const byApp = new Map(apps.map((a) => [a.id, a]));
  const appFor = (id) => byApp.get(id) || { id, short: id, icon: '/static/icons/odai-logo.png' };
  const load = async (refresh=false) => {
    setBusy(true);
    try { setData(await api('/api/route-checks?refresh='+refresh)); }
    catch(e) { message.error(e.message); }
    finally { setBusy(false); }
  };
  useEffect(()=>{load();},[]);
  const key = r => JSON.stringify([r.app,r.account_id,r.native_id]);
  const row = data.items.find(r=>key(r)===selected);
  const rowApp = row ? appFor(row.app) : null;
  function test() {
    modal.confirm({title:'运行'+scenario+'测试？',content:'将向 '+(rowApp?.short || row.app)+' 发送固定测试内容，可能消耗上游额度。'+(scenario.startsWith('原生')?'通过后，该模型匹配的流式请求将在 7 天内优先使用此原生端点。':''),okText:'运行',cancelText:'取消',
      async onOk() {
        try {
          const result = await api('/api/route-checks',{method:'POST',body:{aid:row.account_id,native:row.native_id,model:row.model,scenario}});
          message[result.result==='已通过'?'success':'warning'](result.result);
          await load();
        } catch(e) { message.error(e.message); }
      }
    });
  }
  return <Flex vertical gap={12}>
    <Flex gap={10} wrap>
      <Input.Search allowClear aria-label="搜索模型路由" style={{maxWidth:330}} placeholder="应用、账户或模型" onChange={e=>setQuery(e.target.value.trim().toLowerCase())}/>
      <Button loading={busy} onClick={()=>load(true)}>刷新模型目录</Button>
    </Flex>
    <Table size="small" rowKey={key} loading={busy} scroll={{x:900}}
      pagination={{ pageSize: 10, showSizeChanger: false, hideOnSinglePage: true }}
      dataSource={data.items.filter(r=>[r.app,appFor(r.app).short,r.account_name,r.model,r.native_id].join(' ').toLowerCase().includes(query))}
      columns={[
        {
          title:'应用 / 账户',
          render:(_,r)=>{
            const meta = appFor(r.app);
            return <div className="log-identity">
              <AppIcon app={meta} size={22} />
              <div className="log-pair">
                <b>{meta.short || r.app}</b>
                <small>{r.account_name || '无账户'}</small>
              </div>
            </div>;
          },
        },
        {
          title:'模型 / 上游 ID',
          render:(_,r)=>{
            const meta = appFor(r.app);
            const id = r.model || r.native_id || '';
            return <div className="log-identity">
              <ModelIcon app={meta} model={{ id, name: id }} icons={icons} size={19} />
              <div className="log-pair">
                <b>{r.model || '—'}</b>
                <small>{r.native_id}</small>
              </div>
            </div>;
          },
        },
        {title:'适配器',render:(_,r)=>r.app==='meoo'?'仅签到':r.advanced?'可传工具和推理参数':'基础对话'},
        {title:'输入 / 输出上限',render:(_,r)=>(r.context_length||'—')+' / '+(r.max_output||'—')},
        {title:'最近调用',render:(_,r)=>Object.values(r.observed)[0]?.result||'未验证'},
        {title:'专项测试',render:(_,r)=><Button type="link" disabled={!r.native_id} onClick={()=>{setScenario('普通');select(key(r));}}>查看与测试</Button>}
      ]}/>
    <Modal open={!!row} title={row && <span className="entity-cell">
      <AppIcon app={rowApp} size={20} />
      <span>{rowApp?.short || row.app}</span>
      <span aria-hidden="true">·</span>
      <ModelIcon app={rowApp} model={{ id: row.model || row.native_id, name: row.native_id }} icons={icons} size={18} />
      <span>{row.native_id}</span>
    </span>} onCancel={()=>select(null)} footer={null} width={660}>
      {row && <Flex vertical gap={12}>
        <strong>近期网关调用</strong>
        {Object.keys(row.observed).length?<Results data={row.observed}/>:'暂无记录'}
        <strong>上游适配测试</strong>
        <Flex gap={8}>
          <Select aria-label="测试场景" value={scenario} onChange={setScenario} style={{width:180}}
            options={data.cases.map(value=>({value,label:value,disabled:(!row.relay && value.startsWith("原生")) || !row.advanced && ['工具','工具结果','并行工具','推理'].includes(value)}))}/>
          <Button type="primary" onClick={test}>运行测试</Button>
        </Flex>
        <Results data={row.checks}/>
      </Flex>}
    </Modal>
  </Flex>;
}
