import React, { useEffect, useState } from 'react';
import { Alert, App as AntApp, Button, Flex, Form, Input, Modal, Tabs } from 'antd';
import { LockOutlined, MailOutlined, SafetyCertificateOutlined, UserOutlined } from '@ant-design/icons';
import { api } from './api';
import AvatarPicker from './AvatarPicker';

export default function AuthView({ open, hasUsers, authConfig, onAuth }) {
  const { message } = AntApp.useApp();
  const canRegister = !hasUsers || authConfig?.registration_enabled !== false;
  const needEmail = hasUsers && Boolean(authConfig?.require_email_verification);
  const [mode, setMode] = useState(hasUsers ? 'login' : 'register');
  const [loading, setLoading] = useState(false);
  const [sendingCode, setSendingCode] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [form] = Form.useForm();

  useEffect(() => {
    if (!canRegister && mode === 'register') setMode('login');
    if (!hasUsers && mode !== 'register') setMode('register');
  }, [canRegister, hasUsers, mode]);

  useEffect(() => {
    if (cooldown <= 0) return undefined;
    const timer = setTimeout(() => setCooldown((prev) => prev - 1), 1000);
    return () => clearTimeout(timer);
  }, [cooldown]);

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
    if (loading) return;
    setLoading(true);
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

  const tabItems = [
    { key: 'login', label: '登录' },
    ...(canRegister ? [{ key: 'register', label: '注册' }] : []),
  ];

  return (
    <Modal
      open={open}
      centered
      closable={false}
      maskClosable={false}
      keyboard={false}
      footer={null}
      width={440}
      title={mode === 'login' ? '登录 ODAI' : '注册 ODAI'}
      destroyOnHidden
    >
      <Flex vertical gap={12}>
        {!hasUsers && (
          <Alert type="info" showIcon message="当前暂无用户，首个注册账号将成为超级管理员" />
        )}
        <Tabs
          centered
          activeKey={mode}
          onChange={(key) => {
            setMode(key);
            form.resetFields(['confirm', 'email_code']);
          }}
          items={tabItems}
        />
        <Form form={form} layout="vertical" requiredMark={false} onFinish={submit} disabled={loading}>
          {mode === 'register' && (
            <Form.Item name="avatar">
              <AvatarPicker
                library={authConfig?.avatar_library || []}
                count={authConfig?.avatar_choice_count || 6}
                disabled={loading}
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
            <Input prefix={<UserOutlined aria-hidden />} placeholder="请输入用户名" autoComplete="username" />
          </Form.Item>
          {mode === 'register' && needEmail && (
            <>
              <Form.Item
                name="email"
                label="邮箱"
                rules={[
                  { required: true, message: '请输入邮箱地址' },
                  { type: 'email', message: '请输入有效的邮箱地址' },
                ]}
              >
                <Input prefix={<MailOutlined aria-hidden />} placeholder="请输入邮箱地址" autoComplete="email" />
              </Form.Item>
              <Form.Item label="邮箱验证码" htmlFor="email_code">
                <Flex gap={8}>
                  <Form.Item name="email_code" noStyle rules={[
                    { required: true, pattern: /^\d{6}$/, message: '请输入 6 位验证码' },
                  ]}>
                    <Input prefix={<SafetyCertificateOutlined aria-hidden />} placeholder="请输入 6 位验证码"
                      inputMode="numeric" autoComplete="one-time-code" maxLength={6} />
                  </Form.Item>
                  <Button
                    onClick={sendCode}
                    loading={sendingCode}
                    disabled={cooldown > 0 || loading}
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
              autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
            />
          </Form.Item>
          {mode === 'register' && (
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
          <Form.Item style={{ marginBottom: 0 }}>
            <Button type="primary" htmlType="submit" block loading={loading}>
              {mode === 'login' ? '登录' : '注册并登录'}
            </Button>
          </Form.Item>
        </Form>
      </Flex>
    </Modal>
  );
}
