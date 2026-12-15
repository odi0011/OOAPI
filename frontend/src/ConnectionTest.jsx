import React, { useEffect, useRef, useState } from 'react';
import { Alert, App as AntApp, Button, Flex, Input, Modal, Segmented, Select, Tooltip, Typography } from 'antd';
import {
  CheckCircleFilled, ClockCircleOutlined, CloseCircleFilled, CompressOutlined, LoadingOutlined,
  MessageOutlined, ReloadOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import { AppIcon, fmtDuration } from './shared';
import { ModelIcon } from './Models';
import { api } from './api';

const { Text } = Typography;
const modes = [
  { value: 'regular', label: '对话测试', icon: <MessageOutlined aria-hidden /> },
  { value: 'compact', label: 'Compact 压缩', icon: <CompressOutlined aria-hidden /> },
];
const protocols = [
  { value: 'native', label: '原生流式 v2' },
  { value: 'legacy', label: '独立接口 v1' },
];

function ProbeResult({ running, test, compact, error, loading, path }) {
  const reply = test?.text || test?.response;
  const failure = test?.error || error;
  const ref = useRef(null);
  const follow = useRef(true);
  useEffect(() => { if (running) follow.current = true; }, [running]);
  useEffect(() => {
    if (follow.current && ref.current) ref.current.scrollTop = ref.current.scrollHeight;
  }, [reply]);
  const [state, Icon, status] = running ? ['running', LoadingOutlined,
    reply ? '正在接收响应' : test.connected && !compact ? '已连接，等待回复' : test.status] :
    failure ? ['error', CloseCircleFilled, error ? '模型加载失败' : compact ? '压缩未通过' : '对话失败'] :
      test ? ['success', CheckCircleFilled, compact ? '压缩验证通过' : '对话成功'] :
        ['idle', ClockCircleOutlined, loading ? '加载模型中…' : '等待测试'];
  const metrics = [fmtDuration(test?.duration_ms), test?.tokens > 0 && `${test.tokens.toLocaleString()} Token`,
    test?.credits != null && `${test.credits} 积分`].filter(Boolean);
  return <Flex className={`probe-result is-${state}`} vertical gap={8}>
    <Flex align="center" justify="space-between" gap={6} wrap role="status">
      <Flex align="center" gap={7} className="probe-status"><Icon aria-hidden />{status}</Flex>
      {test?.duration_ms != null && <Text type="secondary" className="probe-metrics">{metrics.join(' · ')}</Text>}
    </Flex>
    {failure && <Text type="danger" role="alert" className="probe-reply">{failure}</Text>}
    {reply && <div ref={ref} role="log" aria-label="测试结果" tabIndex={0} className="probe-reply"
      onScroll={({ currentTarget: el }) => { follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 20; }}>{reply}</div>}
    {(test?.endpoint || path) && <span className="probe-path">POST {test?.endpoint || path}</span>}
    {!test && !failure && !loading && <Text type="secondary" className="probe-tip">
      {compact ? '验证上下文压缩能力（中转站走原生 Responses Compact，其他平台由网关自动执行智能上下文压缩），不计入对话可用率。' : '发送一次提示词，结果计入最近 60 次对话测试。'}
    </Text>}
  </Flex>;
}

export default function ConnectionTest({ account, app, prompt, stream, outcome, onReset, onStart, onClose,
  catalog, initialModel, onReload, onRefresh, onManageKeys, canUpdate, icons }) {
  const { message } = AntApp.useApp();
  const { models = [], loading = !catalog, error, selected } = catalog || {};
  const [choice, setChoice] = useState(stream?.model || initialModel);
  const [mode, setMode] = useState(stream?.mode || 'regular');
  const [protocol, setProtocol] = useState(stream?.protocol || (app.id === 'sub2api' ? 'native' : 'legacy'));
  const [input, setInput] = useState(stream?.prompt || prompt);
  const [switching, setSwitching] = useState(false);
  const running = stream?.kind === 'test';
  const test = running ? stream : outcome;
  const relay = app.login_mode === 'relay';
  const keys = account.keys?.filter((item) => item.bound) || [];
  const current = keys.find((item) => item.active);
  const compact = mode === 'compact';
  const path = compact
    ? (relay ? (protocol === 'native' ? '/v1/responses' : '/v1/responses/compact') : '/v1/responses/compact (网关智能压缩)')
    : relay ? '/v1/chat/completions' : '';
  const unsupported = false;
  const model = models.some((m) => m.id === choice) ? choice : selected || models[0]?.id;
  const busy = !!stream || switching;
  const label = error ? '重新加载模型' : outcome?.error ? '重试' : outcome ? '再次测试' : compact ? '测试压缩' : '开始测试';
  const refreshModels = () => { onReset(); onReload(); };

  async function switchKey(id) {
    setSwitching(true);
    try {
      await api(`/api/accounts/${account.id}/relay-keys`, { method: 'POST', body: { active_key_id: id } });
      setChoice(undefined);
      onReset();
      await onRefresh();
      await onReload(true);
    } catch (err) { message.error(err.message); }
    finally { setSwitching(false); }
  }

  return <Modal open centered className="panel-modal connection-test" width={590} onCancel={onClose}
    title={<Flex align="center" gap={10} className="probe-title"><AppIcon app={app} size={28} />
      <span className="probe-heading">模型连接测试</span>
      <Text type="secondary" ellipsis={{ tooltip: `${app.short} · ${account.name}` }} className="probe-context">{app.short} · {account.name}</Text>
    </Flex>}
    footer={<Flex align="center" justify="space-between" gap={8} className="probe-footer">
      <Button type="text" icon={<ReloadOutlined aria-hidden />} disabled={busy || loading || unsupported} onClick={refreshModels}>刷新模型</Button>
      {unsupported ? <Button onClick={() => setMode('regular')}>返回对话测试</Button> :
        <Button type="primary" loading={running} icon={outcome ? <ReloadOutlined aria-hidden /> : <ThunderboltOutlined aria-hidden />}
          disabled={!running && (busy || loading || (!error && (!model || !input.trim())))}
          onClick={error ? refreshModels : () => onStart({ model, mode, prompt: input.trim(), protocol: compact ? protocol : undefined })}>
          {running ? '测试中' : label}
        </Button>}
    </Flex>}>
    <Flex vertical className="probe-form">
      <Segmented block aria-label="测试方式" value={mode} options={modes} disabled={busy}
        onChange={(value) => { setMode(value); onReset(); }} />
      {unsupported ? <Alert type="info" showIcon message={`${app.short} 的当前接口不提供 Responses 压缩`}
        description="Compact 需要支持 Responses 的中转站。请在 Sub2API 或 New API 账户中选择 OpenAI 分组的 Key 测试。" /> : <>
        {relay && account.checkin_supported && <Flex vertical className="probe-field">
          <Flex justify="space-between" align="center"><label htmlFor="test-key">当前 Key</label>
            {onManageKeys && <Button type="link" disabled={busy} onClick={onManageKeys}>管理绑定</Button>}</Flex>
          <Select id="test-key" value={current?.id} placeholder={account.key_bound ? account.credential_hint : '未绑定 Key'}
            loading={switching} disabled={busy || !canUpdate || keys.length < 2} onChange={switchKey} virtual={false}
            options={keys.map((item) => ({ value: item.id, label: [item.name, item.platform || item.group, item.hint,
              item.multiplier != null && `${item.multiplier}×`].filter(Boolean).join(' · ') }))} />
          {compact && current?.platform && current.platform !== 'openai' && <Text type="secondary" className="probe-hint">
            当前为 {current.platform} 分组，建议切换到支持 Responses 的 OpenAI 分组。
          </Text>}
        </Flex>}
        <div className={compact && relay ? 'probe-mode' : undefined}>
          <Flex vertical className="probe-field">
            <label htmlFor="test-model">测试模型</label>
            <Select id="test-model" showSearch value={test?.model || model} loading={loading} placeholder="选择模型"
              disabled={busy || loading || !!error} virtual={false} onChange={(value) => { setChoice(value); onReset(); }}
              prefix={model && <ModelIcon {...{ app, icons }} model={models.find((item) => item.id === model) || { id: model }} />}
              optionRender={({ data }) => <Flex align="center" gap={8}>
                <ModelIcon app={app} icons={icons} model={data.model} /><Text ellipsis>{data.label}</Text>
                {!relay && data.model.multiplier != null && <Text type="secondary">{data.model.multiplier}×</Text>}
              </Flex>}
              filterOption={(q, item) => `${item.label} ${item.value}`.toLowerCase().includes(q.toLowerCase())}
              options={models.map((m) => ({ value: m.id, label: m.name || m.id, title: m.id, model: m }))} />
          </Flex>
          {compact && relay && <Flex vertical className="probe-field">
            <label htmlFor="test-protocol">压缩协议</label>
            <Select id="test-protocol" options={protocols} virtual={false} disabled={busy} value={protocol}
              onChange={(value) => { setProtocol(value); onReset(); }} />
          </Flex>}
        </div>
        <Flex vertical className="probe-field">
          <Flex justify="space-between" align="center"><label htmlFor="test-input">本次提示词</label>
            {input !== prompt && <Tooltip title={prompt}><Button type="link" disabled={busy}
              onClick={() => { setInput(prompt); onReset(); }}>恢复默认</Button></Tooltip>}
          </Flex>
          <Input.TextArea id="test-input" autoSize={{ minRows: 1, maxRows: 4 }} value={input} maxLength={1000}
            status={!input.trim() ? 'error' : undefined} aria-invalid={!input.trim()} disabled={busy}
            onChange={(event) => { setInput(event.target.value); onReset(); }} />
          {!input.trim() && <Text type="danger" role="alert">请输入测试提示词</Text>}
        </Flex>
        <ProbeResult {...{ test, running, compact, error, loading, path }} />
      </>}
    </Flex>
  </Modal>;
}
