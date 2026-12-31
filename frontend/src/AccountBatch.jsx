import { canBindGroup } from './hostingReview.mjs';
import React, { useState } from 'react';
import { App, Flex, Form, Input, InputNumber, Modal, Select, Switch, Typography } from 'antd';
import { GroupIcon } from './GroupIcon';
import { ModelIcon } from './Models';
import { ProxyTag } from './proxyTags';
import TaskRule, { systemRule } from './TaskRule';
import { api } from './api';

const labels = { groups: '所属分组', proxy: '代理节点', checkin: '定时签到', test: '对话测试', image: '生图测试' };
const choices = (obj) => Object.entries(obj).map(([value, label]) => ({ value, label }));

export default function AccountBatch({ ids, accounts, settings, catalogs, config, onClose, onDone }) {
  const [form] = Form.useForm();
  const [kind, K] = useState('groups');
  const [mode, M] = useState('add');
  const [busy, B] = useState(false);
  const { message, modal } = App.useApp();
  const selected = accounts.filter((a) => ids.includes(a.id));
  const supported = selected.filter((a) => (
    kind === 'image' ? a.app === 'openai' && a.profile?.official_auth_mode === 'chatgpt_oauth'
      : kind === 'checkin' ? a.checkin_supported !== false : true
  ));
  const blocked = kind === 'groups' && mode !== 'remove' && selected.some(a => !canBindGroup(a));
  const task = ['checkin', 'test', 'image'].includes(kind);
  const groups = [...(config.choices || []), ...(mode === 'remove' ? config.disabled || [] : [])];
  const common = (key) => {
    const lists = supported.map((a) => catalogs[a.id]?.[key] || []);
    return (lists[0] || []).filter((m) => lists.every((list) => list.some((x) => x.id === m.id)));
  };
  const catalog = { models: common('models'), hiddenModels: common('hiddenModels') };
  const images = common('imageModels');
  const proxies = (settings.proxies || []).filter((p) => p.enabled !== false);

  const submit = async () => {
    if (blocked) return;
    const values = await form.validateFields();
    const body = { ids, kind, mode, groups: values.groups, proxy: values.proxy };
    if (task && mode === 'custom') body.rule = form.getFieldsValue(true)[kind];
    const apply = async () => {
      B(true);
      try {
        const result = await api('/api/hosting/batch', { method: 'POST', body });
        message.success(`已修改 ${result.updated} 个账户${result.skipped.length ? `，跳过 ${result.skipped.length} 个不支持的账户` : ''}`);
        onDone();
      } catch (e) {
        message.error(e.message);
      } finally {
        B(false);
      }
    };
    if (kind === 'groups' && mode !== 'add') {
      const names = groups.filter((g) => values.groups.includes(g.id)).map((g) => g.name).join('、');
      modal.confirm({
        title: `${mode === 'replace' ? '替换' : '移除'} ${ids.length} 个账户的分组？`,
        content: mode === 'replace' ? `仅保留以下分组，其他分组关联将移除。${names}` : `将移除以下分组关联。${names}`,
        okText: '确认修改',
        cancelText: '取消',
        onOk: apply,
      });
    } else {
      await apply();
    }
  };

  return (
    <Modal
      open
      title={`批量修改 · 已选 ${ids.length} 个账户`}
      onCancel={onClose}
      onOk={submit}
      okText="应用修改"
      cancelText="取消"
      confirmLoading={busy}
      okButtonProps={{ disabled: blocked || !supported.length || selected.length !== ids.length }}
    >
      <Form layout="vertical" form={form} initialValues={{ test: systemRule(settings, 'test'), checkin: systemRule(settings, 'checkin'), image: settings.image_rule }}>
        <Flex gap={12} style={{ marginBlock: 14 }}>
          <Select
            aria-label="修改项目"
            style={{ flex: 1 }}
            options={choices(labels)}
            value={kind}
            onChange={(v) => { K(v); M(v === 'groups' ? 'add' : 'custom'); form.resetFields(); }}
          />
          {kind !== 'proxy' && (
            <Select
              aria-label="修改方式"
              style={{ flex: 1 }}
              value={mode}
              options={choices(task
                ? { custom: '统一设置', enable: '仅开启', disable: '仅关闭', inherit: '恢复跟随系统' }
                : { add: '加入分组', remove: '移除分组', replace: '替换全部分组' })}
              onChange={(v) => { M(v); form.resetFields(['groups']); }}
            />
          )}
        </Flex>
        {kind === 'groups' && (
          <Form.Item label="目标分组" name="groups"
            help={blocked ? '所选账户中有未审核通过或已撤回的账户，只能移除分组' : undefined}
            validateStatus={blocked ? 'warning' : undefined} rules={[{ required: true, message: '请选择分组' }]}>
            <Select
              disabled={blocked}
              mode="multiple"
              optionFilterProp="keywords"
              options={groups.map((g) => ({
                value: g.id,
                keywords: g.name,
                label: <span className="entity-opt"><GroupIcon apps={g.apps || []} size={18} /><span>{g.name}</span></span>,
              }))}
            />
          </Form.Item>
        )}
        {kind === 'proxy' && (
          <Form.Item label="切换至" name="proxy" rules={[{ required: true, message: '请选择代理节点' }]}>
            <Select
              showSearch
              optionFilterProp="keywords"
              options={proxies.map((p) => ({
                value: p.id,
                keywords: [p.name, p.region, p.port, p.note, p.id].filter(Boolean).join(' '),
                label: <ProxyTag proxy={p} />,
              }))}
              optionRender={(opt) => {
                const p = proxies.find((item) => item.id === opt.value);
                if (!p) return opt.label;
                return (
                  <Flex align="center" justify="space-between" gap={8}>
                    <ProxyTag proxy={p} />
                    {p.note && <Typography.Text type="secondary" ellipsis style={{ fontSize: 12, maxWidth: 200 }}>{p.note}</Typography.Text>}
                  </Flex>
                );
              }}
            />
          </Form.Item>
        )}
        {task && supported.length < ids.length && (
          <Typography.Paragraph type="secondary">
            适用 {supported.length} 个账户，跳过 {ids.length - supported.length} 个不支持的账户
          </Typography.Paragraph>
        )}
        {task && mode === 'custom' && supported.length > 0 && (kind === 'image' ? (
          <>
            <Form.Item label="定时生图" name={['image', 'enabled']} valuePropName="checked"><Switch /></Form.Item>
            <Form.Item label="间隔（分钟）" name={['image', 'interval']}><InputNumber precision={0} min={1} max={10080} /></Form.Item>
            <Form.Item label="生图模型" name={['image', 'model']}>
              <Select
                options={images.map((m) => ({
                  value: m.id,
                  label: (
                    <span className="entity-opt">
                      <ModelIcon app={{ id: 'openai', icon: '/static/icons/openai.png' }} model={m} icons={settings?.model_icons || {}} size={16} />
                      <span>{m.name || m.id}</span>
                    </span>
                  ),
                }))}
              />
            </Form.Item>
            <Form.Item label="图片描述" name={['image', 'prompt']}><Input.TextArea rows={4} maxLength={1000} /></Form.Item>
          </>
        ) : <TaskRule key={kind} kind={kind} account={supported[0]} settings={settings} catalog={catalog} />)}
      </Form>
    </Modal>
  );
}
