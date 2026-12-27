import { DEFAULT_IMAGE_PROMPT } from './imagePrompt';
import GridReveal from './GridReveal';
import { PictureOutlined } from '@ant-design/icons';
import React, { useState, useEffect } from 'react';
import { Alert, Button, Flex, Input, Modal, Segmented, Select, Typography } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import {
  CheckCircleFilled, ClockCircleOutlined, CloseCircleFilled, CompressOutlined, LoadingOutlined,
  MessageOutlined, ReloadOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import { fmtCredits, AppIcon, factorClass, fmtDuration, fmtFactor } from './shared';
import { formatNumber } from './formatters.mjs';
import { api } from './api';
import { ModelIcon } from './Models';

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
  const [state, Icon, status] = running ? ['running', LoadingOutlined,
    reply ? '正在接收响应' : test.connected && !compact ? '已连接，等待回复' : test.status] :
    failure ? ['error', CloseCircleFilled, error ? '模型加载失败' : compact ? '压缩未通过' : '对话失败'] :
      test ? ['success', CheckCircleFilled, compact ? '压缩验证通过' : '对话成功'] :
        ['idle', ClockCircleOutlined, loading ? '加载模型中…' : '等待测试'];
  const metrics = [fmtDuration(test?.duration_ms), test?.tokens > 0 && `${formatNumber(test.tokens)} Token`,
    test?.credits != null && `${fmtCredits(test.credits)} 积分`].filter(Boolean);
  return <Flex className={`probe-result is-${state}`} vertical gap={8}>
    <Flex align="center" justify="space-between" gap={6} wrap role="status">
      <Flex align="center" gap={7} className="probe-status"><Icon aria-hidden />{status}</Flex>
      {test?.duration_ms != null && <Text type="secondary" className="probe-metrics">{metrics.join(' · ')}</Text>}
    </Flex>
    {failure && <Text type="danger" role="alert" className="probe-reply">{failure}</Text>}
    {reply && <div role="log" aria-label="测试结果" className="probe-reply">{reply}</div>}
    {(test?.endpoint || path) && <span className="probe-path">POST {test?.endpoint || path}</span>}
    {!test && !failure && !loading && <Text type="secondary" className="probe-tip">
      {compact ? '验证上下文压缩能力（中转站走原生 Responses Compact，其他平台由网关自动执行智能上下文压缩），不计入对话可用率。' : '发送一次提示词，结果计入最近 60 次对话测试。'}
    </Text>}
  </Flex>;
}

