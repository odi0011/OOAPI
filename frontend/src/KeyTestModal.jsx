import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, App, Button, Flex, Input, Modal, Segmented, Select, Skeleton, Typography,
} from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import {
  CheckCircleFilled, ClockCircleOutlined, CloseCircleFilled, CompressOutlined, CopyOutlined,
  LoadingOutlined, MessageOutlined, PictureOutlined, ReloadOutlined, StopOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import {
  AudioLines, Brain, FileText, Image as ImageGlyph, Minimize2, Video, Wrench,
} from 'lucide-react';
import GridReveal from './GridReveal';
import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import { api } from './api';
import { fmtDuration, fmtOD } from './shared';

const { Text } = Typography;

const DEFAULT_CHAT_PROMPT = '你好，请用一句话回复确认连接正常。';
const DEFAULT_COMPACT_PROMPT = '用户：我们正在联调 ODAI 统一网关，已配置好 API Key 和分组路由，准备验证上下文压缩接口。\n助手：收到，请确认需要保留的关键配置与待验证项目。\n用户：保留当前分组路由、模型参数规范以及流式/压缩端点检查结果，请输出压缩后的上下文摘要。';
const DEFAULT_IMAGE_PROMPT = 'A minimalist glass prism refracting soft azure and amber light on a clean matte off-white studio surface, crisp studio lighting';

const EFFORT_LABELS = {
  none: 'none · 关闭',
  minimal: 'minimal · 极低',
  low: 'low · 低',
  medium: 'medium · 中',
  high: 'high · 高',
  xhigh: 'xhigh · 极高',
  max: 'max · 最高',
  ultra: 'ultra · 超高',
};

function fmtCtx(n) {
  if (!n || n <= 0) return '—';
  if (n >= 1000000) {
    const m = n / 1000000;
    return `${Number.isInteger(m) ? m : m.toFixed(1)}M`;
  }
  if (n >= 1000) {
    const k = Math.round(n / 1000);
    return `${k}K`;
  }
  return String(n);
}

function fmtPriceSummary(pricing) {
  if (!pricing) return { main: '—', tip: '暂无参考报价' };
  if (pricing.mode === 'per_call') {
    if (pricing.per_call_od == null) return { main: '待核价', tip: '暂未配置按次单价' };
    return { main: `${fmtOD(pricing.per_call_od)} OD/张`, tip: `按成功出图计费 · ${fmtOD(pricing.per_call_od)} OD币 / 张` };
  }
  const inp = pricing.input_per_m;
  const out = pricing.output_per_m;
  if (inp == null && out == null) return { main: '—', tip: '暂无参考报价' };
  const main = `入 ${inp ?? '—'} · 出 ${out ?? '—'}`;
  const tip = [
    `每百万 Token（OD币）${pricing.unified ? ' · 分组统一价' : ''}`,
    `输入 ${inp ?? '—'} · 输出 ${out ?? '—'}`,
    pricing.cache_read_per_m != null && `缓存读 ${pricing.cache_read_per_m}`,
    pricing.cache_write_per_m != null && `缓存写 ${pricing.cache_write_per_m}`,
  ].filter(Boolean).join('\n');
  return { main, tip };
}

function ModelSpecCard({ spec, mode, effort, thinkingDisabled, onSelectEffort, onToggleDisable, onCopy }) {
  if (!spec) return null;
  const isImage = spec.kind === 'image';
  const r = spec.reasoning || {};
  const m = spec.modalities || {};
  const price = fmtPriceSummary(spec.pricing);
  const levels = r.levels || [];
  const aliases = Object.entries(r.aliases || {});

  const caps = [
    { key: 'vision', label: '识图', ok: Boolean(m.vision), Icon: ImageGlyph },
    { key: 'video', label: '视频', ok: Boolean(m.video), Icon: Video },
    { key: 'pdf', label: 'PDF', ok: Boolean(m.pdf), Icon: FileText },
    { key: 'audio', label: '音频', ok: Boolean(m.audio), Icon: AudioLines },
    { key: 'tools', label: '工具调用', ok: Boolean(m.tools), Icon: Wrench },
    { key: 'compact', label: '上下文压缩', ok: Boolean(m.compact), Icon: Minimize2 },
  ];

  return (
    <div className="model-spec-card">
      <div className="model-spec-grid">
        <div className="model-spec-cell">
          <small>{isImage ? '输出规格' : '上下文窗口'}</small>
          <b>{isImage ? 'PNG · 单张' : fmtCtx(spec.context_window)}</b>
        </div>
        <div className="model-spec-cell">
          <small>{isImage ? '提示词上限' : '最大输出'}</small>
          <b>{isImage ? `${spec.image_params?.max_prompt_length || 1000} 字` : fmtCtx(spec.max_output)}</b>
        </div>
        <Tooltip title={<span style={{ whiteSpace: 'pre-line' }}>{price.tip}</span>}>
          <div className="model-spec-cell">
            <small>{isImage ? '生图单价' : '单价 (OD/1M)'}</small>
            <b>{price.main}</b>
          </div>
        </Tooltip>
        <div className="model-spec-cell">
          <small>模型 ID</small>
          <button type="button" className="spec-copy-btn" onClick={() => onCopy(spec.model_id, '模型 ID')}>
            <Tooltip title={spec.model_id}><span>{spec.model_id}</span></Tooltip>
            <CopyOutlined aria-hidden />
          </button>
        </div>
      </div>

      {isImage ? (
        <div className="model-spec-rows">
          <div className="model-spec-row">
            <span className="spec-label">支持尺寸</span>
            <div className="spec-chips">
              {(spec.image_params?.sizes || []).map(s => (
                <span key={s} className="spec-chip is-info">{s}</span>
              ))}
            </div>
          </div>
          <div className="model-spec-row">
            <span className="spec-label">支持画质</span>
            <div className="spec-chips">
              {(spec.image_params?.qualities || []).map(q => (
                <span key={q} className="spec-chip is-info">{q}</span>
              ))}
              <span className="spec-chip">b64_json · 非流式</span>
            </div>
          </div>
          <div className="model-spec-row">
            <span className="spec-label">调用端点</span>
            <div className="spec-chips">
              {(spec.endpoints || []).map(ep => (
                <button key={ep} type="button" className="spec-chip is-endpoint" onClick={() => onCopy(ep, '端点')}>
                  POST {ep} <CopyOutlined aria-hidden />
                </button>
              ))}
            </div>
          </div>
        </div>
      ) : (
        <div className="model-spec-rows">
          <div className="model-spec-row">
            <span className="spec-label">
              <Brain size={13} strokeWidth={2} aria-hidden />
              思考档位
            </span>
            <div className="spec-chips">
              {r.supported ? (
                <>
                  {levels.length > 0 ? levels.map(lv => {
                    const active = mode === 'chat' && !thinkingDisabled && effort === lv;
                    const isDef = r.default === lv;
                    return mode === 'chat' ? (
                      <Tooltip key={lv} title={`${r.partial?.includes(lv) ? "部分线路支持 · " : ""}点击选用 reasoning_effort="${lv}" 进行测试`}>
                        <button
                          type="button"
                          className={`spec-chip is-level${active ? ' is-active' : ''}`}
                          onClick={() => onSelectEffort(active ? '' : lv)}
                        >
                          {lv}{isDef && <em>默认</em>}
                        </button>
                      </Tooltip>
                    ) : (
                      <span key={lv} className="spec-chip is-level">
                        {lv}{isDef && <em>默认</em>}
                      </span>
                    );
                  }) : (
                    <span className="spec-chip is-level">
                      默认开启{r.default ? ` (${r.default})` : ''}
                    </span>
                  )}
                  {r.can_disable === true && (
                    mode === 'chat' ? (
                      <Tooltip title='点击切换 thinking={"type":"disabled"} 关闭思考'>
                        <button
                          type="button"
                          className={`spec-chip is-toggle${thinkingDisabled ? ' is-active' : ''}`}
                          onClick={onToggleDisable}
                        >
                          可关闭思考
                        </button>
                      </Tooltip>
                    ) : (
                      <span className="spec-chip is-toggle">可关闭思考</span>
                    )
                  )}
                  {r.can_disable === false && (
                    <Tooltip title='客户端切勿传 thinking={"type":"disabled"} 或 none'>
                      <span className="spec-chip is-warn">
                        不可关闭思考
                      </span>
                    </Tooltip>
                  )}
                </>
              ) : (
                <span className="spec-chip is-muted">不支持思考档位（勿传 reasoning_effort）</span>
              )}
            </div>
          </div>

          {aliases.length > 0 && (
            <div className="model-spec-row is-alias">
              <span className="spec-label">档位兼容</span>
              <div className="spec-chips">
                {aliases.map(([k, v]) => (
                  <span key={k} className="spec-alias-item">{k} {v}</span>
                ))}
              </div>
            </div>
          )}

          <div className="model-spec-row">
            <span className="spec-label">能力支持</span>
            <div className="spec-caps">
              {caps.map(({ key, label, ok, Icon }) => (
                <span key={key} className={`spec-cap ${ok ? 'is-ok' : 'is-no'}`}>
                  <Icon size={12.5} strokeWidth={2} aria-hidden />
                  {label}
                </span>
              ))}
            </div>
          </div>

          <div className="model-spec-row">
            <span className="spec-label">兼容端点</span>
            <div className="spec-chips">
              {(spec.endpoints || []).map(ep => (
                <button key={ep} type="button" className="spec-chip is-endpoint" onClick={() => onCopy(ep, '端点')}>
                  {ep} <CopyOutlined aria-hidden />
                </button>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default function KeyTestModal({
  apiKey,
  groupApps = [],
  icons = {},
  initialModel = '',
  onClose,
  onBilled,
}) {
  const { message } = App.useApp();
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [models, setModels] = useState([]);
  const [balanceOd, setBalanceOd] = useState(null);
  const [hasImage, setHasImage] = useState(false);

  const [mode, setMode] = useState('chat');
  const [selectedModel, setSelectedModel] = useState(initialModel || '');
  const [effort, setEffort] = useState('');
  const [thinkingDisabled, setThinkingDisabled] = useState(false);

  const [chatPrompt, setChatPrompt] = useState(DEFAULT_CHAT_PROMPT);
  const [compactPrompt, setCompactPrompt] = useState(DEFAULT_COMPACT_PROMPT);
  const [imagePrompt, setImagePrompt] = useState(DEFAULT_IMAGE_PROMPT);
  const [imageSize, setImageSize] = useState('1024x1024');
  const [imageQuality, setImageQuality] = useState('low');

  const [running, setRunning] = useState(false);
  const [result, setResult] = useState(null);
  const [imageResult, setImageResult] = useState(null);
  const [imageAttempt, setImageAttempt] = useState(0);
  const [imageAspect, setImageAspect] = useState(null);

  const abortRef = useRef(null);
  useEffect(() => () => abortRef.current?.abort(), []);

  const loadModels = useCallback(async (warm = true) => {
    if (!apiKey?.id) return;
    setLoading(true);
    setLoadError('');
    try {
      const res = await api(`/api/keys/${apiKey.id}/models?warm=${warm}`);
      const list = res.models || [];
      setModels(list);
      setHasImage(Boolean(res.has_image_models));
      if (res.balance_od != null) setBalanceOd(res.balance_od);
      const initHit = initialModel && list.find(m => m.model_id === initialModel);
      if (initHit) {
        setSelectedModel(initHit.model_id);
        setMode(initHit.kind === 'image' ? 'image' : 'chat');
      } else {
        setSelectedModel(prev => (list.some(m => m.model_id === prev) ? prev : (list[0]?.model_id || '')));
      }
    } catch (err) {
      setLoadError(err.message || '加载模型列表失败');
    } finally {
      setLoading(false);
    }
  }, [apiKey?.id, initialModel]);

  useEffect(() => { loadModels(true); }, [loadModels]);

  const isImage = mode === 'image';
  const modeModels = useMemo(
    () => models.filter(m => (isImage ? m.kind === 'image' : m.kind !== 'image')),
    [models, isImage],
  );
  const activeModel = useMemo(
    () => modeModels.find(m => m.model_id === selectedModel) || modeModels[0] || null,
    [modeModels, selectedModel],
  );

  // Reset effort selection whenever active model changes so invalid levels can never be sent
  useEffect(() => {
    setEffort('');
    setThinkingDisabled(false);
  }, [activeModel?.model_id]);

  const copyText = (text, label) => {
    navigator.clipboard?.writeText(text).then(
      () => message.success(`已复制${label}`),
      () => message.error('复制失败'),
    );
  };

  const stopTest = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setRunning(false);
  };

  const runChatOrCompact = async () => {
    if (!activeModel || running) return;
    const prompt = (mode === 'compact' ? compactPrompt : chatPrompt).trim();
    if (!prompt) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setRunning(true);
    setResult({ state: 'running', text: '', reasoning: '', endpoint: '' });

    try {
      if (mode === 'compact') {
        const res = await api(`/api/keys/${apiKey.id}/test/chat`, {
          method: 'POST',
          timeout: 180000,
          signal: ctrl.signal,
          body: { model: activeModel.model_id, prompt, mode: 'compact' },
        });
        if (res.balance_od != null) setBalanceOd(res.balance_od);
        setResult({
          state: 'success',
          text: res.text || '上下文压缩验证通过',
          reasoning: '',
          endpoint: res.endpoint,
          latency_ms: res.latency_ms,
          total_tokens: res.total_tokens,
          cost_od: res.cost_od,
        });
        onBilled?.();
        return;
      }

      const body = {
        model: activeModel.model_id,
        prompt,
        mode: 'chat',
        ...(thinkingDisabled ? { thinking_disabled: true } : effort ? { reasoning_effort: effort } : {}),
      };
      const resp = await fetch(`/api/keys/${apiKey.id}/test/chat`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        signal: ctrl.signal,
        body: JSON.stringify(body),
      });
      if (!resp.ok) {
        const data = await resp.json().catch(() => ({}));
        throw new Error(data.detail || data.error?.message || `HTTP ${resp.status}`);
      }
      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      let replyText = '';
      let reasoningText = '';
      let ep = '';
      let finished = false;

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n')) !== -1) {
          const line = buf.slice(0, idx).trim();
          buf = buf.slice(idx + 1);
          if (!line.startsWith('data:')) continue;
          const raw = line.slice(5).trim();
          if (!raw) continue;
          let ev;
          try { ev = JSON.parse(raw); } catch { continue; }
          if (ev.type === 'start') {
            ep = ev.endpoint || ep;
            setResult(prev => ({ ...prev, endpoint: ep }));
          } else if (ev.type === 'reasoning') {
            reasoningText += ev.text || '';
            setResult(prev => ({ ...prev, reasoning: reasoningText }));
          } else if (ev.type === 'delta') {
            replyText += ev.text || '';
            setResult(prev => ({ ...prev, text: replyText }));
          } else if (ev.type === 'error') {
            setResult(prev => ({ ...prev, state: 'error', error: ev.message || '调用失败' }));
          } else if (ev.type === 'done') {
            finished = true;
            if (ev.balance_od != null) setBalanceOd(ev.balance_od);
            setResult({
              state: ev.ok ? 'success' : 'error',
              text: replyText,
              reasoning: reasoningText,
              endpoint: ev.endpoint || ep,
              latency_ms: ev.latency_ms,
              ttft_ms: ev.ttft_ms,
              total_tokens: ev.total_tokens,
              cost_od: ev.cost_od,
              error: ev.error || '',
            });
            onBilled?.();
          }
        }
      }
      if (!finished) {
        setResult(prev => ({ ...prev, state: replyText ? 'success' : 'error' }));
        onBilled?.();
      }
    } catch (err) {
      if (err.name === 'AbortError') {
        setResult(prev => (prev ? { ...prev, state: 'error', error: '已取消测试' } : null));
      } else {
        setResult({ state: 'error', text: '', reasoning: '', error: err.message || '连接测试失败' });
      }
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
      setRunning(false);
    }
  };

  const runImage = async () => {
    if (!activeModel || running || !imagePrompt.trim() || imagePrompt.trim().length > 1000) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setRunning(true);
    setImageResult(null);
    setImageAspect(null);
    setImageAttempt(n => n + 1);
    try {
      const res = await api(`/api/keys/${apiKey.id}/test/image`, {
        method: 'POST',
        timeout: 300000,
        signal: ctrl.signal,
        body: {
          model: activeModel.model_id,
          prompt: imagePrompt.trim(),
          size: imageSize,
          quality: imageQuality,
        },
      });
      if (res.balance_od != null) setBalanceOd(res.balance_od);
      const img = new window.Image();
      img.src = 'data:image/png;base64,' + res.b64_json;
      await img.decode();
      setImageAspect(img.naturalWidth / img.naturalHeight);
      setImageResult(res);
      onBilled?.();
    } catch (err) {
      if (err.name !== 'AbortError') setImageResult({ error: err.message || '图片生成失败' });
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
      setRunning(false);
    }
  };

  const appForSpec = (spec) => groupApps.find(a => a.id === spec?.icon_app) || { id: spec?.icon_app || 'gateway' };
  const modeOptions = [
    { value: 'chat', label: '对话', icon: <MessageOutlined aria-hidden /> },
    { value: 'compact', label: '压缩', icon: <CompressOutlined aria-hidden /> },
    ...(hasImage ? [{ value: 'image', label: '生图', icon: <PictureOutlined aria-hidden /> }] : []),
  ];

  const metrics = result ? [
    result.ttft_ms > 0 && `首字 ${fmtDuration(result.ttft_ms)}`,
    result.latency_ms != null && `耗时 ${fmtDuration(result.latency_ms)}`,
    result.total_tokens > 0 && `${result.total_tokens.toLocaleString('zh-CN')} Token`,
    result.cost_od != null && `实扣 ${fmtOD(result.cost_od)} OD币`,
  ].filter(Boolean) : [];

  const StatusIcon = result?.state === 'running' ? LoadingOutlined
    : result?.state === 'success' ? CheckCircleFilled
      : result?.state === 'error' ? CloseCircleFilled : ClockCircleOutlined;
  const statusLabel = result?.state === 'running'
    ? (mode === 'compact' ? '正在执行压缩…' : (result.text || result.reasoning ? '流式接收中' : '等待首字响应…'))
    : result?.state === 'success'
      ? (mode === 'compact' ? '压缩通过' : '对话成功')
      : result?.state === 'error'
        ? (mode === 'compact' ? '压缩失败' : '调用失败')
        : '等待测试';

  const canRun = !loading && !loadError && Boolean(activeModel) && (
    isImage
      ? (imagePrompt.trim().length > 0 && imagePrompt.trim().length <= 1000)
      : (mode === 'compact' ? compactPrompt.trim().length > 0 : chatPrompt.trim().length > 0)
  );

  return (
    <Modal
      open={Boolean(apiKey)}
      centered
      destroyOnHidden
      width={isImage ? 900 : 680}
      className="panel-modal key-test-modal"
      onCancel={() => { stopTest(); onClose(); }}
      title={
        <Flex align="center" justify="space-between" gap={10} className="key-test-title">
          <Flex align="center" gap={10} style={{ minWidth: 0 }}>
            <GroupIcon apps={groupApps} size={26} />
            <span className="probe-heading">连接测试</span>
            <Text type="secondary" ellipsis className="key-test-sub">
              {apiKey?.name} · {apiKey?.key_prefix}
            </Text>
          </Flex>
          {balanceOd != null && (
            <Tooltip title="测试所消耗 OD币 将实时从当前账户余额扣除">
              <span className="key-test-bal">
                余额 <b>{fmtOD(balanceOd)}</b> OD币
              </span>
            </Tooltip>
          )}
        </Flex>
      }
      footer={
        <Flex align="center" justify="space-between" gap={10} wrap className="probe-footer">
          <span className="key-test-bill-note">测试消耗的 OD币 由当前账户余额扣除</span>
          <Flex gap={8} align="center">
            <Button
              type="text"
              icon={<ReloadOutlined aria-hidden />}
              disabled={running || loading}
              onClick={() => loadModels(true)}
            >
              刷新
            </Button>
            {running ? (
              <Button danger icon={<StopOutlined aria-hidden />} onClick={stopTest}>停止</Button>
            ) : (
              <Button
                type="primary"
                icon={<ThunderboltOutlined aria-hidden />}
                disabled={!canRun}
                onClick={isImage ? runImage : runChatOrCompact}
              >
                {isImage ? '生成图片' : mode === 'compact' ? '测试压缩' : '开始测试'}
              </Button>
            )}
          </Flex>
        </Flex>
      }
    >
      <Flex vertical gap={12} className="key-test-body">
        <Segmented
          block
          aria-label="Key 测试模式"
          value={mode}
          disabled={running}
          options={modeOptions}
          onChange={v => { setMode(v); setResult(null); setImageResult(null); }}
        />

        {loadError && (
          <Alert
            type="error"
            showIcon
            message={loadError}
            action={<Button size="small" onClick={() => loadModels(true)}>重试</Button>}
          />
        )}

        <div className={isImage ? 'key-test-image-layout' : undefined}>
          <Flex vertical gap={12} style={{ minWidth: 0 }}>
            <Flex vertical gap={5} className="probe-field">
              <Flex justify="space-between" align="center">
                <label htmlFor="key-test-model">选择模型（{modeModels.length}）</label>
                {activeModel?.vendor && <span className="key-test-vendor">{activeModel.vendor}</span>}
              </Flex>
              <Select
                id="key-test-model"
                showSearch
                virtual={false}
                loading={loading}
                disabled={running || loading || !modeModels.length}
                placeholder={loading ? '加载可用模型…' : '当前 Key 无该模式可用模型'}
                value={activeModel?.model_id}
                optionFilterProp="keywords"
                onChange={v => { setSelectedModel(v); setResult(null); setImageResult(null); }}
                options={modeModels.map(m => {
                  const appObj = appForSpec(m);
                  return {
                    value: m.model_id,
                    keywords: `${m.model_id} ${m.vendor || ''}`,
                    label: (
                      <span className="entity-opt key-test-model-opt">
                        <ModelIcon app={appObj} model={{ id: m.model_id, name: m.name }} icons={icons} size={16} />
                        <span>{m.model_id}</span>
                        {m.kind === 'image' && <ImageGlyph size={13} color="#8055d9" aria-label="生图" />}
                      </span>
                    ),
                  };
                })}
              />
            </Flex>

            {loading ? (
              <div className="model-spec-card" role="status" aria-label="正在加载模型规格" aria-busy="true"><Skeleton active paragraph={{ rows: 3 }} title={false} /></div>
            ) : activeModel ? (
              <ModelSpecCard
                spec={activeModel}
                mode={mode}
                effort={effort}
                thinkingDisabled={thinkingDisabled}
                onSelectEffort={v => { setThinkingDisabled(false); setEffort(v); }}
                onToggleDisable={() => { setThinkingDisabled(v => !v); setEffort(''); }}
                onCopy={copyText}
              />
            ) : null}

            {isImage ? (
              <Flex vertical gap={10} className="probe-field">
                <Flex gap={10}>
                  <Flex vertical gap={4} style={{ flex: 1 }}>
                    <label>图片尺寸</label>
                    <Select
                      aria-label="图片尺寸"
                      disabled={running}
                      value={imageSize}
                      onChange={v => { setImageSize(v); setImageResult(null); }}
                      options={['auto', '1024x1024', '1536x1024', '1024x1536'].map(v => ({
                        value: v,
                        label: v === 'auto' ? '自动 (auto)' : v.replace('x', ' × '),
                      }))}
                    />
                  </Flex>
                  <Flex vertical gap={4} style={{ flex: 1 }}>
                    <label>画质</label>
                    <Segmented
                      block
                      aria-label="画质"
                      disabled={running}
                      value={imageQuality}
                      onChange={v => { setImageQuality(v); setImageResult(null); }}
                      options={[
                        { value: 'auto', label: '自动' },
                        { value: 'low', label: '低' },
                        { value: 'medium', label: '中' },
                        { value: 'high', label: '高' },
                      ]}
                    />
                  </Flex>
                </Flex>
                <Flex vertical gap={4}>
                  <label htmlFor="key-image-prompt">图片描述</label>
                  <Input.TextArea
                    id="key-image-prompt"
                    value={imagePrompt}
                    disabled={running}
                    maxLength={1000}
                    rows={4}
                    onChange={e => { setImagePrompt(e.target.value); setImageResult(null); }}
                  />
                </Flex>
                {imageResult?.error && <Alert type="error" showIcon message={imageResult.error} />}
                {imageResult?.b64_json && (
                  <div className="key-img-metrics">
                    <span>POST {imageResult.endpoint}</span>
                    <b>
                      {fmtDuration(imageResult.latency_ms)}
                      {imageResult.cost_od != null ? ` · 实扣 ${fmtOD(imageResult.cost_od)} OD币` : ''}
                    </b>
                  </div>
                )}
              </Flex>
            ) : (
              <>
                {mode === 'chat' && activeModel?.reasoning?.supported && (activeModel.reasoning.levels?.length > 0 || activeModel.reasoning.can_disable === true) && (
                  <Flex align="center" justify="space-between" gap={8} className="key-effort-bar">
                    <span className="key-effort-lbl">本次测试思考参数</span>
                    <Select
                      size="small"
                      aria-label="本次测试思考参数"
                      disabled={running}
                      style={{ width: 210 }}
                      value={thinkingDisabled ? '__disabled__' : (effort || '__default__')}
                      onChange={v => {
                        if (v === '__disabled__') { setThinkingDisabled(true); setEffort(''); }
                        else if (v === '__default__') { setThinkingDisabled(false); setEffort(''); }
                        else { setThinkingDisabled(false); setEffort(v); }
                      }}
                      options={[
                        { value: '__default__', label: `模型默认${activeModel.reasoning.default ? ` (${activeModel.reasoning.default})` : ''}` },
                        ...(activeModel.reasoning.can_disable === true ? [{ value: '__disabled__', label: '关闭思考 (disabled)' }] : []),
                        ...(activeModel.reasoning.levels || []).map(lv => ({ value: lv, label: EFFORT_LABELS[lv] || lv })),
                      ]}
                    />
                  </Flex>
                )}

                <Flex vertical gap={4} className="probe-field">
                  <Flex justify="space-between" align="center">
                    <label htmlFor="key-test-prompt">{mode === 'compact' ? '待压缩上下文' : '测试提示词'}</label>
                    <span className="key-test-shortcut">Ctrl + Enter 发送</span>
                  </Flex>
                  <Input.TextArea
                    id="key-test-prompt"
                    autoSize={{ minRows: mode === 'compact' ? 3 : 2, maxRows: 5 }}
                    maxLength={4000}
                    disabled={running}
                    value={mode === 'compact' ? compactPrompt : chatPrompt}
                    onChange={e => (mode === 'compact' ? setCompactPrompt(e.target.value) : setChatPrompt(e.target.value))}
                    onKeyDown={e => {
                      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && canRun && !running) {
                        e.preventDefault();
                        runChatOrCompact();
                      }
                    }}
                  />
                </Flex>

                <Flex className={`probe-result is-${result?.state || 'idle'}`} vertical gap={8}>
                  <Flex align="center" justify="space-between" gap={6} wrap role="status">
                    <Flex align="center" gap={7} className="probe-status">
                      <StatusIcon aria-hidden />
                      {statusLabel}
                    </Flex>
                    {metrics.length > 0 && (
                      <Text type="secondary" className="probe-metrics">{metrics.join(' · ')}</Text>
                    )}
                  </Flex>
                  {result?.error && <Text type="danger" role="alert" className="probe-reply">{result.error}</Text>}
                  {result?.reasoning && (
                    <details className="key-test-think">
                      <summary>思考过程（{result.reasoning.length} 字）</summary>
                      <div>{result.reasoning}</div>
                    </details>
                  )}
                  {result?.text && <div role="log" aria-label="测试结果" className="probe-reply">{result.text}</div>}
                  {result?.endpoint && <span className="probe-path">POST {result.endpoint}</span>}
                </Flex>
              </>
            )}
          </Flex>

          {isImage && (
            <div className="image-stage" aria-live="polite">
              <GridReveal
                key={imageAttempt}
                className="probe-grid"
                alt="Key 生图测试结果"
                aspect={imageAspect || 1}
                style={{ width: 'min(100%, ' + (100 * (imageAspect || 1)) + 'cqh)' }}
                src={imageResult?.b64_json ? 'data:image/png;base64,' + imageResult.b64_json : null}
              />
              {imageResult?.b64_json && (
                <a download={`${activeModel?.model_id || 'image'}.png`} href={'data:image/png;base64,' + imageResult.b64_json}>
                  下载原图
                </a>
              )}
            </div>
          )}
        </div>
      </Flex>
    </Modal>
  );
}
