import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import React, { useState } from 'react';
import { Button, Checkbox, Flex, Form, Input, InputNumber, Slider, Modal, Select } from 'antd';
import { SearchOutlined, UnorderedListOutlined } from '@ant-design/icons';
import { matches } from './accountFilterUtils';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';

export default function AccountFilters({ icons, rows, value, apply, groups }) {
  const [draft, setDraft] = useState(null);
  const open = !!draft;
  const active = Object.values(value).some(v => Array.isArray(v) ? v.length : v != null && v !== '' && v !== false);
  const trigger = <Tooltip title="筛选账户"><button type="button" className="account-filter-button" aria-label="筛选账户"
    aria-haspopup="dialog" aria-expanded={open} data-active={active} onClick={() => setDraft(value)}>
    <UnorderedListOutlined aria-hidden />
  </button></Tooltip>;
  if (!open) return trigger;
  const update = patch => setDraft(prev => ({ ...prev, ...patch }));
  const regions = [...new Set(rows.map(r => r.region).filter(Boolean))];
  const models = new Map();
  for (const { app, models: list } of rows) {
    for (const model of list) {
      if (!models.has(model.id)) models.set(model.id, { app, model });
    }
  }
  const names = new Set(), repeated = new Set();
  for (const { model } of models.values()) {
    if (names.has(model.name)) repeated.add(model.name);
    names.add(model.name);
  }
  const options = Array.from(models, ([value, { app, model }]) => ({
    value, keywords: [model.name, value].join(' ').toLowerCase(),
    label: <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7, maxWidth: '100%', verticalAlign: 'middle' }}>
      <ModelIcon app={app} model={model} icons={icons} />
      <Tooltip title={value}><span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
        {model.name || value}
        {model.name && repeated.has(model.name) && model.name !== value && <small style={{ marginLeft: 6, color: '#64748b' }}>{value}</small>}
      </span></Tooltip>
    </span>,
  }));
  const memberships = new Set(rows.flatMap(r => r.groups));
  const range = [draft.min ?? 0, draft.max ?? 100];
  const count = rows.filter(r => matches(r, draft)).length;
  const submit = () => { apply(draft); setDraft(null); };
  const multi = (field, options, extra) => <Select mode="multiple" allowClear showSearch
    maxTagCount="responsive" placeholder="全部" value={draft[field] || []}
    onChange={v => update({ [field]: v })} options={options} optionFilterProp="label" {...extra} />;
  return <>{trigger}
    <Modal open title="筛选账户" width={690} styles={{body:{maxHeight:"70vh",overflowY:"auto",paddingRight:6}}} centered onCancel={() => setDraft(null)}
      footer={<Flex justify="space-between">
        <Button type="text" onClick={() => setDraft({})}>重置</Button>
        <Button type="primary" onClick={submit}>应用（{count}）</Button>
      </Flex>}>
      <Form layout="vertical" className="account-filter-form fine-grid">
        <Form.Item label="搜索" className="wide">
          <Input allowClear autoFocus prefix={<SearchOutlined aria-hidden />} placeholder="名称、邮箱、UID 或应用"
            value={draft.search || ''} onChange={e => update({ search: e.target.value })} onPressEnter={submit} />
        </Form.Item>
        <Form.Item label="地区">{multi('regions', regions.map(value => ({ value, label: value })))}</Form.Item>
        <Form.Item label={<span>可用率　{!draft.unknown && <strong style={{ fontVariantNumeric: 'tabular-nums' }}>{range[0]}% – {range[1]}%</strong>}</span>}>
          <Flex align="center" gap={20}>
            <Slider range min={0} max={100} step={1} value={range} disabled={draft.unknown}
              style={{ flex: 1, minWidth: 0, marginInline: 7 }}
              tooltip={{ formatter: v => v + '%' }}
              onChange={([min,max]) => update(min === 0 && max === 100 ? { min:null, max:null } : { min,max })} />
            <Checkbox checked={!!draft.unknown} onChange={e => update({ unknown: e.target.checked, min:null, max:null })}>仅无记录</Checkbox>
          </Flex>
        </Form.Item>
        <Form.Item label="模型">{multi('models', options,
          { filterOption: (q,o) => o.keywords.includes(q.toLowerCase()) })}</Form.Item>
        <Form.Item label="分组">
          {multi('groups', [...groups.filter(g => memberships.has(g.id)).map(g => ({value:g.id, keywords:g.name,
            label:<span style={{display:'inline-flex',alignItems:'center',gap:6}}>
              <GroupIcon size={24} apps={g.apps} />{g.name}
            </span>})),
            ...(memberships.has('none') ? [{value:'none',label:'未分组'}] : [])],
            {filterOption:(q,o) => String(o.keywords || o.label).toLowerCase().includes(q.toLowerCase())})}
        </Form.Item>
        <Form.Item label={<span>缓存命中率　{!draft.noHit && <b>{draft.hitRange?.[0]??0}% – {draft.hitRange?.[1]??100}%</b>}</span>}>
          <Flex align="center" gap={14}>
            <Slider range disabled={draft.noHit} style={{flex:1,minWidth:0}} value={draft.hitRange || [0,100]}
              onChange={v=>update({hitRange:v[0]===0&&v[1]===100?null:v})} tooltip={{formatter:v=>v+'%'}}/>
            <Checkbox checked={!!draft.noHit} onChange={e=>update({noHit:e.target.checked,hitRange:null})}>仅无记录</Checkbox>
          </Flex>
        </Form.Item>
        {[['calls','今日调用次数'],['tokens','今日总 Token'],['cached','今日缓存读写量']].map(([key,label])=>
          <Form.Item key={key} label={label}><Flex gap={6} align="center">
            {['Min','Max'].map((edge,i)=><InputNumber key={edge} aria-label={label+(i?'上限':'下限')} min={0} precision={0}
              style={{width:'50%'}} placeholder={i?'最高':'最低'} value={draft[key+edge]??null}
              onChange={v=>update({[key+edge]:v})}/>)}
          </Flex></Form.Item>)}
        {[['access','分组类型',{public:'公开',exclusive:'专属',none:'未分组'}],
          ['cool','模型状态',{yes:'有冷却',no:'无冷却'}],['proxy','代理',{yes:'使用代理',no:'直连'}]].map(([key,label,opts])=>
          <Form.Item key={key} label={label}><Select allowClear placeholder="全部" value={draft[key]}
            options={Object.entries(opts).map(([value,label])=>({value,label}))} onChange={v=>update({[key]:v})}/></Form.Item>)}
      </Form>
    </Modal>
  </>;
}