export default function ConnectionTest({ chatPool, imagePool, imageRule, account, app, prompt: fallbackPrompt, stream, outcome, onReset, onStart, onClose,
  catalog, onImageDone, initialModel, onReload, onManageKeys, icons }) {
  const { models: regular = [], hiddenModels = [], imageModels = [], loading = !catalog, error, selected } = catalog || {};
  const [size,setSize] = useState('1024x1024');
  const [quality,setQuality] = useState('low');
  const free = account.profile?.plan_type?.toLowerCase() === 'free';
  const [aspect,setAspect] = useState(null);
  const pick = (pool, fallback) => pool?.length ? pool[Math.floor(Math.random()*pool.length)] : fallback;
  const [prompt] = useState(() => pick(chatPool, fallbackPrompt));
  const [imagePrompt, setImagePrompt] = useState(() => pick(imagePool, imageRule?.prompt || DEFAULT_IMAGE_PROMPT));
  const [composition, setComposition] = useState('自动');
  const [style, setStyle] = useState('自动');
  const [attempt, setAttempt] = useState(0);
  const submittedPrompt = [imagePrompt.trim(), free && composition !== '自动' && '画幅偏好：' + composition,
    free && style !== '自动' && '风格偏好：' + style].filter(Boolean).join('\n');
  const [imageResult, setImageResult] = useState(null);
  const [generating, setGenerating] = useState(false);
  const controller = React.useRef(null);
  useEffect(() => () => controller.current?.abort(), []);
  const [choice, setChoice] = useState(stream?.model || initialModel);
  const [mode, setMode] = useState(stream?.mode || (imageModels.some(m=>m.id===initialModel) ? 'image' : 'regular'));
  const [protocol, setProtocol] = useState(stream?.protocol || (app.id === 'sub2api' ? 'native' : 'legacy'));
  const [input, setInput] = useState(stream?.prompt || prompt);
  const running = stream?.kind === 'test';
  const test = running ? stream : outcome;
  const relay = app.login_mode === 'relay';
  const keys = account.keys?.filter((item) => item.bound) || [];
  const keyCount = Math.max(keys.length, account.key_bound ? 1 : 0);
  const compact = mode === 'compact';
  const path = compact
    ? (relay ? (protocol === 'native' ? '/v1/responses' : '/v1/responses/compact') : '/v1/responses/compact (网关智能压缩)')
    : relay ? '/v1/chat/completions' : '';
  const unsupported = false;
  const isImage = mode === 'image';
  const models = isImage ? imageModels : [...regular,...hiddenModels].filter(m=>m.kind !== 'image' && !/(^|\/)gpt-image-/i.test(m.id));
  const model = models.some((m) => m.id === choice) ? choice : models.find(m=>m.id===(isImage ? imageRule?.model : selected))?.id || models[0]?.id;
  const busy = !!stream || generating;
  const generate = async () => {
    if (busy || submittedPrompt.length > 1000 || !imagePrompt.trim()) return;
    controller.current = new AbortController();
    setAttempt(n => n + 1);
    setAspect(null);
    setGenerating(true);
    setImageResult(null);
    try {
      const result = await api(`/api/accounts/${account.id}/images/generations`, {
        method: 'POST', signal: controller.current.signal, body: { model, prompt: submittedPrompt, ...(!free && {size,quality}) },
      });
      const img = new window.Image();
      img.src = 'data:image/png;base64,' + result.b64_json;
      await img.decode();
      setAspect(img.naturalWidth / img.naturalHeight);
      setImageResult(result);
      onReload?.();
    } catch (e) {
      if (e.name !== 'AbortError') setImageResult({ error: e.message });
    } finally { onImageDone?.(); setGenerating(false); }
  };
  const label = error ? '重新加载模型' : outcome?.error ? '重试' : outcome ? '再次测试' : compact ? '测试压缩' : '开始测试';
  const refreshModels = () => { onReset(); onReload(); };

  return <Modal open centered className="panel-modal connection-test" width={isImage ? 880 : 590} onCancel={onClose}
    title={<Flex align="center" gap={10} className="probe-title"><AppIcon app={app} size={28} />
      <span className="probe-heading">模型连接测试</span>
      <Text type="secondary" ellipsis={{ tooltip: `${app.short} · ${account.name}` }} className="probe-context">{app.short} · {account.name}</Text>
    </Flex>}
    footer={<Flex align="center" justify="space-between" gap={8} className="probe-footer">
      <Button type="text" icon={<ReloadOutlined aria-hidden />} disabled={busy || loading || unsupported} onClick={refreshModels}>刷新模型</Button>
      {unsupported ? <Button onClick={() => setMode('regular')}>返回对话测试</Button> :
        <Button type="primary" loading={running || generating} icon={outcome ? <ReloadOutlined aria-hidden /> : <ThunderboltOutlined aria-hidden />}
          disabled={!running && (busy || loading || (isImage && submittedPrompt.length > 1000) || (!error && (!model || !(isImage ? imagePrompt : input).trim())))}
          onClick={error ? refreshModels : isImage ? generate : () => onStart({ model, mode, prompt: input.trim(), protocol: compact ? protocol : undefined })}>
          {generating ? '生成中' : isImage && !error ? '生成图片' : running ? '测试中' : label}
        </Button>}
    </Flex>}>
    <Flex vertical className="probe-form">
      {<Segmented block aria-label="测试方式" value={mode} options={imageModels.length ? [...modes,{value:'image', label:'生图测试', icon:<PictureOutlined aria-hidden/>}] : modes} disabled={busy}
        onChange={(value) => { setMode(value); setImageResult(null); onReset(); }} />}
      {unsupported ? <Alert type="info" showIcon message={`${app.short} 的当前接口不提供 Responses 压缩`}
        description="Compact 需要支持 Responses 的中转站。请在 Sub2API 或 New API 账户中选择 OpenAI 分组的 API Key 测试。" /> : <>
        {relay && account.key_bound && <Flex align="center" justify="space-between" gap={8} wrap className="probe-field">
          <Text type="secondary">
            已绑定 {keyCount} 个 API Key · 同模型自动选择最低倍率，失败自动切换
          </Text>
          {onManageKeys && <Button type="link" disabled={busy} onClick={onManageKeys}>管理绑定</Button>}
        </Flex>}
        <div className={isImage ? 'image-layout' : 'dialog-layout'}>
        <div className="probe-controls">
        <div className={compact && relay ? 'probe-mode' : undefined}>
          <Flex vertical className="probe-field">
            <label htmlFor="test-model">测试模型</label>
            <Select id="test-model" showSearch value={isImage ? model : test?.model || model} loading={loading} placeholder="选择模型"
              disabled={busy || loading || !!error} virtual={false} onChange={(value) => { setChoice(value); setImageResult(null); onReset(); }}
              prefix={model && <ModelIcon {...{ app, icons }} model={models.find((item) => item.id === model) || { id: model }} />}
              optionRender={({ data }) => <Flex align="center" gap={8}>
                <ModelIcon app={app} icons={icons} model={data.model} /><Text ellipsis>{data.label}</Text>
                {data.model.multiplier != null && <span className={`factor-text ${factorClass(data.model.multiplier)}`}>{fmtFactor(data.model.multiplier)}</span>}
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
        {isImage ? <Flex vertical className="probe-field" gap={10}>
          {free ? <>
            <label>画幅偏好</label>
            <Segmented block aria-label="画幅偏好" disabled={busy} value={composition}
              options={['自动','方形 1:1','横向 3:2','竖向 2:3']}
              onChange={v=>{setComposition(v);setImageResult(null)}} />
            <label htmlFor="image-style">风格偏好</label>
            <Select id="image-style" disabled={busy} value={style}
              options={['自动','摄影','电影感','插画','水彩','油画','三维渲染'].map(value=>({value,label:value}))}
              onChange={v=>{setStyle(v);setImageResult(null)}} />
          </> : <>
            <label>图片尺寸</label>
            <Select aria-label="图片尺寸" disabled={busy} value={size} onChange={v=>{setSize(v);setImageResult(null)}}
              options={['1024x1024','1536x1024','1024x1536'].map(value=>({value,label:value.replace('x',' × ')}))}/>
            <label>画质</label>
            <Segmented block aria-label="画质" disabled={busy} value={quality} onChange={v=>{setQuality(v);setImageResult(null)}}
              options={['low','medium','high'].map((value,i)=>({value,label:['低','中','高'][i]}))}/>
          </>}
          <label htmlFor="image-prompt">图片描述</label>
          <Input.TextArea id="image-prompt" value={imagePrompt} disabled={busy} maxLength={1000}
            rows={7} onChange={e => { setImagePrompt(e.target.value); setImageResult(null); }} />
          {submittedPrompt.length > 1000 && <Text type="danger">含偏好共 {submittedPrompt.length} 字，最多 1000 字</Text>}
          {imageResult?.error && <Alert type="error" showIcon message={imageResult.error} />}
          {imageResult?.quote && <Text type="secondary">试算 · {imageResult.quote.amount_od == null ? '待核价' : imageResult.quote.amount_od + ' OD币'}</Text>}
        </Flex> : <>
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
        </div>
        {isImage && <div className="image-stage" aria-live="polite">
          <GridReveal key={attempt} className="probe-grid" alt="生图测试结果"
            aspect={aspect || 1} style={{width:'min(100%, ' + (100*(aspect || 1)) + 'cqh)'}}
            src={imageResult?.b64_json ? 'data:image/png;base64,'+imageResult.b64_json : null} />

          {imageResult?.b64_json && <a download="preview.png" href={'data:image/png;base64,'+imageResult.b64_json}>下载原图</a>}
        </div>}
        </div>
      </>}
    </Flex>
  </Modal>;
}
