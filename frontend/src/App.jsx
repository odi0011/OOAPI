import React, { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, App as AntApp, Button, Card, Empty, Flex, FloatButton, Layout, Result, Skeleton, Spin,
} from 'antd';
import { PlusOutlined, SettingOutlined } from '@ant-design/icons';
import { api, consumeSSE } from './api';
import { DEFAULT_PROMPT } from './shared';
import { AccountCard, Tools } from './Dashboard';
import { useModels } from './Models';

const AccountDetail = lazy(() => import('./AccountDetail'));
const ConnectionTest = lazy(() => import('./ConnectionTest'));
const AccountEditor = lazy(() => import('./AccountEditor'));
const Settings = lazy(() => import('./Settings'));

function useDashboard() {
  const [data, setData] = useState(null);
  const [status, setStatus] = useState(null);
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const current = useRef(null);

  const refresh = useCallback(async (manual = false) => {
    current.current?.abort();
    const controller = new AbortController();
    current.current = controller;
    const { signal } = controller;
    if (manual) setRefreshing(true);
    const timeout = setTimeout(() => controller.abort(), 15000);
    const [overview, history] = await Promise.allSettled([
      api('/api/overview', { signal }), api('/api/status', { signal }),
    ]);
    clearTimeout(timeout);
    if (controller !== current.current) return;
    current.current = null;
    setRefreshing(false);
    if (overview.status === 'fulfilled') setData(overview.value);
    if (history.status === 'fulfilled') setStatus(history.value);
    const reason = overview.reason || history.reason;
    setError(reason?.name === 'AbortError' ? '请求超时' : reason?.message || '');
  }, []);

  useEffect(() => {
    refresh();
    const update = () => { if (!document.hidden && !current.current) refresh(); };
    const timer = setInterval(update, 10000);
    document.addEventListener('visibilitychange', update);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', update);
      current.current?.abort();
      current.current = null;
    };
  }, [refresh]);
  return { data, status, error, refresh, refreshing };
}

