import React, { useCallback, useEffect, useState } from 'react';
import {
  Alert, App as AntApp, Button, Collapse, Flex, Input, Popconfirm, Spin, Switch, Tag, Typography,
} from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import { api } from './api';

export default function OpenAIDotPanel({ account, onRefresh, disabled = false }) {
  const { message } = AntApp.useApp();
  const [info, setInfo] = useState(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [showUrl, setShowUrl] = useState(false);
  const enabled = Boolean(info?.enabled);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const result = await api(`/api/accounts/${account.id}/dot`);
      setInfo(result);
      setError('');
    } catch (err) {
      setInfo(null);
      setError(err.message || 'Dot 连接状态读取失败');
    } finally {
      setLoading(false);
    }
  }, [account.id]);

  useEffect(() => { load(); }, [load, account.profile?.dots_enabled]);

  async function toggle(checked) {
    if (busy || disabled) return;
    setBusy('toggle');
    try {
      await api(`/api/accounts/${account.id}`, { method: 'PATCH', body: { dots_enabled: checked } });
      message.success(checked ? '已启用 Dot 模型，请连接 ChatGPT Dot' : '已停用 Dot 模型，旧连接器已失效');
      await load();
      onRefresh?.();
    } catch (err) {
      message.error(err.message);
    } finally {
      setBusy('');
    }
  }

  async function rotate() {
    if (busy || disabled) return;
    setBusy('rotate');
    try {
      const result = await api(`/api/accounts/${account.id}/dot/rotate`, { method: 'POST' });
      setInfo(result);
      setShowUrl(false);
      message.success('已重新生成接入地址，请在 ChatGPT 中重新添加连接器');
      onRefresh?.();
    } catch (err) {
      message.error(err.message);
    } finally {
      setBusy('');
    }
  }

  const subscription = info?.subscription || {};
  const lastEvent = info?.last_event;
  const status = enabled
    ? (subscription.active
      ? <Alert type="success" showIcon message={`Dot 已订阅任务事件${subscription.expires_at ? ` · 有效至 ${subscription.expires_at.replace('T', ' ').replace('Z', ' UTC')}` : ''}`}
          description={`模型 ID 为 dot，调用会记录在账户「${account.name}」下并参与网关调度。事件订阅到期后需要让 Dot 重新订阅。`} />
      : <Alert type="warning" showIcon message="Dot 尚未连接或未订阅任务事件"
          description="请先在 ChatGPT Plugins → Add → Create custom MCP server 中添加下方接入地址（选择无 OAuth 鉴权），再让 Dot 订阅 task.available 事件并粘贴指令。" />)
    : <Alert type="info" showIcon message="Dot 模型未启用"
        description="启用后会在该 OpenAI 账户的模型目录中增加 dot 模型，并生成仅用于 ChatGPT MCP 连接器的接入地址。" />;

  return <Flex vertical gap={10} className="openai-dot-panel">
    <Flex align="center" justify="space-between" gap={12} wrap>
      <Flex align="center" gap={8} wrap>
        <Typography.Text strong>Dot 模型</Typography.Text>
        {enabled ? <Tag color="blue">dot</Tag> : <Tag>未启用</Tag>}
        {enabled && subscription.active && <Tag color="success">已连接订阅</Tag>}
      </Flex>
      <Flex align="center" gap={8}>
        {loading && <Spin size="small" />}
        {enabled && (
          <Button size="small" icon={<ReloadOutlined aria-hidden />} loading={busy === 'rotate'}
            disabled={disabled || !!busy} onClick={() => setShowUrl((v) => !v)}>
            {showUrl ? '隐藏接入地址' : '接入地址'}
          </Button>
        )}
        {enabled && (
          <Popconfirm title="重新生成 Dot 接入地址？" description="旧地址会立即失效，正在排队或运行的任务会被取消。"
            okText="重新生成" cancelText="取消" onConfirm={rotate} disabled={disabled || !!busy}>
            <Button size="small" danger loading={busy === 'rotate'} disabled={disabled || !!busy}>重置地址</Button>
          </Popconfirm>
        )}
        <Switch checked={enabled} loading={busy === 'toggle'} disabled={disabled || !!busy || (loading && !info)}
          onChange={toggle} aria-label="启用 Dot 模型" checkedChildren="启用" unCheckedChildren="停用" />
      </Flex>
    </Flex>
    {error && <Alert type="error" showIcon message={error}
      action={<Button size="small" onClick={load}>重试</Button>} />}
    {!error && status}
    {enabled && showUrl && info?.mcp_url && <>
      <Alert type="warning" showIcon message="接入地址包含 Dot 访问令牌，请勿分享或提交到公开仓库"
        description="仅粘贴到 ChatGPT 的自定义 MCP 连接器；可在本页随时重置地址使旧地址失效。" />
      <Input.TextArea readOnly value={info.mcp_url} autoSize={{ minRows: 2, maxRows: 4 }}
        aria-label="Dot MCP 接入地址" spellCheck={false} />
      <Flex gap={8} wrap align="center">
        <Typography.Text copyable={{ text: info.mcp_url }}>复制接入地址</Typography.Text>
        {subscription.active && <Typography.Text type="secondary">已收到 {subscription.count} 个 task.available 订阅</Typography.Text>}
        {typeof info.pending_tasks === 'number' && <Typography.Text type="secondary">队列任务 {info.pending_tasks}</Typography.Text>}
      </Flex>
      {lastEvent && <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        最近事件投递：{lastEvent.status} · HTTP {lastEvent.http_status || '—'}{lastEvent.failure ? ` · ${lastEvent.failure}` : ''} · {lastEvent.updated_at?.replace('T', ' ').replace('Z', ' UTC')}
      </Typography.Text>}
    </>}
    {enabled && info?.instructions && <Collapse size="small" items={[{
      key: 'setup',
      label: '连接 ChatGPT Dot 的步骤与指令',
      children: <Flex vertical gap={8}>
        <Typography.Text>1. 在 ChatGPT 打开 Plugins → Add → Create custom MCP server，名称任意，Endpoint 填上方接入地址，鉴权方式选择 No authentication（无 OAuth）。</Typography.Text>
        <Typography.Text>2. 连接成功后，让 Dot 订阅 <Typography.Text code>task.available</Typography.Text> 事件，队列为 <Typography.Text code>dot</Typography.Text>。</Typography.Text>
        <Typography.Text>3. 把下面这段指令粘贴给 Dot。请求只会进入此账户的队列；Dot 的回答会按文本返回，不支持图片和工具调用。</Typography.Text>
        <Input.TextArea readOnly value={info.instructions} autoSize={{ minRows: 5, maxRows: 12 }} spellCheck={false} />
        <Typography.Text copyable={{ text: info.instructions }}>复制 Dot 指令</Typography.Text>
      </Flex>,
    }]} />}
  </Flex>;
}
