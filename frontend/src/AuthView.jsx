import React, { useState } from 'react';
import { Alert, App as AntApp, Button, Card, Flex, Form, Input, Layout, Tabs, Typography } from 'antd';
import { LockOutlined, UserOutlined } from '@ant-design/icons';
import { api } from './api';

export default function AuthView({ hasUsers, onAuth }) {
  const { message } = AntApp.useApp();
  const [mode, setMode] = useState(hasUsers ? 'login' : 'register');
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm();

  async function submit(values) {
    if (loading) return;
    setLoading(true);
    try {
      const path = mode === 'login' ? '/api/auth/login' : '/api/auth/register';
      const res = await api(path, {
        method: 'POST',
        body: { username: values.username, password: values.password },
      });
      message.success(mode === 'login' ? '登录成功' : '注册成功');
      onAuth(res.user);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }

  return (
    <Layout style={{ minHeight: '100vh' }}>
      <Flex align="center" justify="center" style={{ minHeight: '100vh', padding: 16 }}>
        <Card style={{ width: '100%', maxWidth: 380 }}>
          <Flex vertical gap={16}>
            <Typography.Title level={4} style={{ margin: 0, textAlign: 'center' }}>ODAI</Typography.Title>
            {!hasUsers && (
              <Alert type="info" showIcon message="当前暂无用户，首个注册账号将成为超级管理员" />
            )}
            <Tabs
              centered
              activeKey={mode}
              onChange={(key) => { setMode(key); form.resetFields(['confirm']); }}
              items={[
                { key: 'login', label: '登录' },
                { key: 'register', label: '注册' },
              ]}
            />
            <Form form={form} layout="vertical" requiredMark={false} onFinish={submit} disabled={loading}>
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
                  {mode === 'login' ? '登录' : '注册'}
                </Button>
              </Form.Item>
            </Form>
          </Flex>
        </Card>
      </Flex>
    </Layout>
  );
}
