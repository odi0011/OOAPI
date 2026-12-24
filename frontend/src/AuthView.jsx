import React, { useEffect, useState } from 'react';
import { Alert, App as AntApp, Button, Flex, Form, Input, Modal } from 'antd';
import { LockOutlined, MailOutlined, SafetyCertificateOutlined, UserOutlined } from '@ant-design/icons';
import { api } from './api';
import AvatarPicker from './AvatarPicker';

export function GitHubMark({ size = 16 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <path d="M12 .5C5.65.5.5 5.65.5 12c0 5.08 3.29 9.39 7.86 10.91.58.11.79-.25.79-.56 0-.28-.01-1.02-.02-2-3.2.7-3.88-1.54-3.88-1.54-.52-1.33-1.28-1.69-1.28-1.69-1.05-.71.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.76 2.7 1.25 3.36.96.1-.75.4-1.25.73-1.54-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.29 1.19-3.09-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.18 1.18a11.05 11.05 0 0 1 5.79 0c2.21-1.49 3.18-1.18 3.18-1.18.63 1.59.23 2.76.11 3.05.74.8 1.19 1.83 1.19 3.09 0 4.42-2.69 5.39-5.26 5.68.41.36.78 1.06.78 2.13 0 1.54-.01 2.78-.01 3.16 0 .31.21.67.8.56A11.51 11.51 0 0 0 23.5 12C23.5 5.65 18.35.5 12 .5Z" />
    </svg>
  );
}

export function GoogleMark({ size = 16 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
      <path fill="#4285F4" d="M23.49 12.27c0-.79-.07-1.55-.2-2.27H12v4.3h6.45a5.52 5.52 0 0 1-2.39 3.62v3h3.87c2.26-2.08 3.56-5.15 3.56-8.65Z" />
      <path fill="#34A853" d="M12 24c3.24 0 5.96-1.07 7.95-2.91l-3.87-3c-1.07.72-2.45 1.15-4.08 1.15-3.14 0-5.8-2.12-6.75-4.97H1.25v3.1A12 12 0 0 0 12 24Z" />
      <path fill="#FBBC05" d="M5.25 14.27A7.2 7.2 0 0 1 4.87 12c0-.79.14-1.56.38-2.27v-3.1H1.25A12 12 0 0 0 0 12c0 1.94.46 3.77 1.25 5.37l4-3.1Z" />
      <path fill="#EA4335" d="M12 4.76c1.76 0 3.35.61 4.59 1.8l3.44-3.44C17.95 1.19 15.23 0 12 0A12 12 0 0 0 1.25 6.63l4 3.1C6.2 6.88 8.86 4.76 12 4.76Z" />
    </svg>
  );
}

const OAUTH_ERROR_TEXT = {
  cancelled: '已取消第三方授权登录',
  provider_disabled: '管理员尚未启用该第三方登录方式',
  state_mismatch: '登录状态校验失败，请重试',
  state_expired: '授权会话已过期，请重新点击登录',
  exchange_failed: '第三方授权验证失败，请检查配置或稍后重试',
  registration_closed: '管理员已关闭新用户注册',
  account_disabled: '该账号已被停用，请联系管理员',
  invalid_callback: '授权回调参数不完整',
  oauth_failed: '第三方登录失败，请重试',
};

