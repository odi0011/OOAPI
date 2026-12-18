import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import React, { useEffect, useState } from 'react';
import { Button, Checkbox, Flex, Form, Input, Slider, Modal, Select } from 'antd';
import { SearchOutlined, UnorderedListOutlined } from '@ant-design/icons';
import { api } from './api';
import { matches } from './accountFilterUtils';

export default function AccountFilters({ appById, icons, rows, value, apply, canManageSettings, groups, setGroups }) {
  const [draft, setDraft] = useState(null);
  const [status, setStatus] = useState('');
  const open = !!draft;
  useEffect(() => {
    if (!open || !canManageSettings) return;
    let live = true;
    setStatus('loading');
    api('/api/groups').then(res => {
      if (!live) return;
      setGroups(res.groups || []);
      setStatus('');
    }).catch(() => { if (live) setStatus('error'); });
    return () => { live = false; };
  }, [open, canManageSettings, setGroups]);

  const active = Object.values(value).some(v => Array.isArray(v) ? v.length : v != null && v !== '' && v !== false);
  const trigger = <button className="account-filter-button" aria-label="筛选账户" title="筛选账户"
    aria-haspopup="dialog" data-active={active} onClick={() => setDraft(value)}>
    <UnorderedListOutlined />
  </button>;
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
      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }} title={value}>
        {model.name || value}
        {model.name && repeated.has(model.name) && model.name !== value && <small style={{ marginLeft: 6, color: '#64748b' }}>{value}</small>}
      </span>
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
    <Modal open title="筛选账户" width={460} centered onCancel={() => setDraft(null)}
      footer={<Flex justify="space-between">
        <Button type="text" onClick={() => setDraft({})}>重置</Button>
        <Button type="primary" onClick={submit}>应用（{count}）</Button>
      </Flex>}>
      <Form layout="vertical" className="account-filter-form">
        <Form.Item label="搜索">
          <Input allowClear autoFocus prefix={<SearchOutlined />} placeholder="名称、邮箱、UID 或应用"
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
        {canManageSettings && <Form.Item label="分组" help={status === 'error' ? '分组加载失败' : null}>
          {multi('groups', [...groups.filter(g => memberships.has(g.id)).map(g => ({value:g.id, keywords:g.name,
            label:<span style={{display:'inline-flex',alignItems:'center',gap:6}}>
              <GroupIcon size={24} apps={(g.members || []).map(m => appById.get(m.app))} />{g.name}
            </span>})),
            ...(memberships.has('none') ? [{value:'none',label:'未分组'}] : [])],
            {filterOption:(q,o) => String(o.keywords || o.label).toLowerCase().includes(q.toLowerCase()),loading:status === 'loading', disabled:!!status})}
        </Form.Item>}
      </Form>
    </Modal>
  </>;
}
