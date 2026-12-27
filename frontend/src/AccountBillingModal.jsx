import {useEffect,useState} from 'react';
import {App,Modal,Form,InputNumber,Segmented,Progress,Select,Skeleton,Flex,Alert} from 'antd';

import {api} from './api';
import {fmtOD} from './shared';
import {formatNumber} from './formatters.mjs';
const fmt = v => formatNumber(v, { maximumFractionDigits: 8 });
const required=[{required:true,message:'请填写'}];

export function AccountBillingModal({account,open,onClose}) {
  const [form]=Form.useForm();
  const {message}=App.useApp();
  const [data,set]=useState(null), [busy,save]=useState(false),[period,choose]=useState(null);
  const mode=Form.useWatch('mode',form);
  const url='/api/accounts/'+account.id+'/billing';
  useEffect(()=>{
    if(!open)return;
    let alive=true;
    set(null);
    api(url).then(d=>{
      if(!alive)return;
      set(d);
      const cfg=d.billing;
      const current=d.periods.find(p=>p.start<=d.today&&p.end>=d.today);
      choose(current?.start||cfg.start);
      form.resetFields();
      form.setFieldsValue(cfg.mode==='unconfigured'?{mode:['newapi','sub2api','tokenrouter'].includes(account.app)?'balance':'subscription'}:cfg.mode==='subscription'&&current?{...cfg,...current}:cfg);
    }).catch(e=>{if(alive)message.error(e.message)});
    return ()=>{alive=false};
  },[open,url,form,message,account.app]);
  async function submit(){
    const body=await form.validateFields();
    save(true);
    try{
      const d=await api(url,{method:'PUT',body});
      set(d);choose(d.billing.start);message.success('成本已保存');
    }catch(e){message.error(e.message)}finally{save(false)}
  }
  const p=data?.periods.find(x=>x.start===period);
  const row=mode==='subscription'&&p?p:data?.total;
  const cost=mode==='subscription'?p?.cost:data?.billing.mode==='balance'?row?.cost:null;
  const profit=cost==null?null:row.profit;
  return <Modal title={'成本与毛利 · '+account.name} open={open} onCancel={onClose} onOk={submit} okText="保存成本" confirmLoading={busy} okButtonProps={{disabled:!data}} destroyOnHidden>
    {!data?<div role="status" aria-label="正在加载成本数据" aria-busy="true"><Skeleton active/></div>:<>
      <Form form={form} layout="vertical" requiredMark={false} style={{marginTop:18}}>
        <Form.Item name="mode"><Segmented block aria-label="计费模式" options={[{value:'subscription',label:'订阅制'},{value:'balance',label:'余额制'}]}/></Form.Item>
        <Flex gap={12} wrap>
          <Form.Item style={{flex:1}} name="amount" label={mode==='balance'?'充值成本（OD币）':'订阅成本（OD币）'} rules={required}>
            <InputNumber style={{width:'100%'}} min={0} precision={8}/>
          </Form.Item>
          {mode==='balance'?<Form.Item style={{flex:1}} name="units" label="实际到账额度（含赠送）" rules={required} preserve={false}>
            <InputNumber style={{width:'100%'}} min={.000001} precision={6}/>
          </Form.Item>:['start','end'].map((k,i)=><Form.Item key={k} name={k} label={i?'截止日期（含）':'开始日期'} rules={required} preserve={false}>
            <input type="date" className="od-period"/>
          </Form.Item>)}
        </Flex>
      </Form>
      {mode==='balance'&&data.billing.mode==='balance'&&<p>每 1 上游额度折合 {fmtOD(data.billing.amount/data.billing.units)} OD币</p>}
      {mode==='subscription'&&data.periods.length>0?<Select aria-label="计费周期" style={{width:'100%'}} value={period} options={data.periods.map(x=>({value:x.start,label:x.start+' 至 '+x.end}))}
        onChange={v=>{choose(v);form.setFieldsValue(data.periods.find(x=>x.start===v))}}/>:<b>累计用量</b>}
      <div className="cost-summary">{[['调用',row.calls],['总 Token',row.tokens],['成功生图',row.images],['收入 · OD',row.income],['成本 · OD',cost],['毛利 · OD',profit]].map(([k,v])=>
        <div key={k}><small>{k}</small><strong style={{color:k.startsWith('毛利')&&v!=null?(v<0?'#c03a48':'#07825e'):undefined}}>{fmt(v)}</strong></div>)}</div>
      {mode==='subscription'&&p&&<><b>{profit>=0?'已回本':'距回本还差 '+fmtOD(-profit)+' OD币'}</b>
        <Progress percent={cost?Math.min(100,Math.floor(100*row.income/cost)):100} size="small"/></>}
      {mode==='balance'&&row.missing>0&&<Alert type="info" message={'已核成本 '+fmtOD(row.verified)+' OD币 · 已核毛利 '+fmtOD(row.verified_profit)+' OD币 · '+row.missing+' 条待核实'}/>}
    </>}
  </Modal>
}
