import { DEFAULT_IMAGE_PROMPT } from './imagePrompt';
import React, { useEffect, useState } from 'react';
import {
  Alert, Input, InputNumber, Switch, Select, App as AntApp, Button, Collapse, Flex, Form, Modal, Popconfirm, Segmented, Skeleton, Space, Tabs, Typography,
} from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { CheckCircleOutlined, DeleteOutlined, DollarOutlined, EditOutlined, SyncOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { AccountBillingModal } from './AccountBillingModal';
import { api } from './api';
import { AppIcon, fmtClock, Region } from './shared';
import AccountFacts from './AccountFacts';
import OpenAIDotPanel from './OpenAIDotPanel';
import { ModelIcon, ModelList } from './Models';
import RelayKeyTags from './RelayKeyTags';
import RunHistory from './RunHistory';
import TaskRule, { RiskFields, ruleError, systemRule } from './TaskRule';

const kinds = ['test', 'checkin'];
const titles = { test: '测试配置', checkin: '签到配置' };

function RelayKeyManager({ account, app, onRefresh, onReload, stream }) {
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
  const changed = selected.length !== boundIds.length || selected.some((id) => !boundIds.includes(id));
  async function save(sync = false) {
    if (busy) return;
    setPending(sync ? 'sync' : 'save');
    setError('');
    try {
      const result = await api(`/api/accounts/${account.id}/relay-keys${sync ? '/sync' : ''}`, {
        method: 'POST',
        ...(sync ? { timeout: 120000 } : { body: { key_ids: selected } }),
      });
      message.success(sync ? `已同步 ${result.account.keys.length} 个可用 API Key` : '已更新绑定 API Key');
      await onRefresh();
      onReload(true);
    } catch (err) { setError(err.message); }
    finally { setPending(''); }
  }
  return <Flex vertical gap={9} className="relay-keys-box">
    <Flex justify="space-between" align="center" gap={8} wrap>
      <Flex align="center" gap={8} wrap><Typography.Text strong>API Key</Typography.Text>
        <Typography.Text type="secondary">已绑定 {boundIds.length} / {keys.length}</Typography.Text></Flex>
      <Button size="small" icon={<SyncOutlined aria-hidden />} loading={pending === 'sync'} disabled={busy || changed}
        onClick={() => save(true)}>同步 API Key</Button>
    </Flex>
    {(error || account.key_sync_error)
      ? <Alert type="error" showIcon message={error || account.key_sync_error} />
      : !keys.length && <Typography.Text type="secondary">请先在站点创建可用 API Key，再点击同步。</Typography.Text>}
    {!!keys.length && <RelayKeyTags keys={keys} selected={selected} disabled={busy}
      fallbackIcon={app?.icon} label={`${account.name} API Key`} onChange={setSelected} />}
    {!!keys.length && <Typography.Text type="secondary" className="relay-keys-hint">
      同模型自动选择最低倍率，失败按倍率顺延调度
    </Typography.Text>}
    {changed && <Flex justify="flex-end">
      <Button size="small" type="primary" disabled={!!stream} loading={pending === 'save'} onClick={() => save(false)}>
        保存 API Key 绑定（不勾选默认首个）
      </Button>
    </Flex>}
  </Flex>;
}

function AccountRule({ kind, account, app, settings, catalog }) {
  const follow = Form.useWatch(['follow', kind]);
  const defaults = { ...settings.risk, ...settings.app_risk[account.app] };
  const model = [...(catalog?.models || []), ...(catalog?.hiddenModels || [])].find((m) => m.id === (account.profile?.selected_model || catalog?.selected));
  const rule = systemRule(settings, kind);
  return <Flex vertical gap={18}>
    <Form.Item name={['follow', kind]} noStyle>
      <Segmented aria-label={`${titles[kind]}来源`} block options={[
        { value: 'inherit', label: '跟随系统' }, { value: 'custom', label: '单独设置' },
      ]} />
    </Form.Item>
    {follow === 'custom' ? <>
      <TaskRule {...{ kind, account, app, settings, catalog }} />
      <Collapse size="small" items={[{ key: kind, label: '重试与风控', children:
        <RiskFields path={[kind, 'risk']} defaults={defaults} /> }]} />
    </> : <Flex vertical gap={12} className="rule-preview">
      <Typography.Text strong>{rule.enabled ? (rule.mode === 'daily' ? `指定时间 · ${rule.times.join('、')}` :
        `每日 ${rule.start} 起，每 ${rule.interval} 分钟`) : '定时已关闭'}</Typography.Text>
      {rule.enabled && <Typography.Text>执行日：{rule.weekdays.length === 7 ? '每天' : rule.weekdays.map((n) => `周${'一二三四五六日'[n - 1]}`).join('、')}</Typography.Text>}
      {kind === 'test' ? <>
        <Typography.Text>定时与批量测试：{rule.test_type === 'model' ? '模型连接测试' : '账户状态查询'}</Typography.Text>
        <Typography.Text>
          <span className="entity-cell">
            <span>测试模型：</span>
            {(model || catalog?.selected) && <ModelIcon app={app} model={model || { id: catalog.selected, name: catalog.selected }} icons={settings.model_icons} size={16} />}
            <span>{model?.name || catalog?.selected || '自动选择'}</span>
          </span>
        </Typography.Text>
        <Typography.Text>提示词：{settings.chat_prompts?.length > 1 ? settings.chat_prompts.length+' 条随机选取' : settings.chat_prompt}</Typography.Text>
        <Typography.Text>描述词：{settings.test_descriptions[account.app] || settings.test_description || '上游原文'}</Typography.Text>
      </> : <Typography.Text>当日已签则跳过：{rule.skip_checked ? '是' : '否'}</Typography.Text>}
      <Typography.Text type="secondary">{defaults.enabled ? `重试 ${defaults.max_retries} 次 · 超时 ${defaults.timeout_sec} 秒 · 冷却 ${defaults.cooldown_sec} 秒` : '风控已关闭'}</Typography.Text>
    </Flex>}
  </Flex>;
}

function initialRules(account, settings) {
  const values = { follow: { image: account.rules?.image ? 'custom' : 'inherit' }, image: { enabled:true, interval:300, model:'gpt-image-2',
    prompt:DEFAULT_IMAGE_PROMPT, ...settings.image_rule, ...account.rules?.image } };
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
    canUpdate = true, canDelete = true, canExecute = true, canBill = false,
  } = props;
  const { message } = AntApp.useApp();
  const [form] = Form.useForm();
  const availableKinds = canUpdate ? (account.checkin_supported === false ? ['test'] : kinds) : [];
  const ownImage = Form.useWatch(['follow','image'], form) === 'custom';
  const imageConfig = canUpdate && account.app === 'openai' && account.profile?.official_auth_mode === 'chatgpt_oauth';
  const [initial] = useState(() => canUpdate ? initialRules(account, settings) : {});
  const [tab, setTab] = useState(() => (account.checkin_supported === false && initialTab === 'checkin'
    ? 'overview' : initialTab || 'overview'));
  const [runs, setRuns] = useState(null);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [saving, setSaving] = useState(false);
  const [billingOpen, setBillingOpen] = useState(false);
  const [dirty, setDirty] = useState(false);
  const path = `/api/accounts/${account.id}`;
  const resetLabel = account.app.startsWith('trae') ? '重置设备并解除冷却' : '解除冷却';
  useEffect(() => {
    if (tab !== 'history') return;
    const controller = new AbortController();
    setError('');
    api(props.ownerActions?"/api/hosting/"+account.id+"/runs":path, { signal: controller.signal }).then((result) => setRuns(props.ownerActions?result:result.runs))
      .catch((err) => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, [tab, path, retry, account.latest_checkin?.id, account.latest_test?.id, account.latest_chat?.id]);

  async function update(action) {
    if (saving) return;
    const body = { rules: {} };
    if (action === 'save') {
      const values = form.getFieldsValue(true);
      if (imageConfig && values.follow.image === 'custom') {
        const rule = values.image;
        if (!Number.isInteger(rule.interval) || rule.interval < 1 || rule.interval > 10080 || !rule.prompt?.trim()) {
          setTab('image'); message.error('请输入提示词和 1 至 10080 分钟的执行间隔'); return;
        }
        body.rules.image = rule;
      }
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
    {props.ownerActions}
    <AccountFacts detailed {...{ account, app, catalog }} />
    {account.app === 'openai' && account.profile?.official_auth_mode === 'chatgpt_oauth' && canUpdate && <OpenAIDotPanel account={account} onRefresh={onRefresh} disabled={saving || !!stream} />}
    {canUpdate && app.login_mode === 'relay' && <RelayKeyManager {...{ account, app, onRefresh, onReload, stream }} />}
    {app.chat_supported === false ? (
      <Alert type="info" showIcon message="签到与积分账户"
        description="当前授权仅支持每日签到、状态探测与余额查询，上游未开放模型对话接口。" />
    ) : (app.login_mode !== 'relay' || account.key_bound) && <ModelList app={app} catalog={catalog} icons={settings.model_icons}
      onReload={() => onReload()} onTest={canExecute ? onTest : null} />}
    {account.cooldown_until * 1000 > Date.now() && <Alert type="warning" showIcon
      message={`冷却至 ${fmtClock(account.cooldown_until)} · ${account.cooldown_reason}`} />}
  </Flex>;
  return <Modal open centered className="panel-modal account-detail" width={680} onCancel={onClose}
    title={<Flex gap={8} align="center" className="modal-identity" style={{ paddingRight: 28 }}>
      <AppIcon app={app} size={34} />
      <Typography.Text strong ellipsis={{ tooltip: account.name }}>{account.name}</Typography.Text>
      <Typography.Text type="secondary" ellipsis>{app.short}</Typography.Text>
      <Region app={app} />
      {canBill && (
        <Tooltip title="成本与毛利">
          <Button shape="circle" size="small" onClick={() => setBillingOpen(true)} disabled={saving || !!stream}
            aria-label="成本与毛利" icon={<DollarOutlined aria-hidden />} />
        </Tooltip>
      )}
      {canUpdate && (
        <Tooltip title="编辑账户">
          <Button shape="circle" size="small" onClick={onEdit} disabled={saving || !!stream}
            aria-label="编辑账户" icon={<EditOutlined aria-hidden />} />
        </Tooltip>
      )}
      {canDelete && (
        <Popconfirm title={`删除「${account.name}」？`} onConfirm={() => update('delete')} okText="删除" okButtonProps={{ danger: true }}>
          <Tooltip title="删除账户">
            <Button shape="circle" size="small" danger disabled={saving || !!stream}
              aria-label="删除账户" icon={<DeleteOutlined aria-hidden />} />
          </Tooltip>
        </Popconfirm>
      )}
    </Flex>}
    footer={<Flex gap={8} justify="end" wrap>
      {canUpdate && (dirty || tab === 'image' || availableKinds.includes(tab)) ? <>
        <Button onClick={onClose}>取消</Button>
        <Button type="primary" loading={saving} onClick={() => update('save')}>保存配置</Button>
      </> : (canExecute || (canUpdate && (account.app.startsWith('trae') || account.cooldown_until))) ? <>
        {canUpdate && (account.app.startsWith('trae') || account.cooldown_until) && <Popconfirm title={`${resetLabel}？`} onConfirm={() => update('reset')}>
          <Button disabled={saving || !!stream}>{resetLabel}</Button>
        </Popconfirm>}
        {canExecute && <Button icon={<ThunderboltOutlined aria-hidden />}
          onClick={() => (app.chat_supported === false ? onRun(account, 'test') : onTest())}
          loading={app.chat_supported === false && stream?.kind === 'test'}
          disabled={stream?.kind === 'checkin' || (app.login_mode === 'relay' && !account.key_bound)}>
          {app.chat_supported === false ? '探测状态' : (stream?.kind === 'test' ? '查看测试' : '测试连接')}
        </Button>}
        {canExecute && account.checkin_supported !== false && <Button type="primary" icon={<CheckCircleOutlined aria-hidden />} onClick={() => onRun(account, 'checkin')}
          loading={stream?.kind === 'checkin'} disabled={stream?.kind === 'test'}>签到</Button>}
      </> : <Button onClick={onClose}>关闭</Button>}
    </Flex>}>
    {stream && <Alert type="info" message={stream.text || stream.status} />}
    <Form form={form} layout="vertical" initialValues={initial} requiredMark={false} onValuesChange={() => setDirty(true)}>
      <Tabs activeKey={tab} onChange={setTab} tabBarGutter={20} items={[
        { key: 'overview', label: '账户详情', children: overview },
        ...availableKinds.map((kind) => ({ key: kind, label: titles[kind], children: <AccountRule {...{ kind, account, app, settings, catalog }} /> })),
        ...(imageConfig ? [{key:'image',label:'生图测试',children:<>
          <Form.Item name={['follow','image']}>
            <Segmented block options={[{label:'跟随系统',value:'inherit'},{label:'单独设置',value:'custom'}]}/>
          </Form.Item>
          {!ownImage ? <Flex vertical gap={10}>
            <Typography.Text>{settings.image_rule?.enabled ? '每 '+settings.image_rule.interval+' 分钟' : '未启用'} · {settings.image_rule?.model}</Typography.Text>
            <Typography.Text type="secondary">{settings.image_prompts?.length > 1 ? settings.image_prompts.length+' 条提示词随机选取' : settings.image_rule?.prompt}</Typography.Text>
          </Flex> : <>
          <Form.Item label="定时生图" name={['image','enabled']} valuePropName="checked"><Switch /></Form.Item>
          <Form.Item label="间隔（分钟）" name={['image','interval']}>
            <InputNumber min={1} max={10080} precision={0} style={{width:'100%'}} />
          </Form.Item>
          <Form.Item label="生图模型" name={['image','model']}>
            <Select loading={catalog?.loading} options={(catalog?.imageModels || []).map(m=>({
              value:m.id,label:<Space><ModelIcon app={app} model={m} icons={settings.model_icons}/>{m.name || m.id}</Space>
            }))}/>
          </Form.Item>
          <Form.Item label="图片描述" name={['image','prompt']}><Input.TextArea rows={4} maxLength={1000}/></Form.Item></>}
        </>}] : []),
        { key: 'history', label: '运行记录', children: error ? <Alert type="error" message={error} action={<Button onClick={() => setRetry(retry + 1)}>重试</Button>} /> :
          runs ? <RunHistory runs={runs} /> : <div role="status" aria-label="正在加载运行记录" aria-busy="true"><Skeleton title={false} active /></div> },
      ]} />
    </Form>
    {canBill && <AccountBillingModal account={account} app={app} icons={settings.model_icons} open={billingOpen} onClose={() => setBillingOpen(false)} />}
  </Modal>;
}