export default function AuthView({ open, hasUsers, authConfig, onAuth }) {
  const { message } = AntApp.useApp();
  const canRegister = !hasUsers || authConfig?.registration_enabled !== false;
  const needEmail = hasUsers && Boolean(authConfig?.require_email_verification);
  const oauthGithub = Boolean(authConfig?.oauth?.github);
  const oauthGoogle = Boolean(authConfig?.oauth?.google);
  const hasOAuth = oauthGithub || oauthGoogle;

  const [mode, setMode] = useState(hasUsers ? 'login' : 'register');
  const [loading, setLoading] = useState(false);
  const [oauthBusy, setOauthBusy] = useState('');
  const [oauthError, setOauthError] = useState('');
  const [sendingCode, setSendingCode] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [form] = Form.useForm();

  useEffect(() => {
    if (!canRegister && mode === 'register') setMode('login');
    if (!hasUsers && mode !== 'register') setMode('register');
  }, [canRegister, hasUsers, mode]);

  useEffect(() => {
    if (!open) return;
    const params = new URLSearchParams(window.location.search);
    const code = params.get('auth_error');
    const detail = params.get('auth_detail');
    if (code) {
      setOauthError(OAUTH_ERROR_TEXT[code] || detail || '第三方登录失败，请重试');
      params.delete('auth_error');
      params.delete('auth_detail');
      const next = params.toString();
      window.history.replaceState({}, '', window.location.pathname + (next ? `?${next}` : '') + window.location.hash);
    }
  }, [open]);

  useEffect(() => {
    if (cooldown <= 0) return undefined;
    const timer = setTimeout(() => setCooldown((prev) => prev - 1), 1000);
    return () => clearTimeout(timer);
  }, [cooldown]);

  function startOAuth(provider) {
    if (loading || oauthBusy) return;
    setOauthError('');
    setOauthBusy(provider);
    window.location.assign(`/api/auth/oauth/${provider}/start`);
  }

  function switchMode(next) {
    setMode(next);
    setOauthError('');
    form.resetFields(['confirm', 'email_code']);
  }

  async function sendCode() {
    if (sendingCode || cooldown > 0) return;
    let email;
    try {
      const vals = await form.validateFields(['email']);
      email = vals.email;
    } catch {
      return;
    }
    setSendingCode(true);
    try {
      await api('/api/auth/send-code', { method: 'POST', body: { email } });
      message.success('验证码已发送，请查收邮箱');
      setCooldown(60);
    } catch (err) {
      message.error(err.message);
    } finally {
      setSendingCode(false);
    }
  }

  async function submit(values) {
    if (loading || oauthBusy) return;
    setLoading(true);
    setOauthError('');
    try {
      const isRegister = mode === 'register';
      const path = isRegister ? '/api/auth/register' : '/api/auth/login';
      const body = isRegister
        ? {
            username: values.username,
            password: values.password,
            avatar: values.avatar || '',
            email: values.email || '',
            email_code: values.email_code || '',
          }
        : { username: values.username, password: values.password };
      const res = await api(path, { method: 'POST', body });
      message.success(isRegister ? '注册成功' : '登录成功');
      form.resetFields(['password', 'confirm', 'email_code']);
      onAuth(res.user);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }

  const isRegister = mode === 'register';
  const busy = loading || Boolean(oauthBusy);

  return (
    <Modal
      open={open}
      centered
      closable={false}
      maskClosable={false}
      keyboard={false}
      footer={null}
      title={null}
      width={isRegister ? 448 : 408}
      className="auth-modal"
      classNames={{ mask: 'auth-modal-mask', content: 'auth-modal-content', body: 'auth-modal-body' }}
      destroyOnHidden
    >
      <div className={`auth-shell${isRegister ? ' is-register' : ''}`}>
        <div className="auth-card">
          <div className="auth-head">
            <span className="auth-logo-badge" aria-hidden="true">
              <img src="/static/icons/odai-logo.png" alt="" />
            </span>
            <h2>{isRegister ? '创建 ODAI 账号' : '登录 ODAI'}</h2>
            <p>{isRegister ? '填写以下信息开始使用' : '欢迎回来，请登录您的账号'}</p>
          </div>

          {!hasUsers && (
            <Alert
              type="info"
              showIcon
              className="auth-alert"
              message="当前暂无用户，首个注册账号将成为超级管理员"
            />
          )}

          {oauthError && (
            <Alert
              type="error"
              showIcon
              closable
              className="auth-alert"
              message={oauthError}
              onClose={() => setOauthError('')}
            />
          )}

          {hasOAuth && (
            <>
              <div className={`auth-social-grid${oauthGithub && oauthGoogle ? ' is-two' : ''}`}>
                {oauthGithub && (
                  <button
                    type="button"
                    className="auth-social-btn"
                    disabled={busy}
                    onClick={() => startOAuth('github')}
                  >
                    <GitHubMark size={16} />
                    <span>{oauthBusy === 'github' ? '正在跳转…' : 'GitHub'}</span>
                  </button>
                )}
                {oauthGoogle && (
                  <button
                    type="button"
                    className="auth-social-btn"
                    disabled={busy}
                    onClick={() => startOAuth('google')}
                  >
                    <GoogleMark size={16} />
                    <span>{oauthBusy === 'google' ? '正在跳转…' : 'Google'}</span>
                  </button>
                )}
              </div>
              <div className="auth-divider" role="separator">
                <span>或</span>
              </div>
            </>
          )}

          <Form
            form={form}
            layout="vertical"
            requiredMark={false}
            onFinish={submit}
            disabled={busy}
            className="auth-form"
          >
            {isRegister && (
              <Form.Item name="avatar" className="auth-avatar-item">
                <AvatarPicker
                  library={authConfig?.avatar_library || []}
                  count={authConfig?.avatar_choice_count || 6}
                  disabled={busy}
                />
              </Form.Item>
            )}
            <Form.Item
              name="username"
              label="用户名"
              rules={[
                { required: true, message: '请输入用户名' },
                { pattern: /^[A-Za-z0-9_.-]{3,32}$/, message: '需为 3–32 位字母、数字或 _ . -' },
              ]}
            >
              <Input
                prefix={<UserOutlined aria-hidden />}
                placeholder="请输入用户名"
                autoComplete="username"
              />
            </Form.Item>

            {isRegister && needEmail && (
              <>
                <Form.Item
                  name="email"
                  label="邮箱"
                  rules={[
                    { required: true, message: '请输入邮箱地址' },
                    { type: 'email', message: '请输入有效的邮箱地址' },
                  ]}
                >
                  <Input
                    prefix={<MailOutlined aria-hidden />}
                    placeholder="请输入邮箱地址"
                    autoComplete="email"
                  />
                </Form.Item>
                <Form.Item label="邮箱验证码" htmlFor="email_code">
                  <Flex gap={8}>
                    <Form.Item
                      name="email_code"
                      noStyle
                      rules={[{ required: true, pattern: /^\d{6}$/, message: '请输入 6 位验证码' }]}
                    >
                      <Input
                        prefix={<SafetyCertificateOutlined aria-hidden />}
                        placeholder="6 位验证码"
                        inputMode="numeric"
                        autoComplete="one-time-code"
                        maxLength={6}
                      />
                    </Form.Item>
                    <Button
                      className="auth-code-btn"
                      onClick={sendCode}
                      loading={sendingCode}
                      disabled={cooldown > 0 || busy}
                    >
                      {cooldown > 0 ? `${cooldown}s` : '发送验证码'}
                    </Button>
                  </Flex>
                </Form.Item>
              </>
            )}

            <Form.Item
              name="password"
              label="密码"
              rules={[
                { required: true, message: '请输入密码' },
                { min: 6, max: 128, message: '密码长度需为 6–128 位' },
              ]}
            >
              <Input.Password
                prefix={<LockOutlined aria-hidden />}
                placeholder="请输入密码"
                autoComplete={isRegister ? 'new-password' : 'current-password'}
              />
            </Form.Item>

            {isRegister && (
              <Form.Item
                name="confirm"
                label="确认密码"
                dependencies={['password']}
                rules={[
                  { required: true, message: '请再次输入密码' },
                  ({ getFieldValue }) => ({
                    validator(_, value) {
                      if (!value || getFieldValue('password') === value) return Promise.resolve();
                      return Promise.reject(new Error('两次输入的密码不一致'));
                    },
                  }),
                ]}
              >
                <Input.Password
                  prefix={<LockOutlined aria-hidden />}
                  placeholder="请再次输入密码"
                  autoComplete="new-password"
                />
              </Form.Item>
            )}

            <Form.Item style={{ marginBottom: 0, marginTop: 18 }}>
              <Button
                htmlType="submit"
                block
                loading={loading}
                className="auth-submit-btn"
              >
                <span>{isRegister ? '注册并登录' : '继续'}</span>
                {!loading && <span className="auth-submit-arrow" aria-hidden="true">▸</span>}
              </Button>
            </Form.Item>
          </Form>
        </div>

        {hasUsers && canRegister && (
          <div className="auth-tray">
            <span>{isRegister ? '已有账号？' : '还没有账号？'}</span>
            <button
              type="button"
              className="auth-switch-link"
              disabled={busy}
              onClick={() => switchMode(isRegister ? 'login' : 'register')}
            >
              {isRegister ? '立即登录' : '立即注册'}
            </button>
          </div>
        )}
      </div>
    </Modal>
  );
}
