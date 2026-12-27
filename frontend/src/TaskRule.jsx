import React from 'react';
import { Button, Checkbox, Flex, Form, Input, InputNumber, Segmented, Select, Switch, TimePicker, Typography } from 'antd';
import { CloseOutlined } from '@ant-design/icons';
import dayjs from 'dayjs';
import { ModelIcon } from './Models';
import { riskValueError } from './formValidation.mjs';

export const riskFields = [
  ['max_retries', '最大重试次数', 0, 10, 1], ['retry_base_sec', '初始等待 (秒)', 0, 60, 0.1],
  ['retry_max_sec', '最长等待 (秒)', 0, 300, 1], ['jitter_sec', '随机抖动 (秒)', 0, 10, 0.1],
  ['min_interval_sec', '最小间隔 (秒)', 0, 120, 0.5], ['cooldown_sec', '冷却时间 (秒)', 0, 3600, 10],
  ['timeout_sec', '请求超时 (秒)', 5, 120, 1],
];

export function RiskFields({ path, defaults }) {
  return <div className="risk-grid">
    {riskFields.map(([key, label, min, max, step]) => (
      <Form.Item key={key} label={label} name={[...path, key]} rules={[{
        validator: (_, value) => {
          const error = riskValueError(value, label, min, max, { integer: key === 'max_retries' });
          return error ? Promise.reject(new Error(error)) : Promise.resolve();
        },
      }]}>
        <InputNumber min={min} max={max} step={step} precision={key === 'max_retries' ? 0 : undefined}
          placeholder={defaults ? `继承 ${defaults[key]}` : undefined} />
      </Form.Item>
    ))}
  </div>;
}

export function Toggle({ label, name, disabled }) {
  return <Flex justify="space-between" align="center" gap={12}>
    <Typography.Text strong>{label}</Typography.Text>
    <Form.Item name={name} noStyle valuePropName="checked"><Switch aria-label={label} disabled={disabled} /></Form.Item>
  </Flex>;
}

function TimeList({ value = [], onChange, label, disabled }) {
  function change(index, time) {
    const copy = value.filter((_, i) => i !== index);
    if (time) copy.push(time.format('HH:mm'));
    onChange([...new Set(copy)].sort());
  }
  return <Flex wrap gap={8}>
    {value.map((time, i) => <Flex key={time} className="time-item" align="center">
      <TimePicker aria-label={`${label} ${time}`} format="HH:mm" showNow={false} disabled={disabled} allowClear={false}
        value={dayjs(`2000-01-01T${time}`)} onChange={(v) => change(i, v)} suffixIcon={null} />
      <Button size="small" type="text" disabled={disabled} aria-label={`移除 ${time}`} icon={<CloseOutlined aria-hidden />}
        onClick={() => change(i, null)} />
    </Flex>)}
    {value.length < 24 && <TimePicker className="time-add" aria-label={`${label} 添加时间`} format="HH:mm" showNow={false}
      disabled={disabled} value={null} onChange={(v) => change(-1, v)} placeholder="添加时间" />}
  </Flex>;
}

export function systemRule(settings, kind) {
  return { ...settings[`${kind}_rule`], enabled: settings[`${kind}_enabled`], times: settings[`${kind}_times`] };
}

export function ruleError(rule) {
  if (!rule.weekdays?.length) return '请至少选择一个执行日';
  if (rule.enabled && rule.mode === 'daily' && !rule.times?.length) return '请添加执行时间';
  if (!(rule.interval >= 1 && rule.interval <= 1440)) return '请输入 1 至 1440 分钟的执行间隔';
  return '';
}

const days = [...'一二三四五六日'].map((text, i) => ({ label: text, value: i + 1 }));

export default function TaskRule({ kind, account, app, settings, catalog, disabled = false }) {
  const path = account ? [kind] : [`${kind}_rule`];
  const enabledName = account ? [kind, 'enabled'] : `${kind}_enabled`;
  const timesName = account ? [kind, 'times'] : `${kind}_times`;
  const mode = Form.useWatch([...path, 'mode']);
  const enabled = Form.useWatch(enabledName);
  const label = kind === 'test' ? '定时测试' : '定时签到';
  const inactive = disabled || !enabled;
  return <Flex vertical className="task-rule" gap={14}>
    <Toggle name={enabledName} label={label} disabled={disabled} />
    <Form.Item name={[...path, 'mode']} label="执行规则">
      <Segmented block disabled={inactive} options={[{ value: 'daily', label: '指定时间' }, { value: 'interval', label: '间隔执行' }]} />
    </Form.Item>
    {mode === 'interval' ? <div className="rule-columns">
      <Form.Item label="间隔（分钟）" name={[...path, 'interval']}><InputNumber disabled={inactive} min={1} max={1440} precision={0} /></Form.Item>
      <Form.Item label="每日起始时间" name={[...path, 'start']}
        getValueProps={(v) => ({ value: dayjs(`2000-01-01T${v || '00:00'}`) })} normalize={(v) => v.format('HH:mm')}>
        <TimePicker disabled={inactive} format="HH:mm" allowClear={false} showNow={false} />
      </Form.Item>
    </div> : <Form.Item label="执行时间（北京时间）" name={timesName}>
      <TimeList disabled={inactive} label={label} />
    </Form.Item>}
    <Form.Item name={[...path, 'weekdays']} label="执行日（周）">
      <Checkbox.Group disabled={inactive} options={days} className="weekdays" />
    </Form.Item>
    {kind === 'checkin' ? <Toggle name={[...path, 'skip_checked']} disabled={inactive} label="当日已签则跳过" /> : <>
      <Form.Item label="定时与批量测试方式" name={[...path, 'test_type']}>
        <Select disabled={disabled} options={[{ value: 'status', label: '账号状态查询' }, { value: 'model', label: '模型连接测试' }]} />
      </Form.Item>
      {account && <>
        <Form.Item label="测试模型" name={[kind, 'model']}>
          <Select disabled={disabled} showSearch optionFilterProp="keywords" allowClear placeholder="使用账号默认模型"
            options={[...(catalog?.models || []), ...(catalog?.hiddenModels || [])].filter(m => m.kind !== 'image' && !/(^|\/)gpt-image-/i.test(m.id) && (account.app !== 'openai' || m.id !== 'dot')).map((m) => ({
              value: m.id,
              keywords: `${m.name || ''} ${m.id}`,
              label: (
                <span className="entity-opt">
                  <ModelIcon app={app || { id: account.app, icon: '/static/icons/odai-logo.png' }} model={m} icons={settings.model_icons} size={16} />
                  <span>{m.name || m.id}</span>
                </span>
              ),
            }))} />
        </Form.Item>
        <Form.Item label="测试提示词" name={[kind, 'prompt']}>
          <Input.TextArea disabled={disabled} placeholder={settings.chat_prompt} maxLength={1000} rows={2} />
        </Form.Item>
        <Form.Item label="测试描述词" name={[kind, 'description']}>
          <Input disabled={disabled} placeholder={settings.test_descriptions?.[account.app] || settings.test_description || '继承应用设置'} maxLength={200} />
        </Form.Item>
      </>}
    </>}
  </Flex>;
}
