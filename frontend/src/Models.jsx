import { Image as ImageGlyph } from 'lucide-react';
import LoadingIcon from './LoadingIcon';
import React, { useMemo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Button, Flex, Input, Popconfirm, Tag, Typography } from 'antd';
import { HoverPreview, HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { EllipsisOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons';
import { api } from './api';
import { formatDateTime } from './formatters.mjs';
import { factorClass, fmtFactor } from './shared';
import { modelIcon } from './modelIcons';

export function useModels(accounts, appById, active = true, withBalances = true, userId) {
  const [catalogs, setCatalogs] = useState({});
  const requests = useRef(new Map());
  const balances = useRef(new Map());
  const accountsRef = useRef(accounts);
  accountsRef.current = accounts;
  const appByIdRef = useRef(appById);
  appByIdRef.current = appById;
  const loadBalance = useCallback(async (id, force = false) => {
    if (balances.current.has(id)) {
      if (!force) return;
      balances.current.get(id).abort();
    }
    const controller = new AbortController();
    balances.current.set(id, controller);
    try {
      const balance = await api(`/api/accounts/${id}/balance${force ? '?refresh=true' : ''}`, { signal: controller.signal });
      if (!controller.signal.aborted) {
        const patch = { balanceWarning: balance.warning || '' };
        if (Object.values(balance.values || {}).some((n) => n != null)) patch.balance = balance;
        if (balance.key_multiplier != null) patch.key_multiplier = balance.key_multiplier;
        setCatalogs((prev) => ({ ...prev, [id]: { ...prev[id], ...patch } }));
      }
    } catch {
      if (!controller.signal.aborted) setCatalogs((prev) => ({ ...prev, [id]: {
        ...prev[id], balanceWarning: '余额刷新失败，请稍后重试',
      } }));
    }
    finally { if (balances.current.get(id) === controller) balances.current.delete(id); }
  }, []);
  const load = useCallback(async (id, force = false, keyChanged = false, includeBalance = true) => {
    const acc = accountsRef.current?.find((a) => a.id === id);
    const appMeta = acc && appByIdRef.current?.get(acc.app);
    const balanceJob = includeBalance ? loadBalance(id, force) : undefined;
    if (appMeta?.chat_supported === false) {
      setCatalogs((prev) => ({ ...prev, [id]: { ...prev[id], loading: false, models: [], error: '' } }));
      return balanceJob;
    }
    if (requests.current.has(id)) {
      if (!force) return balanceJob;
      requests.current.get(id).abort();
    }
    const controller = new AbortController();
    requests.current.set(id, controller);
    const update = (changes) => setCatalogs((prev) => ({ ...prev, [id]: { ...prev[id], ...changes } }));
    update({ loading: true, error: '', ...(keyChanged && { models: [], selected: undefined, balance: null, key_multiplier: null }) });
    try {
      const result = await api(`/api/accounts/${id}/models${force ? '?refresh=true' : ''}`, { signal: controller.signal });
      if (!controller.signal.aborted) update({ models: result.models, hiddenModels: result.hidden_models || [], imageModels: result.image_models || [], selected: result.selected, loading: false, warning: '' });
    } catch (err) {
      if (!controller.signal.aborted) setCatalogs((prev) => {
        const last = prev[id];
        if (last?.models?.length && !keyChanged) return { ...prev, [id]: { ...last, loading: false,
          warning: `显示上次成功获取的目录。${err.message}`, error: '' } };
        return { ...prev, [id]: { loading: false, models: [], error: err.message, balance: last?.balance } };
      });
    } finally {
      if (requests.current.get(id) === controller) requests.current.delete(id);
    }
    return balanceJob;
  }, [loadBalance]);
  const ids = accounts.map(({ id }) => id).join(',');
  const batch = useRef(null);
  useEffect(() => { setCatalogs({}); }, [userId]);
  const refreshCatalogs = useCallback((force = true) => {
    if (!active || !ids || (!force && batch.current)) return;
    const job = {};
    batch.current = job;
    const queue = ids.split(',').map(Number);
    // A slow balance provider must not block catalog discovery for the next account.
    const pool = (fetchOne) => {
      let cursor = 0;
      const pump = async () => {
        while (batch.current === job && cursor < queue.length) {
          await fetchOne(queue[cursor++]);
        }
      };
      return Array.from({ length: Math.min(4, queue.length) }, pump);
    };
    const workers = pool(id => load(id, force, false, false));
    if (force || withBalances) workers.push(...pool(id => loadBalance(id, force)));
    return Promise.all(workers).finally(() => {
      if (batch.current === job) batch.current = null;
    });
  }, [active, ids, load, loadBalance, withBalances, userId]);
  useEffect(() => {
    if (!active || !ids) return undefined;
    let fetched = 0;
    const fetchAll = () => {
      if (document.hidden || Date.now() - fetched < 300000) return;
      fetched = Date.now();
      refreshCatalogs(false);
    };
    fetchAll();
    const timer = setInterval(fetchAll, 300000);
    document.addEventListener('visibilitychange', fetchAll);
    return () => {
      batch.current = null;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', fetchAll);
      requests.current.forEach((r) => r.abort());
      requests.current.clear();
      balances.current.forEach((r) => r.abort());
      balances.current.clear();
    };
  }, [ids, refreshCatalogs, active]);
  const remember = (id, selected) => setCatalogs((prev) => ({ ...prev, [id]: { ...prev[id], selected } }));
  return { catalogs, load, loadBalance, remember, refreshCatalogs };
}

export function ModelIcon({ app, model, icons, size = 16 }) {
  if (model.id === 'fuck-deepseek') return <LoadingIcon size={size} className="model-icon flash-variant-icon" src="/static/icons/models/deepseek.svg" fallback="D" />;
  return <LoadingIcon size={size} className="model-icon" src={modelIcon(app, model, icons)} fallback={model.name || model.id} />;
}

export function ModelTag({ app, model, icons, hold, onResume }) {
  const label = model.name || model.id;
  const time = hold && formatDateTime(hold.until, { seconds: false });
  const title = hold ? `${label} · ${hold.reason} · ${time} 恢复` : `${label} · ${model.id}`;
  const tag = <Tag className={`model-tag${hold ? ' is-cooling' : ''}`} title={title}>
    <ModelIcon app={model.iconApp || app} model={model} icons={icons} />
    <span className="model-name">{label}</span>
    {(model.kind === 'image' || /(^|\/)gpt-image-/i.test(model.id)) && <ImageGlyph size={13} color="#8055d9" aria-label="生图" />}
    {model.multiplier != null && <span className={`model-factor factor-text ${factorClass(model.multiplier)}`}>{fmtFactor(model.multiplier)}</span>}
  </Tag>;
  if (!hold || !onResume) return tag;
  return <Popconfirm title="取消此模型的冷却？" description={title}
    okText="取消冷却" cancelText="保持冷却" onConfirm={e => {
      e?.stopPropagation();
      return onResume(model.id, hold.until);
    }} onCancel={e => e?.stopPropagation()}>
    <button type="button" className="resume-model" aria-label={`取消冷却 ${title}`}
      onClick={e => e.stopPropagation()} onKeyDown={e => e.stopPropagation()}>{tag}</button>
  </Popconfirm>;
}

export function ModelList({ app, icons, catalog, onReload, onTest, account, onResume }) {
  const [q, setQ] = useState('');
  const models = useMemo(() => [...(catalog?.models || []), ...(catalog?.hiddenModels || []), ...(catalog?.imageModels || [])], [catalog?.models, catalog?.hiddenModels, catalog?.imageModels]);
  const filtered = models.filter((m) => `${m.name} ${m.id}`.toLowerCase().includes(q.trim().toLowerCase()));
  return <Flex vertical gap={12} className="model-list" role="region" aria-label={`${app.short} 模型列表`}>
    <Flex gap={8}>
      <Input allowClear aria-label="搜索模型" placeholder={`搜索模型（${models.length}）`} value={q}
        prefix={<SearchOutlined aria-hidden />} onChange={(e) => setQ(e.target.value)} />
      {onReload && <Button aria-label="刷新模型" loading={catalog?.loading} icon={<ReloadOutlined aria-hidden />} onClick={() => onReload?.()} />}
    </Flex>
    {catalog?.error && <Typography.Text type="danger">{catalog.error}</Typography.Text>}
    {catalog?.warning && <Typography.Text type="warning">{catalog.warning}</Typography.Text>}
    <Flex wrap gap={8} className="model-cloud">
      {filtered.map((model) => (onTest &&  !account?.model_cooldowns?.[model.id] ? (
        <Button type="text" size="small" key={model.id} onClick={() => onTest(model.id)}>
          <ModelTag {...{ app, icons, model }} />
        </Button>
      ) : (
        <ModelTag key={model.id} hold={account?.model_cooldowns?.[model.id]} {...{ app, icons, model, onResume }} />
      )))}
      {!filtered.length && !catalog?.loading && !catalog?.error && <Typography.Text type="secondary">暂无匹配模型</Typography.Text>}
    </Flex>
  </Flex>;
}

export function ModelRow(props) {
  const [open, setOpen] = useState(false);
  const [overflow, setOverflow] = useState(false);
  const track = useRef(null);
  const { catalog, app, icons, onReload, account, onManageKeys } = props;
  const models = useMemo(() => [...(catalog?.models || []), ...(catalog?.hiddenModels || []), ...(catalog?.imageModels || [])], [catalog?.models, catalog?.hiddenModels, catalog?.imageModels]);
  useLayoutEffect(() => {
    const el = track.current;
    if (!el) { setOverflow(false); return; }
    const check = () => setOverflow(el.scrollWidth > el.clientWidth + 1);
    check();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(check);
    observer?.observe(el);
    window.addEventListener('resize', check);
    document.fonts?.ready?.then(check).catch(() => {});
    return () => { observer?.disconnect(); window.removeEventListener('resize', check); };
  }, [models, icons, app?.id, account.key_bound]);
  if (app.chat_supported === false) return <Flex className="model-line" align="center">
    <Typography.Text type="secondary" style={{ fontSize: 12 }}>仅签到与积分查询（无对话模型接口）</Typography.Text>
  </Flex>;
  if (app.login_mode === 'relay' && !account.key_bound) return <Flex className="model-line" align="center">
    {onManageKeys ? <Button type="link" size="small" onClick={onManageKeys}>管理 API Key</Button> :
      <Typography.Text type="secondary">未绑定 API Key</Typography.Text>}
  </Flex>;
  if (!models.length) return <Flex className="model-line" align="center">
    {!catalog || catalog.loading ? <span className="model-placeholders" aria-label="正在加载模型"><i/><i/><i/></span> :
      <Tooltip title={catalog.error}><Button type="text" size="small" onClick={() => onReload?.()}
        icon={<ReloadOutlined aria-hidden />}>重新获取模型</Button></Tooltip>}
  </Flex>;
  return <HoverPreview trigger="click" open={open} onOpenChange={setOpen} placement="bottom" autoAdjustOverflow={{ shiftX: true }}
    destroyOnHidden content={<ModelList {...props} onTest={props.onTest ? (id) => { setOpen(false); props.onTest(id); } : null} />}>
    <div role="button" tabIndex={0} aria-haspopup="dialog"
      onKeyDown={e => {
        if (e.key === 'Escape' && open) { e.preventDefault(); setOpen(false); e.currentTarget.focus(); return; }
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setOpen(v=>!v); }
      }}
      className={`model-line${overflow ? ' has-overflow' : ''}`} aria-expanded={open}>
      <span className="sr-only">查看全部 {models.length} 个模型：</span>
      <span className="model-track" ref={track}>
        {models.map((model) => <ModelTag key={model.id} hold={account.model_cooldowns?.[model.id]} onResume={props.onResume} {...{ model, app, icons }} />)}
      </span>
      {overflow && <span className="model-more" aria-hidden="true"><EllipsisOutlined aria-hidden /></span>}
    </div>
  </HoverPreview>;
}
