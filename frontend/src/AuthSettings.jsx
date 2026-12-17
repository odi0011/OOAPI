import React, { useState } from 'react';
import {
  Alert, App as AntApp, Avatar, Button, Divider, Flex, Form, Input, InputNumber, Popconfirm, Select, Switch, Typography, Upload,
} from 'antd';
import { DeleteOutlined, PlusOutlined, SendOutlined, UndoOutlined, UploadOutlined } from '@ant-design/icons';
import { api } from './api';

const DEFAULT_AVATARS = [
  ...Array.from({ length: 48 }, (_, idx) => `/static/avatars/dicebear-${String(idx + 1).padStart(2, '0')}.svg`),
  ...Array.from({ length: 10 }, (_, idx) => `/static/avatars/anime-${String(idx + 1).padStart(2, '0')}.svg`),
];
const VALID_AVATAR_RE = /^(\/static\/|https?:\/\/|data:image\/)/i;
const DEFAULT_SMTP_PORTS = { ssl: 465, starttls: 587, none: 25 };

function AvatarLibraryField({ value = [], onChange }) {
  const { message } = AntApp.useApp();
  const [urlInput, setUrlInput] = useState('');
  const list = Array.isArray(value) ? value : [];

  function addSrc(src) {
    const clean = String(src || '').trim();
    if (!clean) return false;
    if (!VALID_AVATAR_RE.test(clean)) {
      message.error('头像地址需以 /static/、http(s):// 或 data:image/ 开头');
      return false;
    }
    if (list.includes(clean)) {
      message.info('该头像已在头像库中');
      return false;
    }
    if (list.length >= 60) {
      message.error('头像库最多支持 60 个头像');
      return false;
    }
    onChange?.([...list, clean]);
    return true;
  }

  function removeAt(src) {
    if (list.length <= 1) {
      message.warning('头像库至少保留 1 个头像');
      return;
    }
    onChange?.(list.filter((item) => item !== src));
  }

  function handleUpload(file) {
    if (file.size > 400 * 1024) {
      message.error('头像图片大小不能超过 400KB');
      return Upload.LIST_IGNORE;
    }
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') addSrc(reader.result);
    };
    reader.onerror = () => message.error('读取图片失败，请重试');
    reader.readAsDataURL(file);
    return false;
  }

  function handleAddUrl() {
    if (addSrc(urlInput)) setUrlInput('');
  }

  return (
    <Flex vertical gap={12}>
      <Flex align="center" justify="space-between" wrap gap={8}>
        <Typography.Text type="secondary">共 {list.length} 个头像（点击删除，支持上传图片或填写链接）</Typography.Text>
        <Popconfirm title={`恢复默认 ${DEFAULT_AVATARS.length} 张头像？`} onConfirm={() => onChange?.([...DEFAULT_AVATARS])}>
          <Button size="small" icon={<UndoOutlined aria-hidden />}>恢复默认</Button>
        </Popconfirm>
      </Flex>
      <Flex wrap gap={10}>
        {list.map((src, idx) => (
          <Flex key={src} vertical align="center" gap={4}>
            <Avatar size={48} alt={`头像 ${idx + 1}`} src={src} />
            <Button
              size="small"
              type="text"
              danger
              aria-label={`删除第 ${idx + 1} 个头像`}
              icon={<DeleteOutlined aria-hidden />}
              onClick={() => removeAt(src)}
            />
          </Flex>
        ))}
      </Flex>
      <Flex gap={8} wrap>
        <Input
          style={{ flex: 1, minWidth: 200 }}
          aria-label="头像图片地址"
          placeholder="输入图片 URL 或 /static/avatars/..."
          value={urlInput}
          onChange={(e) => setUrlInput(e.target.value)}
          onPressEnter={handleAddUrl}
        />
        <Button icon={<PlusOutlined aria-hidden />} onClick={handleAddUrl}>
          添加链接
        </Button>
        <Upload accept="image/*" showUploadList={false} beforeUpload={handleUpload}>
          <Button icon={<UploadOutlined aria-hidden />}>上传图片</Button>
        </Upload>
      </Flex>
    </Flex>
  );
}

