import LoadingIcon from './LoadingIcon';
import React, { useState } from 'react';
import { App as AntApp, Button, Flex, Input, Select, Space, Typography, Upload } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { AppstoreOutlined, ReloadOutlined, SearchOutlined, UploadOutlined } from '@ant-design/icons';
import { brandFor, brandImage, brands, modelIcon, modelKey } from './modelIcons';
import { AppLabel } from './shared';

const options = Object.entries(brands).map(([value, label]) => ({ value, label }));
const preview = (src) => <LoadingIcon className="model-icon" src={src} size={23} />;

export async function readIcon(file) {
  if (!['image/png', 'image/jpeg', 'image/webp', 'image/svg+xml'].includes(file.type) || file.size > 2_000_000) {
    throw new Error('请使用小于 2 MB 的 PNG、JPG、WebP 或 SVG 文件');
  }
  const image = new Image();
  image.src = URL.createObjectURL(file);
  try {
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 96;
    const ratio = 96 / Math.max(image.naturalWidth, image.naturalHeight);
    const width = image.naturalWidth * ratio;
    const height = image.naturalHeight * ratio;
    canvas.getContext('2d').drawImage(image, (96 - width) / 2, (96 - height) / 2, width, height);
    return canvas.toDataURL('image/png');
  } finally { URL.revokeObjectURL(image.src); }
}

export default function IconSettings({ accounts, apps, catalogs, value = {}, onChange }) {
  const { message } = AntApp.useApp();
  const [scope, setScope] = useState('brands');
  const [query, setQuery] = useState('');
  const [editKey, setEditKey] = useState(null);
  const app = apps.find((a) => a.id === scope);
  const records = new Map();
  for (const a of accounts) {
    if (a.app !== scope) continue;
    for (const m of catalogs[a.id]?.models || []) records.set(m.id, m);
  }
  const choices = [
    { value: 'brands', label: <span className="entity-opt"><AppstoreOutlined aria-hidden /><span>全部厂商</span></span> },
    ...apps.filter((a) => accounts.some((it) => it.app === a.id))
      .map((a) => ({ value: a.id, label: <AppLabel app={a} size={18} /> })),
  ];
  const rows = app ? [...records.values()].map((model) => ({
    key: modelKey(app, model), name: model.name || model.id, id: model.id, family: brandFor(model), src: modelIcon(app, model, value),
  })) : options.map(({ value: id, label }) => {
    const key = `brand:${id}`;
    return { key, name: label, id, family: id, src: value[key]?.startsWith('data:') ? value[key] : brandImage(value[key] || id) };
  });
  const filtered = rows.filter((row) => `${row.name} ${row.id} ${row.family || ''}`.toLowerCase().includes(query.trim().toLowerCase()));
  const edit = (key, icon) => { onChange({ ...value, [key]: icon }); setEditKey(null); };
  return <Flex vertical gap={12}>
    <Flex gap={8} wrap>
      <Select value={scope} options={choices} aria-label="图标适用范围" className="icon-scope" onChange={(v) => {
        setScope(v); setQuery(''); setEditKey(null);
      }} />
      <Input allowClear value={query} onChange={(e) => setQuery(e.target.value)} className="icon-search"
        aria-label="搜索模型或厂商" prefix={<SearchOutlined aria-hidden />} placeholder="搜索模型或厂商" />
    </Flex>
    <div className="icon-rows">
      {filtered.map((row) => <Flex key={row.key} gap={10} className="icon-row" align="center" wrap>
        {preview(row.src)}
        <Flex flex={1} vertical className="icon-title">
          <Typography.Text ellipsis={{ tooltip: row.id }}>{row.name}</Typography.Text>
          {app && <Typography.Text type="secondary" ellipsis>{row.id}</Typography.Text>}
        </Flex>
        <Space size={2}>
          <Button type="link" size="small" onClick={() => setEditKey(editKey === row.key ? null : row.key)}>
            {editKey === row.key ? '收起' : '更换'}
          </Button>
          <Upload accept="image/png,image/jpeg,image/webp,image/svg+xml" showUploadList={false} beforeUpload={async (file) => {
            try { edit(row.key, await readIcon(file)); } catch (e) { message.error(e.message); }
            return Upload.LIST_IGNORE;
          }}>
            <Tooltip title="上传图标"><Button aria-label={`上传 ${row.name} 图标`} type="text" size="small" icon={<UploadOutlined aria-hidden />} /></Tooltip>
          </Upload>
          {value[row.key] && <Tooltip title="恢复默认"><Button type="text" size="small" aria-label={`恢复 ${row.name} 默认图标`}
            onClick={() => edit(row.key, '')} icon={<ReloadOutlined aria-hidden />} /></Tooltip>}
        </Space>
        {editKey === row.key && <Select showSearch virtual={false} optionFilterProp="label" aria-label={`更换 ${row.name} 图标`}
          className="icon-choice" placeholder="选择图标" onChange={(icon) => edit(row.key, icon)}
          options={app ? [{ value: 'app', label: '应用图标' }, ...options] : options}
          optionRender={({ data }) => <Flex gap={9} align="center">{preview(data.value === 'app' ? app.icon : brandImage(data.value))}{data.label}</Flex>} />}
      </Flex>)}
      {!filtered.length && <Typography.Text type="secondary">暂无匹配项</Typography.Text>}
    </div>
  </Flex>;
}
