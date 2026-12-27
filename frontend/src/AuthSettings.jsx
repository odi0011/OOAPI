import React, { useState } from 'react';
import {
  Alert, App as AntApp, Avatar, Button, Divider, Flex, Form, Input, InputNumber, Popconfirm, Select, Switch, Typography, Upload,
} from 'antd';
import { CopyOutlined, DeleteOutlined, PlusOutlined, SendOutlined, UndoOutlined, UploadOutlined } from '@ant-design/icons';
import { api } from './api';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { GitHubMark, GiteeMark, GoogleMark } from './AuthView';
import { emailError } from './formValidation.mjs';

const DEFAULT_AVATARS = Array.from({ length: 24 }, (_, idx) => `/static/avatars/lorelei-${String(idx + 1).padStart(2, '0')}.svg`);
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

function OAuthProviderBlock({ provider, title, icon, hasSecret, callbackUrl, hint }) {
  const { message } = AntApp.useApp();
  const form = Form.useFormInstance();
  const enabled = Form.useWatch(['auth', 'oauth', provider, 'enabled'], form);
  const clientId = Form.useWatch(['auth', 'oauth', provider, 'client_id'], form);
  const clientSecret = Form.useWatch(['auth', 'oauth', provider, 'client_secret'], form);
  const missingCreds = Boolean(enabled) && (!String(clientId || '').trim() || (!hasSecret && !String(clientSecret || '').trim()));

  const copyCallback = () => {
    navigator.clipboard?.writeText(callbackUrl).then(
      () => message.success('已复制回调地址'),
      () => message.error('复制失败'),
    );
  };

  return (
    <div className="oauth-cfg-card">
      <Flex align="center" justify="space-between" gap={10} className="oauth-cfg-head">
        <Flex align="center" gap={8}>
          {icon}
          <Typography.Text strong>{title}</Typography.Text>
          {hint && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{hint}</Typography.Text>}
        </Flex>
        <Form.Item name={['auth', 'oauth', provider, 'enabled']} valuePropName="checked" noStyle>
          <Switch aria-label={`启用 ${title}`} />
        </Form.Item>
      </Flex>
      {missingCreds && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 10 }}
          message={`已开启 ${title}，需同时填写 Client ID 与 Client Secret 后才会在登录框显示`}
        />
      )}
      <Flex gap={12} wrap>
        <Form.Item name={['auth', 'oauth', provider, 'client_id']} label="Client ID" style={{ flex: 1, minWidth: 200, marginBottom: 10 }}>
          <Input placeholder={`输入 ${title} Client ID`} autoComplete="off" />
        </Form.Item>
        <Form.Item name={['auth', 'oauth', provider, 'client_secret']} label="Client Secret" style={{ flex: 1, minWidth: 200, marginBottom: 10 }}>
          <Input.Password
            placeholder={hasSecret ? '已保存 Client Secret，留空保持不变' : `输入 ${title} Client Secret`}
            autoComplete="new-password"
          />
        </Form.Item>
      </Flex>
      <Flex align="center" gap={8} className="oauth-cfg-callback">
        <Typography.Text type="secondary" style={{ flex: 'none', fontSize: 12 }}>回调地址</Typography.Text>
        <Tooltip title={callbackUrl}><code>{callbackUrl}</code></Tooltip>
        <Button size="small" type="text" icon={<CopyOutlined aria-hidden />} onClick={copyCallback}>复制</Button>
      </Flex>
    </div>
  );
}

export function RegistrationSettings({ oauthStatus, publicBaseUrl = '' }) {
  const form = Form.useFormInstance();
  const requireEmail = Form.useWatch(['auth', 'require_email_verification'], { form, preserve: true });
  const emailLogin = Form.useWatch(['auth', 'email_login_enabled'], { form, preserve: true });
  const smtpEnabled = Form.useWatch(['smtp', 'enabled'], { form, preserve: true });
  const smtpHost = Form.useWatch(['smtp', 'host'], { form, preserve: true });
  const smtpReady = Boolean(smtpEnabled && String(smtpHost || '').trim());
  const smtpMissing = (Boolean(requireEmail) || Boolean(emailLogin)) && !smtpReady;
  const origin = (publicBaseUrl || (typeof window !== 'undefined' ? window.location.origin : '')).replace(/\/$/, '');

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
      <Form.Item
        name={['auth', 'email_login_enabled']}
        label="允许邮箱验证码登录"
        valuePropName="checked"
        extra="启用且已配置 SMTP 后，登录框支持切换为邮箱 + 6 位验证码登录"
      >
        <Switch />
      </Form.Item>
      {smtpMissing && (
        <Alert type="warning" showIcon message="已开启邮箱验证相关开关，需先在「SMTP 邮件」中启用并填写服务器地址后才会生效" />
      )}
      <Divider style={{ margin: '4px 0' }} />
      <Flex vertical gap={10}>
        <Typography.Text strong>第三方登录（OAuth 2.0）</Typography.Text>
        <OAuthProviderBlock
          provider="github"
          title="GitHub 登录"
          icon={<GitHubMark size={18} />}
          hasSecret={Boolean(oauthStatus?.github?.has_client_secret)}
          callbackUrl={`${origin}/api/auth/oauth/github/callback`}
        />
        <OAuthProviderBlock
          provider="gitee"
          title="Gitee 登录"
          hint="权限勾选 user_info、emails"
          icon={<GiteeMark size={18} />}
          hasSecret={Boolean(oauthStatus?.gitee?.has_client_secret)}
          callbackUrl={`${origin}/api/auth/oauth/gitee/callback`}
        />
        <OAuthProviderBlock
          provider="google"
          title="Google 登录"
          hint="免费，无需开通计费"
          icon={<GoogleMark size={18} />}
          hasSecret={Boolean(oauthStatus?.google?.has_client_secret)}
          callbackUrl={`${origin}/api/auth/oauth/google/callback`}
        />
      </Flex>
      <Divider style={{ margin: '4px 0' }} />
      <Form.Item
        name={['auth', 'avatar_choice_count']}
        label="注册/修改时展示头像数量"
        extra="当头像库总数大于该数量时显示「换一批」按钮；小于或等于该数量时自动隐藏"
      >
        <InputNumber min={1} max={24} precision={0} />
      </Form.Item>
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
    if (emailError(testEmail)) {
      message.warning('请输入有效的测试收件邮箱');
      return;
    }
    setTesting(true);
    try {
      const smtp = form.getFieldValue('smtp') || {};
      await api('/api/settings/smtp/test', { method: 'POST', timeout: 90000, body: { to_email: testEmail.trim(), smtp } });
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
        <Form.Item name={['smtp', 'username']} label="SMTP 账户" style={{ flex: 1, minWidth: 200 }}>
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
          <Input placeholder="留空默认使用 SMTP 账户" />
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