export function RegistrationSettings() {
  const form = Form.useFormInstance();
  const requireEmail = Form.useWatch(['auth', 'require_email_verification'], form);
  const smtpEnabled = Form.useWatch(['smtp', 'enabled'], form);
  const smtpHost = Form.useWatch(['smtp', 'host'], form);
  const smtpMissing = Boolean(requireEmail) && (!smtpEnabled || !String(smtpHost || '').trim());

  return (
    <Flex vertical gap={12}>
      <Form.Item name={['auth', 'registration_enabled']} label="允许新用户注册" valuePropName="checked">
        <Switch />
      </Form.Item>
      <Form.Item
        name={['auth', 'require_email_verification']}
        label="注册需邮箱验证码"
        valuePropName="checked"
        extra="开启后需同时在「SMTP 邮件」中启用并配置发信服务"
      >
        <Switch />
      </Form.Item>
      {smtpMissing && (
        <Alert type="warning" showIcon message="已开启注册邮箱验证，但尚未在「SMTP 邮件」中启用或填写服务器地址" />
      )}
      <Form.Item
        name={['auth', 'avatar_choice_count']}
        label="注册/修改时展示头像数量"
        extra="当头像库总数大于该数量时显示「换一批」按钮；小于或等于该数量时自动隐藏"
      >
        <InputNumber min={1} max={24} precision={0} />
      </Form.Item>
      <Divider style={{ margin: '4px 0' }} />
      <Form.Item name={['auth', 'avatar_library']} label="头像库配置">
        <AvatarLibraryField />
      </Form.Item>
    </Flex>
  );
}

export function SmtpSettings({ hasPassword }) {
  const { message } = AntApp.useApp();
  const form = Form.useFormInstance();
  const [testEmail, setTestEmail] = useState('');
  const [testing, setTesting] = useState(false);

  async function sendTest() {
    if (testing) return;
    if (!testEmail.trim()) {
      message.warning('请输入测试收件邮箱');
      return;
    }
    setTesting(true);
    try {
      const smtp = form.getFieldValue('smtp') || {};
      await api('/api/settings/smtp/test', { method: 'POST', body: { to_email: testEmail.trim(), smtp } });
      message.success('测试邮件已发送');
    } catch (err) {
      message.error(err.message);
    } finally {
      setTesting(false);
    }
  }

  return (
    <Flex vertical gap={8}>
      <Form.Item name={['smtp', 'enabled']} label="启用 SMTP 邮件服务" valuePropName="checked">
        <Switch />
      </Form.Item>
      <Flex gap={12} wrap>
        <Form.Item name={['smtp', 'host']} label="SMTP 服务器" style={{ flex: 2, minWidth: 200 }}>
          <Input placeholder="smtp.example.com" />
        </Form.Item>
        <Form.Item name={['smtp', 'port']} label="端口" style={{ flex: 1, minWidth: 110 }}>
          <InputNumber min={1} max={65535} precision={0} style={{ width: '100%' }} />
        </Form.Item>
        <Form.Item name={['smtp', 'security']} label="加密方式" style={{ flex: 1, minWidth: 120 }}>
          <Select
            onChange={(nextSec) => {
              const curPort = Number(form.getFieldValue(['smtp', 'port']));
              if (!curPort || Object.values(DEFAULT_SMTP_PORTS).includes(curPort)) {
                form.setFieldValue(['smtp', 'port'], DEFAULT_SMTP_PORTS[nextSec] || 465);
              }
            }}
            options={[
              { value: 'ssl', label: 'SSL/TLS' },
              { value: 'starttls', label: 'STARTTLS' },
              { value: 'none', label: '无加密' },
            ]}
          />
        </Form.Item>
      </Flex>
      <Flex gap={12} wrap>
        <Form.Item name={['smtp', 'username']} label="SMTP 账号" style={{ flex: 1, minWidth: 200 }}>
          <Input placeholder="noreply@example.com" autoComplete="off" />
        </Form.Item>
        <Form.Item name={['smtp', 'password']} label="SMTP 密码 / 授权码" style={{ flex: 1, minWidth: 200 }}>
          <Input.Password
            placeholder={hasPassword ? '已保存密码，留空保持不变' : '请输入密码或授权码'}
            autoComplete="new-password"
          />
        </Form.Item>
      </Flex>
      <Flex gap={12} wrap>
        <Form.Item name={['smtp', 'from_name']} label="发件人名称" style={{ flex: 1, minWidth: 180 }}>
          <Input placeholder="ODAI" />
        </Form.Item>
        <Form.Item name={['smtp', 'from_email']} label="发件人邮箱" style={{ flex: 1, minWidth: 200 }}>
          <Input placeholder="留空默认使用 SMTP 账号" />
        </Form.Item>
      </Flex>
      <Divider style={{ margin: '4px 0' }} />
      <Form.Item label="测试发信" style={{ marginBottom: 0 }}>
        <Flex gap={8}>
          <Input
            aria-label="测试收件邮箱"
            placeholder="输入收件邮箱测试当前 SMTP 配置"
            value={testEmail}
            onChange={(e) => setTestEmail(e.target.value)}
            onPressEnter={sendTest}
          />
          <Button icon={<SendOutlined aria-hidden />} loading={testing} onClick={sendTest}>
            发送测试邮件
          </Button>
        </Flex>
      </Form.Item>
    </Flex>
  );
}
