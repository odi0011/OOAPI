import React, { useEffect, useState } from 'react';
import {
  Alert, App as AntApp, Button, Checkbox, Collapse, Flex, Form, Modal, Popconfirm, Segmented, Skeleton, Space, Tabs, Tag, Typography,
} from 'antd';
import { CheckCircleOutlined, DeleteOutlined, EditOutlined, SyncOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { api } from './api';
import { AppIcon, fmtClock, Region } from './shared';
import AccountFacts from './AccountFacts';
import { ModelList } from './Models';
import RunHistory from './RunHistory';
import TaskRule, { RiskFields, ruleError, systemRule } from './TaskRule';

const kinds = ['test', 'checkin'];
const titles = { test: '测试配置', checkin: '签到配置' };

function RelayKeyManager({ account, onRefresh, onReload, stream }) {
  const { message } = AntApp.useApp();
  const keys = account.keys || [];
  const boundIds = keys.filter((item) => item.bound).map((item) => item.id);
  const [selected, setSelected] = useState(boundIds);
  const [pending, setPending] = useState('');
  const [error, setError] = useState('');
  const busy = !!pending || !!stream;
  const signature = keys.map((item) => `${item.id}:${item.bound}:${item.active}`).join(',');
  useEffect(() => {
    setSelected(account.keys?.filter((item) => item.bound).map((item) => item.id) || []);
  }, [account.id, signature]);
  if (!account.checkin_supported) return null;
  const activeId = keys.find((item) => item.active)?.id;
  const changed = selected.length !== boundIds.length || selected.some((id) => !boundIds.includes(id));
  async function save(body, sync = false) {
    if (busy) return;
    setPending(sync ? 'sync' : 'save');
    setError('');
    try {
      const result = await api(`/api/accounts/${account.id}/relay-keys${sync ? '/sync' : ''}`, { method: 'POST', body });
      message.success(sync ? `已同步 ${result.account.keys.length} 个可用 Key` : '已更新绑定 Key');
      await onRefresh();
      onReload(true);
    } catch (err) { setError(err.message); }
    finally { setPending(''); }
  }
  return <Flex vertical gap={8} className="relay-keys-box">
    <Flex justify="space-between" align="center" gap={8} wrap>
      <Flex align="center" gap={8} wrap><Typography.Text strong>API Key</Typography.Text>
        <Typography.Text type="secondary">已绑定 {boundIds.length} / {keys.length}</Typography.Text></Flex>
      <Button size="small" icon={<SyncOutlined aria-hidden />} loading={pending === 'sync'} disabled={busy || changed}
        onClick={() => save(undefined, true)}>同步 Key</Button>
    </Flex>
    {(error || account.key_sync_error) ? <Alert type="error" showIcon message={error || account.key_sync_error} /> :
      !keys.length && <Typography.Text type="secondary">请先在站点创建可用 Key，再点击同步。</Typography.Text>}
    {!!keys.length && <Flex vertical gap={6} className="relay-keys-list">
      {keys.map((item) => (
        <Flex key={item.id} align="center" gap={8} className="relay-key-row">
          <Checkbox aria-label={`绑定 ${item.name}`} checked={selected.includes(item.id)} disabled={busy}
            onChange={(event) => setSelected((prev) => event.target.checked
              ? [...prev, item.id] : prev.filter((id) => id !== item.id))} />
          <Flex vertical flex={1} className="relay-key-meta">
            <Typography.Text ellipsis={{ tooltip: item.name }}>{item.name}</Typography.Text>
            <Typography.Text type="secondary" ellipsis={{ tooltip: item.group }}>{[item.platform, item.group !== item.name && item.group,
              item.hint, item.multiplier != null && `${item.multiplier}×`].filter(Boolean).join(' · ')}</Typography.Text>
          </Flex>
          {item.id === activeId ? <Tag color="blue" bordered={false}>当前</Tag> :
            item.bound ? <Button size="small" type="link" disabled={busy || changed} onClick={() => save({ active_key_id: item.id })}>设为当前</Button> : null}
        </Flex>
      ))}
    </Flex>}
    {changed && <Button size="small" type="primary" disabled={!!stream} loading={pending === 'save'} onClick={() => save({ key_ids: selected })}>
      保存 Key 绑定（不勾选默认首个）
    </Button>}
  </Flex>;
}

function AccountRule({ kind, account, settings, catalog }) {
  const follow = Form.useWatch(['follow', kind]);
  const defaults = { ...settings.risk, ...settings.app_risk[account.app] };
  const model = catalog?.models?.find((m) => m.id === (account.profile?.selected_model || catalog?.selected));
  const rule = systemRule(settings, kind);
  return <Flex vertical gap={18}>
    <Form.Item name={['follow', kind]} noStyle>
      <Segmented aria-label={`${titles[kind]}来源`} block options={[
        { value: 'inherit', label: '跟随系统' }, { value: 'custom', label: '单独设置' },
      ]} />
    </Form.Item>
    {follow === 'custom' ? <>
      <TaskRule {...{ kind, account, settings, catalog }} />
      <Collapse size="small" items={[{ key: kind, label: '重试与风控', children:
        <RiskFields path={[kind, 'risk']} defaults={defaults} /> }]} />
    </> : <Flex vertical gap={12} className="rule-preview">
      <Typography.Text strong>{rule.enabled ? (rule.mode === 'daily' ? `指定时间 · ${rule.times.join('、')}` :
        `每日 ${rule.start} 起，每 ${rule.interval} 分钟`) : '定时已关闭'}</Typography.Text>
      {rule.enabled && <Typography.Text>执行日：{rule.weekdays.length === 7 ? '每天' : rule.weekdays.map((n) => `周${'一二三四五六日'[n - 1]}`).join('、')}</Typography.Text>}
      {kind === 'test' ? <>
        <Typography.Text>定时与批量测试：{rule.test_type === 'model' ? '模型连接测试' : '账号状态查询'}</Typography.Text>
        <Typography.Text>测试模型：{model?.name || catalog?.selected || '自动选择'}</Typography.Text>
        <Typography.Text>提示词：{settings.chat_prompt}</Typography.Text>
        <Typography.Text>描述词：{settings.test_descriptions[account.app] || settings.test_description || '上游原文'}</Typography.Text>
      </> : <Typography.Text>当日已签则跳过：{rule.skip_checked ? '是' : '否'}</Typography.Text>}
      <Typography.Text type="secondary">{defaults.enabled ? `重试 ${defaults.max_retries} 次 · 超时 ${defaults.timeout_sec} 秒 · 冷却 ${defaults.cooldown_sec} 秒` : '风控已关闭'}</Typography.Text>
    </Flex>}
  </Flex>;
}

function initialRules(account, settings) {
  const values = { follow: {} };
  for (const kind of kinds) {
    const custom = account.rules?.[kind];
    const previouslyOff = account[`enabled_${kind}`] === false;
    values.follow[kind] = custom || previouslyOff ? 'custom' : 'inherit';
    values[kind] = custom || { ...systemRule(settings, kind), ...(previouslyOff ? { enabled: false } : {}) };
  }
  return values;
}

export default function AccountDetail(props) {
  const {
    account, app, settings, catalog, onReload, initialTab, onClose, onRun, onTest, stream, onRefresh, onEdit,
    canUpdate = true, canDelete = true, canExecute = true,
  } = props;
  const { message } = AntApp.useApp();
  const [form] = Form.useForm();
  const availableKinds = canUpdate ? (account.checkin_supported === false ? ['test'] : kinds) : [];
  const [initial] = useState(() => initialRules(account, settings));
  const [tab, setTab] = useState(() => (account.checkin_supported === false && initialTab === 'checkin'
    ? 'overview' : initialTab || 'overview'));
  const [runs, setRuns] = useState(null);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const path = `/api/accounts/${account.id}`;
  const resetLabel = account.app.startsWith('trae') ? '重置设备并解除冷却' : '解除冷却';
  useEffect(() => {
    if (tab !== 'history') return;
    const controller = new AbortController();
    setError('');
    api(path, { signal: controller.signal }).then((result) => setRuns(result.runs))
      .catch((err) => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, [tab, path, retry, account.latest_checkin?.id, account.latest_test?.id, account.latest_chat?.id]);

  async function update(action) {
    if (saving) return;
    const body = { rules: {} };
    if (action === 'save') {
      const values = form.getFieldsValue(true);
      for (const kind of availableKinds) {
        if (values.follow[kind] !== 'custom') continue;
        const problem = ruleError(values[kind]);
        if (problem) { setTab(kind); message.error(problem); return; }
        body.rules[kind] = values[kind];
      }
    }
    setSaving(true);
    try {
      if (action === 'delete') await api(path, { method: 'DELETE' });
      if (action === 'reset') await api(`${path}/reset-risk`, { method: 'POST' });
      if (action === 'save') await api(path, { method: 'PATCH', body });
      message.success({ delete: '已删除账户', reset: '已解除冷却', save: '账户配置已保存' }[action]);
      if (action !== 'reset') onClose();
      onRefresh();
    } catch (err) { message.error(err.message); }
    finally { setSaving(false); }
  }

  const overview = <Flex vertical gap={18}>
    <AccountFacts detailed {...{ account, app, catalog }} />
    {canUpdate && app.login_mode === 'relay' && <RelayKeyManager {...{ account, onRefresh, onReload, stream }} />}
    {(app.login_mode !== 'relay' || account.key_bound) && <ModelList app={app} catalog={catalog} icons={settings.model_icons}
      onReload={() => onReload()} onTest={canExecute ? onTest : null} />}
    {account.cooldown_until * 1000 > Date.now() && <Alert type="warning" showIcon
      message={`冷却至 ${fmtClock(account.cooldown_until)} · ${account.cooldown_reason}`} />}
    {(canUpdate || canDelete) && <Space wrap>
      {canUpdate && <Button onClick={onEdit} disabled={saving || !!stream} icon={<EditOutlined aria-hidden />}>编辑</Button>}
      {canUpdate && (account.app.startsWith('trae') || account.cooldown_until) && <Popconfirm title={`${resetLabel}？`} onConfirm={() => update('reset')}>
        <Button disabled={saving || !!stream}>{resetLabel}</Button>
      </Popconfirm>}
      {canDelete && <Popconfirm title={`删除「${account.name}」？`} onConfirm={() => update('delete')} okText="删除" okButtonProps={{ danger: true }}>
        <Button danger disabled={saving || !!stream} icon={<DeleteOutlined aria-hidden />}>删除</Button>
      </Popconfirm>}
    </Space>}
  </Flex>;
  return <Modal open centered className="panel-modal account-detail" width={680} onCancel={onClose}
    title={<Flex gap={10} align="center" className="modal-identity"><AppIcon app={app} size={34} />
      <Typography.Text strong ellipsis={{ tooltip: account.name }}>{account.name}</Typography.Text>
      <Typography.Text type="secondary" ellipsis>{app.short}</Typography.Text><Region app={app} /></Flex>}
    footer={<Flex gap={10} justify="end" wrap>
      {canUpdate && (dirty || availableKinds.includes(tab)) ? <>
        <Button onClick={onClose}>取消</Button>
        <Button type="primary" loading={saving} onClick={() => update('save')}>保存配置</Button>
      </> : canExecute ? <>
        <Button icon={<ThunderboltOutlined aria-hidden />} onClick={() => onTest()}
          disabled={stream?.kind === 'checkin' || (app.login_mode === 'relay' && !account.key_bound)}>
          {stream?.kind === 'test' ? '查看测试' : '测试连接'}
        </Button>
        {account.checkin_supported !== false && <Button type="primary" icon={<CheckCircleOutlined aria-hidden />} onClick={() => onRun(account, 'checkin')}
          loading={stream?.kind === 'checkin'} disabled={stream?.kind === 'test'}>签到</Button>}
      </> : <Button onClick={onClose}>关闭</Button>}
    </Flex>}>
    {stream && <Alert type="info" message={stream.text || stream.status} />}
    <Form form={form} layout="vertical" initialValues={initial} requiredMark={false} onValuesChange={() => setDirty(true)}>
      <Tabs activeKey={tab} onChange={setTab} tabBarGutter={20} items={[
        { key: 'overview', label: '账户详情', children: overview },
        ...availableKinds.map((kind) => ({ key: kind, label: titles[kind], children: <AccountRule {...{ kind, account, settings, catalog }} /> })),
        { key: 'history', label: '运行记录', children: error ? <Alert type="error" message={error} action={<Button onClick={() => setRetry(retry + 1)}>重试</Button>} /> :
          runs ? <RunHistory runs={runs} /> : <Skeleton active /> },
      ]} />
    </Form>
  </Modal>;
}
