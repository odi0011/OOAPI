import React, { useMemo, useState } from 'react';
import { App as AntApp, Button, Flex, Input, Select, Space, Typography, Upload } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { ReloadOutlined, SearchOutlined, UploadOutlined } from '@ant-design/icons';
import LoadingIcon from './LoadingIcon';
import { readIcon } from './IconSettings';
import { CLIENT_CATALOG, CLIENT_CATEGORIES, clientIcon, clientImage } from './clientIcons';

const preview = (src) => <LoadingIcon className="model-icon" src={src} size={23} />;

const iconOptions = CLIENT_CATALOG.map((item) => ({ value: item.id, label: item.name }));

export default function ClientIconSettings({ value = {}, onChange }) {
  const { message } = AntApp.useApp();
  const [category, setCategory] = useState('all');
  const [query, setQuery] = useState('');
  const [editKey, setEditKey] = useState(null);

  const categoryOptions = useMemo(() => {
    const counts = {};
    for (const item of CLIENT_CATALOG) {
      counts[item.category] = (counts[item.category] || 0) + 1;
    }
    return Object.entries(CLIENT_CATEGORIES).map(([key, label]) => ({
      value: key,
      label: `${label} (${key === 'all' ? CLIENT_CATALOG.length : counts[key] || 0})`,
    }));
  }, []);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return CLIENT_CATALOG.filter((item) => {
      if (category !== 'all' && item.category !== category) return false;
      if (!q) return true;
      return `${item.name} ${item.id} ${item.aliases || ''}`.toLowerCase().includes(q);
    });
  }, [category, query]);

  const edit = (key, icon) => {
    onChange({ ...value, [key]: icon });
    setEditKey(null);
  };

  return (
    <Flex vertical gap={12}>
      <Flex gap={8} wrap>
        <Select
          value={category}
          options={categoryOptions}
          aria-label="客户端分类"
          className="icon-scope"
          onChange={(v) => {
            setCategory(v);
            setQuery('');
            setEditKey(null);
          }}
        />
        <Input
          allowClear
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          className="icon-search"
          aria-label="搜索客户端名称或 ID"
          prefix={<SearchOutlined aria-hidden />}
          placeholder="搜索客户端名称或 ID"
        />
      </Flex>
      <div className="icon-rows client-icon-rows">
        {filtered.map((row) => {
          const src = clientIcon(row.id, value);
          return (
            <Flex key={row.id} gap={10} className="icon-row" align="center" wrap>
              {preview(src)}
              <Flex flex={1} vertical className="icon-title">
                <Typography.Text ellipsis={{ tooltip: row.id }}>{row.name}</Typography.Text>
                <Typography.Text type="secondary" ellipsis>{row.id}</Typography.Text>
              </Flex>
              <Space size={2}>
                <Button type="link" size="small" onClick={() => setEditKey(editKey === row.id ? null : row.id)}>
                  {editKey === row.id ? '收起' : '更换'}
                </Button>
                <Upload
                  accept="image/png,image/jpeg,image/webp,image/svg+xml"
                  showUploadList={false}
                  beforeUpload={async (file) => {
                    try { edit(row.id, await readIcon(file)); } catch (e) { message.error(e.message); }
                    return Upload.LIST_IGNORE;
                  }}
                >
                  <Tooltip title="上传图标">
                    <Button aria-label={`上传 ${row.name} 图标`} type="text" size="small" icon={<UploadOutlined aria-hidden />} />
                  </Tooltip>
                </Upload>
                {value[row.id] && (
                  <Tooltip title="恢复默认">
                    <Button
                      type="text"
                      size="small"
                      aria-label={`恢复 ${row.name} 默认图标`}
                      onClick={() => edit(row.id, '')}
                      icon={<ReloadOutlined aria-hidden />}
                    />
                  </Tooltip>
                )}
              </Space>
              {editKey === row.id && (
                <Select
                  showSearch
                  optionFilterProp="label"
                  aria-label={`更换 ${row.name} 图标`}
                  className="icon-choice"
                  placeholder="选择客户端图标"
                  onChange={(icon) => edit(row.id, icon)}
                  options={iconOptions}
                  optionRender={({ data }) => (
                    <Flex gap={9} align="center">
                      {preview(clientImage(data.value))}
                      {data.label}
                    </Flex>
                  )}
                />
              )}
            </Flex>
          );
        })}
        {!filtered.length && <Typography.Text type="secondary">暂无匹配项</Typography.Text>}
      </div>
    </Flex>
  );
}