export default function ODAIApp() {
  const { message } = AntApp.useApp();
  const { data, status, error, refresh, refreshing } = useDashboard();
  const [filter, setFilter] = useState('all');
  const [query, setQuery] = useState('');
  const [panel, setPanel] = useState(null);
  const [streams, setStreams] = useState({});
  const [batch, setBatch] = useState(null);
  const active = useRef(new Set());
  const accounts = data?.accounts || [];
  const apps = data?.apps || [];
  const appById = useMemo(() => new Map(apps.map((app) => [app.id, app])), [apps]);
  const runsById = useMemo(() => new Map(status?.accounts.map((a) => [a.id, a])), [status]);
  const { catalogs, load, loadBalance, remember } = useModels(accounts);
  const detail = accounts.find((a) => a.id === panel?.id);
  const selected = accounts.some((a) => a.app === filter) ? filter : 'all';
  const shown = accounts.filter((account) => {
    if (selected !== 'all' && account.app !== selected) return false;
    const app = appById.get(account.app);
    const fields = [account.name, app?.name, app?.short, account.profile?.nickname, account.profile?.email, account.profile?.uid];
    return fields.some((s) => String(s ?? '').toLowerCase().includes(query.trim().toLowerCase()));
  });
  const close = () => setPanel(null);
  const add = () => setPanel({ type: 'editor' });
  const edit = (account) => setPanel({ type: 'editor', id: account.id });
  const settings = () => setPanel({ type: 'settings' });
  const clearFilters = () => { setFilter('all'); setQuery(''); };
  const openAccount = (account, tab, model) => {
    if (tab === 'test') {
      setPanel({ type: 'test', id: account.id, model });
    } else setPanel({ type: 'detail', tab, id: account.id });
  };
  const testPrompt = data?.settings.chat_prompt?.trim() || DEFAULT_PROMPT;

  async function run(account, kind, options = {}) {
    const { id } = account;
    if (active.current.has(id)) return;
    active.current.add(id);
    const test = kind === 'test';
    const model = options.model || account.profile?.selected_model || undefined;
    const path = `/api/accounts/${id}/${test ? 'chat' : 'run/checkin'}/stream`;
    const body = test ? { model, prompt: account.rules?.test?.prompt || testPrompt, mode: options.mode || 'regular' } : undefined;
    const update = (fn) => setStreams((prev) => ({ ...prev, [id]: fn(prev[id]) }));
    update(() => ({ kind, ...body, text: '', status: test ? '正在连接…' : '签到中…' }));
    let outcome;
    let endpoint;
    try {
      const result = await consumeSSE(path, body, (event) => {
        if (event.type === 'start' && test) {
          endpoint = event.endpoint;
          update((s) => ({ ...s, model: event.model, endpoint }));
        }
        if (event.type === 'connected') update((s) => ({ ...s, connected: true }));
        if (event.type === 'progress') update((s) => ({ ...s, status: event.message }));
        if (event.type === 'delta' || event.type === 'chunk') {
          update((s) => ({ ...s, text: s.text + (event.text || '') }));
        }
      });
      if (test) {
        outcome = { ...body, ...result.chat, endpoint: result.run?.details?.endpoint || endpoint };
        if (outcome.model) remember(id, outcome.model);
      } else if (result.run) {
        const level = { failed: 'error', info: 'info' }[result.run.status] || 'success';
        message[level](result.run.message || '签到完成');
      }
    } catch (err) {
      if (test) outcome = { ...body, endpoint, status: 'failed', error: err.message };
      else message.error(err.message);
    } finally {
      if (outcome) {
        setPanel((current) => current?.type === 'test' && current.id === id ? { ...current, outcome } : current);
        if (outcome.error && options.auto) message.error(`${account.name} · ${outcome.error}`);
      }
      active.current.delete(id);
      update(() => undefined);
      if (!test || !outcome?.error) loadBalance(id, true);
      refresh();
    }
  }

  async function runAll(kind) {
    if (batch) return;
    setBatch(kind);
    try {
      const result = await api('/api/actions/run-all', { method: 'POST', body: { kind } });
      if (!result.started) message.info('暂无可执行账户');
      else {
        message.success(`已开始${kind === 'test' ? '测试' : '签到'} ${result.started} 个账户`);
        setTimeout(() => refresh(), 2000);
      }
    } catch (err) { message.error(err.message); }
    finally { setBatch(null); }
  }

  async function saved(account, updated) {
    close();
    if (!panel.id) clearFilters();
    message.success(updated ? '账户已更新' : '账户已添加');
    if (updated && account?.id) load(account.id, true);
    await refresh();
    if (account?.id && !panel.id && data.settings.auto_test_after_add) run(account, 'test', { auto: true });
  }

  return (
    <Layout className="shell">
      <Layout.Content className="dashboard" aria-label="ODAI 账户面板">
        <h1 className="sr-only">ODAI</h1>
        <div id="feedback" role="status" aria-live="polite" aria-relevant="additions text" />
        {!data ? error ? (
          <Result status="warning" title="加载失败" subTitle={error}
            extra={<Button loading={refreshing} onClick={() => refresh(true)}>重试</Button>} />
        ) : <Card><Skeleton active avatar paragraph={{ rows: 4 }} /></Card> : (
          <Flex vertical gap={16}>
            {error && <Alert showIcon type="warning" message={error} action={
              <Button size="small" loading={refreshing} onClick={() => refresh(true)}>重试</Button>
            } />}
            {(selected !== 'all' || query) && <Flex justify="space-between" align="center">
              <span>{appById.get(selected)?.short} {query} · {shown.length} 个账户</span>
              <Button size="small" onClick={clearFilters}>清空筛选</Button>
            </Flex>}
            {!shown.length && !!accounts.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的账户" />}
            <div className="account-grid">
              {shown.map((account) => (
                <AccountCard key={account.id} account={account} app={appById.get(account.app)} today={data.today}
                  row={runsById.get(account.id)} stream={streams[account.id]} catalog={catalogs[account.id]}
                  icons={data.settings.model_icons} onReload={() => load(account.id, true)}
                  onOpen={(tab, model) => openAccount(account, tab, model)} />
              ))}
              <Button type="dashed" className="add-account" aria-label="添加账户" onClick={add} icon={<PlusOutlined aria-hidden />} />
            </div>
          </Flex>
        )}
      </Layout.Content>
      {data && <FloatButton className="panel-actions" type="primary" aria-label="设置" tooltip="设置"
        icon={<SettingOutlined aria-hidden />} onClick={settings} />}
      <Suspense fallback={<Spin fullscreen delay={150} />}>
        {panel?.type === 'editor' && <AccountEditor apps={apps} account={detail} initialApp={selected}
          onClose={close} onSaved={saved} />}
        {panel?.type === 'detail' && detail && <AccountDetail key={detail.id} account={detail}
          app={appById.get(detail.app)} initialTab={panel.tab} stream={streams[detail.id]} settings={data.settings}
          catalog={catalogs[detail.id]} onReload={() => load(detail.id, true)}
          onClose={close} onEdit={() => edit(detail)} onTest={(model) => openAccount(detail, 'test', model)} onRun={run} onRefresh={refresh} />}
        {panel?.type === 'test' && detail && <ConnectionTest key={detail.id} account={detail} app={appById.get(detail.app)}
          prompt={detail.rules?.test?.prompt || testPrompt} stream={streams[detail.id]} outcome={panel.outcome} onClose={close}
          icons={data.settings.model_icons} initialModel={panel.model || detail.rules?.test?.model}
          catalog={catalogs[detail.id]} onReload={() => load(detail.id, true)}
          onReset={() => openAccount(detail, 'test')} onStart={(options) => run(detail, 'test', options)} />}
        {panel?.type === 'settings' && <Settings data={data} catalogs={catalogs} onClose={close}
          tools={<Tools data={data} selected={selected} onFilter={setFilter} query={query} onQuery={setQuery}
            batch={batch} onBatch={runAll} refreshing={refreshing} onClose={close}
            onRefresh={() => { refresh(true); accounts.forEach((a) => load(a.id, true)); }} />}
          onSaved={() => { close(); refresh(); }} />}
      </Suspense>
    </Layout>
  );
}
