import React, { useEffect, useRef, useState } from 'react';
import { Button, ConfigProvider, Flex, Form, Modal, Select, Tag, Tooltip, Typography } from 'antd';
import {
  CaretRightOutlined, CheckOutlined, CloseOutlined, CommentOutlined,
  LoadingOutlined, ReloadOutlined, SyncOutlined,
} from '@ant-design/icons';
import { AppIcon, fmtDuration, Region } from './shared';
import { ModelIcon } from './Models';

const { Text } = Typography;
const theme = {
  token: { colorPrimary: '#078375', controlHeight: 40, borderRadius: 10 },
  components: {
    Select: { optionSelectedBg: '#ecf8f6', optionSelectedColor: '#006c61' },
    Button: { primaryShadow: 'none' },
  },
};

function TestLog({ name, test, running, error, loading }) {
  const log = useRef(null);
  const follow = useRef(true);
  const response = test?.text || test?.response;
  useEffect(() => { if (running) follow.current = true; }, [running]);
  useEffect(() => {
    if (follow.current) log.current.scrollTop = log.current.scrollHeight;
  }, [test, loading, error]);

  return <div className="test-log" ref={log} role="log" aria-label="连接测试日志" tabIndex={0}
    onScroll={({ currentTarget: node }) => {
      follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 12;
    }}>
    {!test ? (
      error ? <div className="log-error">{error}</div> :
        <div>{loading ? '正在加载模型…' : '等待开始测试'}</div>
    ) : <>
      {running && <div className="log-pending"><LoadingOutlined aria-hidden /> {response ? '接收响应中…' : '连接 API 中…'}</div>}
      <div className="log-info">开始测试账号：{name}</div>
      {(test.connected || response) && <div className="log-success">已连接到 API</div>}
      {test.model && <div className="log-path">使用模型：{test.model}</div>}
      <div>发送测试消息：{JSON.stringify(test.prompt)}</div>
      {test.endpoint && <div className="log-path">{running ? `正在通过 ${test.endpoint} 测试连接` :
        test.error ? `请求接口：${test.endpoint}` : `已通过 ${test.endpoint} 验证`}</div>}
      {response && <><div className="log-pending">响应：</div><div className="log-reply">{response}</div></>}
      {test.error && <div className="log-error">{test.error}</div>}
      {!running && <div className={`log-result ${test.error ? 'log-error' : 'log-success'}`}>
        {test.error ? <><CloseOutlined aria-hidden /> 测试失败</> : <><CheckOutlined aria-hidden /> 测试完成</>}
        {test.duration_ms != null && ` · ${fmtDuration(test.duration_ms)}`}
      </div>}
    </>}
  </div>;
}

export default function ConnectionTest({ account, app, prompt, stream, outcome, onReset, onStart, onClose,
  catalog, initialModel, onReload, icons }) {
  const { models = [], loading = !catalog, error, selected } = catalog || {};
  const [choice, setChoice] = useState(stream?.model || initialModel);
  const preferred = choice || account.profile?.selected_model;
  const model = models.some((m) => m.id === preferred) ? preferred : selected || models[0]?.id;
  const [mode, setMode] = useState(stream?.mode || 'regular');
  const running = stream?.kind === 'test';
  const test = running ? stream : outcome;
  const relay = app.login_mode === 'relay';
  const busy = !!stream || loading;

  function reload() {
    onReset();
    onReload();
  }

  const [color, status] = running ? ['processing', '测试中'] : test?.error || error ? ['error', '失败'] :
    test ? ['success', '已通过'] : loading ? ['default', '加载中'] : ['default', '待测试'];
  const label = running ? '测试中…' : error || outcome ? '重试' : '开始测试';
  const modes = [{ value: 'regular', label: '常规请求' },
    { value: 'compact', label: 'Compact 探测', disabled: !relay, title: relay ? 'Compact 探测' : '仅适用于兼容的中转站' }];
  const currentPrompt = test?.prompt || prompt;
  return <ConfigProvider theme={theme}>
    <Modal open centered title="测试账号连接" width={510} className="connection-test" onCancel={onClose}
      footer={<Flex justify="end" gap={10}>
        <Button onClick={onClose}>关闭</Button>
        <Button type="primary" className={outcome && !running ? 'test-again' : undefined}
          loading={running} disabled={!running && (busy || (!error && !model))}
          icon={error || outcome ? <SyncOutlined aria-hidden /> : <CaretRightOutlined aria-hidden />}
          onClick={error ? reload : () => onStart({ model, mode })}>{label}</Button>
      </Flex>}>
      <Flex vertical className="test-content">
        <Flex className="test-account" align="center" gap={12}>
          <AppIcon app={app} size={40} />
          <Flex vertical flex={1} className="test-identity">
            <Text strong ellipsis={{ tooltip: account.name }}>{account.name}</Text>
            <Flex align="center" gap={6}><Text type="secondary" ellipsis>{app.short}</Text><Region app={app} /></Flex>
          </Flex>
          <Tag color={color} bordered={false}>{status}</Tag>
        </Flex>
        <Form layout="vertical" component="div" requiredMark={false}>
          <Form.Item label="选择测试模型" htmlFor="test-model" className="model-field">
            <Select id="test-model" showSearch loading={loading} value={test?.model || model}
              placeholder="选择测试模型" disabled={busy || !!error} onChange={(value) => { setChoice(value); onReset(); }} virtual={false}
              optionRender={({ data }) => <Flex align="center" gap={8}>
                <ModelIcon app={app} icons={icons} model={data.model} /><Text ellipsis>{data.label}</Text>
                {!relay && data.model.multiplier != null && <Text type="secondary">{data.model.multiplier}×</Text>}
              </Flex>}
              filterOption={(q, item) => `${item.label} ${item.value}`.toLowerCase().includes(q.toLowerCase())}
              options={models.map((m) => ({ value: m.id, label: m.name || m.id, title: m.id, model: m }))} />
          </Form.Item>
          <Form.Item label="测试模式" htmlFor="test-mode">
            <Select id="test-mode" value={mode} options={modes} virtual={false} disabled={busy}
              onChange={(value) => { setMode(value); onReset(); }} />
          </Form.Item>
        </Form>
        <TestLog name={account.name} test={test} running={running} error={error} loading={loading} />
        <Flex justify="space-between" align="center" gap={10} className="test-meta">
          <Tooltip title="刷新模型列表"><Button type="text" size="small" disabled={busy} onClick={reload}
            icon={<ReloadOutlined aria-hidden />} aria-label="刷新模型列表">刷新模型</Button></Tooltip>
          <Text type="secondary" ellipsis={{ tooltip: currentPrompt }}><CommentOutlined aria-hidden /> 提示词：{JSON.stringify(currentPrompt)}</Text>
        </Flex>
      </Flex>
    </Modal>
  </ConfigProvider>;
}
