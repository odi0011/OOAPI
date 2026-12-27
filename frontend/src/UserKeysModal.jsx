import { KeyCopy } from './KeyCopy';
import React, { useCallback, useEffect, useState } from 'react';
import {
  Alert, App as AntApp, Button, Flex, Form, Input, InputNumber, Modal, Popconfirm, Select, Space, Switch, Table, Tabs, Tag, Typography,
} from 'antd';
import { DeleteOutlined, EditOutlined, KeyOutlined, PlusOutlined } from '@ant-design/icons';
import { api } from './api';
import { fmtDuration, fmtOD } from './shared';
import { dateTimeError, keyQuotaError, odLimitError, rpmLimitError } from './formValidation.mjs';

const validationRule = (check) => ({
  validator: (_, value) => {
    const error = check(value);
    return error ? Promise.reject(new Error(error)) : Promise.resolve();
  },
});

export default function UserKeysModal({ open, onClose }) {
  const { message } = AntApp.useApp();
  const [groups, setGroups] = useState([]);
  const [gateway, setGateway] = useState({ api_prefix: '/v1', public_base_url: '', currency_name: 'OD币' });
  const [keys, setKeys] = useState([]);
  const [logs, setLogs] = useState([]);
  const [loading, setLoading] = useState(false);
  const [editing, setEditing] = useState(null);
  const [saving, setSaving] = useState(false);

  const [form] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [gRes, kRes, uRes] = await Promise.all([
        api('/api/my/groups'),
        api('/api/my/keys'),
        api('/api/my/usage?limit=50'),
      ]);
      setGroups(gRes.groups || []);
      if (gRes.gateway) setGateway(gRes.gateway);
      setKeys(kRes.keys || []);
      setLogs(uRes.logs || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => { if (open) load(); }, [open, load]);

  function openEditor(item) {
    setEditing(item || {});
    form.setFieldsValue(item ? {
      name: item.name,
      group_id: item.group_id,
      allowed_ips: (item.allowed_ips || []).join('\n'),
      allowed_models: (item.allowed_models || []).join('\n'),
      quota_limit_od: item.quota_limit_od,
      daily_limit_od: item.daily_limit_od,
      weekly_limit_od: item.weekly_limit_od,
      rpm_limit: item.rpm_limit,
      expires_at: item.expires_at || '',
      enabled: item.enabled,
    } : {
      name: '',
      group_id: groups[0]?.id,
      allowed_ips: '',
      allowed_models: '',
      quota_limit_od: null,
      daily_limit_od: null,
      weekly_limit_od: null,
      rpm_limit: null,
      expires_at: '',
      enabled: true,
    });
  }

  async function saveKey() {
    const vals = await form.validateFields();
    setSaving(true);
    try {
      const payload = {
        name: vals.name,
        group_id: vals.group_id,
        allowed_ips: vals.allowed_ips || '',
        allowed_models: vals.allowed_models || '',
        quota_limit_od: vals.quota_limit_od ?? null,
        daily_limit_od: vals.daily_limit_od ?? null,
        weekly_limit_od: vals.weekly_limit_od ?? null,
        rpm_limit: vals.rpm_limit ?? null,
        expires_at: vals.expires_at || '',
        enabled: vals.enabled !== false,
      };
      if (editing?.id) {
        await api(`/api/my/keys/${editing.id}`, { method: 'PATCH', body: payload });
        message.success('API Key 已更新');
      } else {
        await api('/api/my/keys', { method: 'POST', body: {...payload, masked_only:true} });
        message.success('API Key 已创建');
      }
      setEditing(null);
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function deleteKey(id) {
    try {
      await api(`/api/my/keys/${id}`, { method: 'DELETE' });
      message.success('API Key 已删除');
      load();
    } catch (err) {
      message.error(err.message);
    }
  }

  const origin = gateway.public_base_url || window.location.origin;
  const endpointBase = `${origin}${gateway.api_prefix || '/v1'}`;

  const examples = [
    {
      key: 'openai',
      label: 'OpenAI 端',
      code: `curl -X POST "${endpointBase}/chat/completions" \\\n  -H "Authorization: Bearer sk-od-你的API-Key" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"gpt-4o","messages":[{"role":"user","content":"你好"}]}'`,
    },
    {
      key: 'claude',
      label: 'Claude 端',
      code: `curl -X POST "${endpointBase}/messages" \\\n  -H "x-api-key: sk-od-你的API-Key" \\\n  -H "anthropic-version: 2023-06-01" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"claude-sonnet-4","max_tokens":1024,"messages":[{"role":"user","content":"你好"}]}'`,
    },
    {
      key: 'gemini',
      label: 'Google Gemini 端',
      code: `curl -X POST "${endpointBase}/models/gemini-2.5-pro:generateContent" \\\n  -H "x-goog-api-key: sk-od-你的API-Key" \\\n  -H "Content-Type: application/json" \\\n  -d '{"contents":[{"role":"user","parts":[{"text":"你好"}]}]}'`,
    },
    {
      key: 'plain',
      label: '普通通用端',
      code: `curl -X POST "${endpointBase}/chat" \\\n  -H "Authorization: Bearer sk-od-你的API-Key" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"gpt-4o","prompt":"你好"}'`,
    },
  ];

  return (
    <Modal
      open={open}
      centered
      width={860}
      title={<Space><KeyOutlined aria-hidden /><span>API Key 与四端统一网关（1 OD币 = 1 USD）</span></Space>}
      footer={null}
      onCancel={onClose}
      destroyOnHidden
    >
      <Tabs
        items={[
          {
            key: 'keys',
            label: `我的 API Key (${keys.length})`,
            children: (
              <Flex vertical gap={12}>
                <Flex justify="space-between" align="center" wrap gap={8}>
                  <Typography.Text type="secondary">
                    当前统一网关地址：<Typography.Text code copyable>{endpointBase}</Typography.Text>
                  </Typography.Text>
                  <Button
                    type="primary"
                    size="small"
                    icon={<PlusOutlined aria-hidden />}
                    disabled={!groups.length}
                    onClick={() => openEditor(null)}
                  >
                    创建 API Key
                  </Button>
                </Flex>
                {!groups.length && (
                  <Alert type="warning" showIcon message="当前暂无可用账户分组，请联系超级管理员创建公开分组或为您授权专属分组。" />
                )}
                <Table
                  size="small"
                  rowKey="id"
                  loading={loading}
                  dataSource={keys}
                  pagination={{ pageSize: 10, showSizeChanger: false, hideOnSinglePage: true }}
                  columns={[
                    {
                      title: '名称 / API Key',
                      render: (_, k) => (
                        <Flex vertical gap={2}>
                          <Space size={6}>
                            <span>{k.name}</span>
                            <Tag color="blue" bordered={false}>{k.group_name}</Tag>
                            {!k.enabled && <Tag bordered={false}>已停用</Tag>}
                          </Space>
                          <KeyCopy item={k} />
                        </Flex>
                      ),
                    },
                    {
                      title: 'OD币用量 / 总额度',
                      render: (_, k) => `${fmtOD(k.used_od)} / ${k.quota_limit_od == null ? '不限' : fmtOD(k.quota_limit_od)}`,
                    },
                    {
                      title: 'IP / 模型限制',
                      render: (_, k) => (
                        <Space size={4} wrap>
                          <Tag bordered={false}>{k.allowed_ips?.length ? `${k.allowed_ips.length} 条 IP` : '不限 IP'}</Tag>
                          <Tag bordered={false}>{k.allowed_models?.length ? `${k.allowed_models.length} 个模型` : '全部模型'}</Tag>
                        </Space>
                      ),
                    },
                    {
                      title: '操作',
                      width: 90,
                      render: (_, k) => (
                        <Space size={4}>
                          <Button size="small" type="text" aria-label={`编辑 ${k.name}`} icon={<EditOutlined />} onClick={() => openEditor(k)} />
                          <Popconfirm title="确认删除此 API Key？" onConfirm={() => deleteKey(k.id)}>
                            <Button size="small" type="text" danger aria-label={`删除 ${k.name}`} icon={<DeleteOutlined />} />
                          </Popconfirm>
                        </Space>
                      ),
                    },
                  ]}
                />
              </Flex>
            ),
          },
          {
            key: 'docs',
            label: '四端接入指南',
            children: (
              <Tabs
                type="card"
                items={examples.map((ex) => ({
                  key: ex.key,
                  label: ex.label,
                  children: (
                    <Typography.Paragraph copyable={{ text: ex.code }}>
                      <pre style={{ margin: 0, overflowX: 'auto' }}>{ex.code}</pre>
                    </Typography.Paragraph>
                  ),
                }))}
              />
            ),
          },
          {
            key: 'usage',
            label: 'OD币账单与日志',
            children: (
              <Table
                size="small"
                rowKey="id"
                loading={loading}
                className="record-table"
                rowClassName={(r) => Number(r.status_code) !== 200 ? 'record-failed-row' : ''}
                dataSource={logs}
                pagination={{ pageSize: 8, showSizeChanger: false }}
                columns={[
                  { title: '时间', dataIndex: 'created_at', width: 150 },
                  { title: '协议', dataIndex: 'protocol', width: 90, render: (p) => <Tag bordered={false}>{p}</Tag> },
                  { title: '模型', dataIndex: 'model', ellipsis: true },
                  { title: 'Token (入/出)', width: 120, render: (_, r) => `${r.prompt_tokens} / ${r.completion_tokens}` },
                  { title: '消耗 (OD币)', dataIndex: 'cost_od', width: 110, render: (v) => fmtOD(v) },
                  { title: '耗时', dataIndex: 'latency_ms', width: 80, render: (ms) => fmtDuration(ms) },
                  { title: '状态', dataIndex: 'status_code', width: 70, render: (c) => <Tag color={Number(c) === 200 ? 'green' : 'red'} bordered={false}>{c}</Tag> },
                ]}
              />
            ),
          },
        ]}
      />
      <Modal
        open={Boolean(editing)}
        centered
        width={520}
        title={editing?.id ? '编辑 API Key' : '创建 API Key'}
        confirmLoading={saving}
        onOk={saveKey}
        onCancel={() => setEditing(null)}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" requiredMark={false}>
          <Form.Item name="name" label="API Key 名称" rules={[{ required: true, message: '请输入 API Key 名称' }]}>
            <Input maxLength={64} placeholder="例如：Claude Code 专用 / 本地测试" />
          </Form.Item>
          {!editing?.id && (
            <Form.Item name="group_id" label="所属账户分组" rules={[{ required: true, message: '请选择分组' }]}>
              <Select
                options={groups.map((g) => ({
                  value: g.id,
                  label: `${g.name}（${g.visibility === 'public' ? '公开' : '专属'} · 日限 ${g.daily_limit_od ?? '不限'} OD币）`,
                }))}
              />
            </Form.Item>
          )}
          <Flex gap={12}>
            <Form.Item name="quota_limit_od" label="总额度 (OD币)" style={{ flex: 1 }} rules={[validationRule(keyQuotaError)]}>
              <InputNumber min={0} step={1} style={{ width: '100%' }} placeholder="留空不限" />
            </Form.Item>
            <Form.Item name="daily_limit_od" label="日限额 (OD币)" style={{ flex: 1 }} rules={[validationRule((value) => odLimitError(value, '日限额'))]}>
              <InputNumber min={0} step={0.5} style={{ width: '100%' }} placeholder="留空不限" />
            </Form.Item>
            <Form.Item name="weekly_limit_od" label="周限额 (OD币)" style={{ flex: 1 }} rules={[validationRule((value) => odLimitError(value, '周限额'))]}>
              <InputNumber min={0} step={2} style={{ width: '100%' }} placeholder="留空不限" />
            </Form.Item>
          </Flex>
          <Flex gap={12}>
            <Form.Item name="rpm_limit" label="RPM 频率限制" style={{ flex: 1 }} rules={[validationRule(rpmLimitError)]}>
              <InputNumber min={0} precision={0} style={{ width: '100%' }} placeholder="留空不限" />
            </Form.Item>
            <Form.Item name="expires_at" label="过期时间（可选）" style={{ flex: 1 }} rules={[validationRule((value) => dateTimeError(value, '过期时间'))]}>
              <Input placeholder="2027-01-01 00:00:00" spellCheck={false} />
            </Form.Item>
          </Flex>
          <Form.Item name="allowed_ips" label="IP / CIDR 白名单（每行一条，留空不限）">
            <Input.TextArea rows={2} placeholder="例如：\n127.0.0.1\n10.0.0.0/24" spellCheck={false} />
          </Form.Item>
          <Form.Item name="allowed_models" label="模型限制白名单（每行一条，支持 * 通配，留空不限）">
            <Input.TextArea rows={2} placeholder="例如：\ngpt-4o\nclaude-*" spellCheck={false} />
          </Form.Item>
          {editing?.id && (
            <Form.Item name="enabled" label="启用此 API Key" valuePropName="checked">
              <Switch />
            </Form.Item>
          )}
        </Form>
      </Modal>
    </Modal>
  );
}
