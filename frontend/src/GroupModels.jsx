import { Image as ImageGlyph } from 'lucide-react';
import React, { useEffect, useState } from 'react';
import { Button, Select, Space } from 'antd';
import { api } from './api';
import { ModelIcon } from './Models';

export function availableModels(items, ids, members) {
  const selected = new Set(ids);
  const routes = new Map(members.map(m => [m.account_id, m.model_routes]));
  const result = [];
  for (const item of items) {
    const alias = item.aliases.find(a => {
      if (!selected.has(a.account_id)) return false;
      const map = routes.get(a.account_id);
      return !map || !Object.keys(map).length || map[item.model_id.toLowerCase()] === a.native_id;
    });
    if (alias) result.push({ id: item.model_id, alias });
  }
  return result;
}

export default function GroupModels({ ids, members, catalogs, apps, icons, value, onChange, id, onFlash }) {
  const [items, setItems] = useState([]);
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [loading, setLoading] = useState(false);
  const pending = ids.some(i => catalogs[i]?.loading);
  const key = ids.join(',');
  useEffect(() => {
    if (!key) return;
    let live = true;
    setLoading(true);
    setError(false);
    api('/api/pricing/adapters').then(data => {
      if (live) setItems(data.items || []);
    }).catch(() => { if (live) setError(true); })
      .finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [key, pending, retry]);
  const options = availableModels(items, ids, members).map(({id, alias}) => {
    const app = apps.find(a => a.id === alias.app) || { id: alias.app };
    const model = { id: alias.native_id, name: alias.display_name };
    return { value:id, keywords:[id,model.id,model.name].join(' ').toLowerCase(),
      label:<Space size={6}><ModelIcon app={app} model={model} icons={icons} />{id}{id.startsWith('gpt-image-') && <ImageGlyph size={13} color="#8055d9" aria-label="生图"/>}</Space> };
  });
  const flash = options.some(o => o.value === 'deepseek-flash') &&
    (!value?.length || value.some(v => v === 'deepseek-flash' || (v.endsWith('*') && 'deepseek-flash'.startsWith(v.slice(0,-1)))));
  useEffect(() => { onFlash?.(flash && !loading && !error); }, [flash, loading, error, onFlash]);
  const unavailable = (value || []).filter(v => !v.includes('*') && !options.some(o => o.value === v));
  return <>
    <Select id={id} mode="multiple" showSearch allowClear value={value || []} onChange={onChange}
      placeholder={ids.length ? '全部模型' : '先选择上游账户'} disabled={!ids.length && !value?.length}
      loading={!!ids.length && (pending || loading)} options={options}
      notFoundContent={pending || loading ? '加载中…' : '暂无匹配模型'}
      filterOption={(q,o) => o.keywords.includes(q.trim().toLowerCase())} />
    {!pending && !loading && !error && !!unavailable.length &&
      <div style={{color:'#99620b', fontSize:12}}>当前账户未提供，已保留原限制：{unavailable.join('、')}</div>}
    {error && !!ids.length && <Button type="link" onClick={() => setRetry(n => n+1)}>模型加载失败，重试</Button>}
  </>;
}
