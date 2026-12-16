import { useCallback, useEffect, useState } from 'react';
import {
  Avatar, Button, Card, Col, Descriptions, Divider, Flex, Form, Input,
  Row, Space, Spin, Statistic, Tag, Typography, message,
} from 'antd';
import {
  KeyOutlined, LogoutOutlined, SafetyOutlined, SaveOutlined,
  UserOutlined, WalletOutlined,
} from '@ant-design/icons';
import { api } from './api';
import AvatarPicker from './AvatarPicker';

const { Title, Text } = Typography;

export function ProfilePage({ user, avatarLibrary = [], avatarCount = 6, onUserUpdated, onLogout, onNavigate }) {
  const [loading, setLoading] = useState(true);
  const [summary, setSummary] = useState(null);
  const [saving, setSaving] = useState(false);
  const [selectedAvatar, setSelectedAvatar] = useState(user?.avatar || '');
  const [form] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api('/api/me/summary');
      setSummary(data);
      const u = data.user || user;
      setSelectedAvatar(u?.avatar || '');
      form.setFieldsValue({
        username: u?.username || '',
        email: u?.email || '',
        current_password: '',
        new_password: '',
        confirm_password: '',
      });
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [form, user]);

  useEffect(() => { load(); }, [load]);

  const handleSaveProfile = async (values) => {
    if (values.new_password && values.new_password !== values.confirm_password) {
      message.error('两次输入的新密码不一致');
      return;
    }
    setSaving(true);
    try {
      const payload = {
        avatar: selectedAvatar || undefined,
        username: values.username?.trim(),
        email: values.email?.trim() ?? '',
      };
      if (values.new_password) {
        payload.current_password = values.current_password || '';
        payload.new_password = values.new_password;
      }
      const res = await api('/api/auth/profile', { method: 'PATCH', body: payload });
      if (res?.user && onUserUpdated) onUserUpdated(res.user);
      form.setFieldsValue({ current_password: '', new_password: '', confirm_password: '' });
      message.success('个人信息已更新');
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(false);
    }
  };

  if (loading && !summary) {
    return <Flex justify="center" style={{ padding: 64 }}><Spin size="large" /></Flex>;
  }

  const u = summary?.user || user || {};
  const currency = summary?.currency_name || 'OD币';
  const permMeta = summary?.permissions_meta || {};
  const groups = summary?.groups || [];

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Flex justify="space-between" align="center" wrap="wrap" gap={12}>
        <Flex align="center" gap={12}>
          <Avatar size={48} src={u.avatar || undefined} icon={!u.avatar ? <UserOutlined /> : undefined} />
          <div>
            <Flex align="center" gap={8}>
              <Title level={4} style={{ margin: 0 }}>{u.username}</Title>
              <Tag color={u.role === 'superadmin' ? 'gold' : 'blue'}>
                {u.role === 'superadmin' ? '超级管理员' : '普通用户'}
              </Tag>
            </Flex>
            <Text type="secondary">{u.email || '未绑定邮箱'} · 注册于 {u.created_at || '-'}</Text>
          </div>
        </Flex>
        <Space>
          <Button icon={<WalletOutlined />} type="primary" onClick={() => onNavigate?.('redeem')}>
            去兑换 {currency}
          </Button>
          <Button icon={<KeyOutlined />} onClick={() => onNavigate?.('keys')}>
            KEY 管理
          </Button>
          <Button danger icon={<LogoutOutlined />} onClick={onLogout}>
            退出登录
          </Button>
        </Space>
      </Flex>

      <Row gutter={[16, 16]}>
        <Col xs={12} sm={6}>
          <Card size="small">
            <Statistic title={`当前余额 (${currency})`} value={Number(summary?.balance_od || 0)} precision={4} />
          </Card>
        </Col>
        <Col xs={12} sm={6}>
          <Card size="small">
            <Statistic title={`累计兑换 (${currency})`} value={Number(summary?.total_redeemed_od || 0)} precision={4} />
          </Card>
        </Col>
        <Col xs={12} sm={6}>
          <Card size="small">
            <Statistic title={`累计消费 (${currency})`} value={Number(summary?.total_spent_od || 0)} precision={4} />
          </Card>
        </Col>
        <Col xs={12} sm={6}>
          <Card size="small">
            <Statistic title="名下 API Key" value={summary?.key_count || 0} suffix="个" />
          </Card>
        </Col>
      </Row>

      <Row gutter={[16, 16]}>
        <Col xs={24} lg={14}>
          <Card title="修改个人信息" size="small">
            <Form form={form} layout="vertical" onFinish={handleSaveProfile}>
              <Form.Item label="选择头像">
                <AvatarPicker library={avatarLibrary} count={avatarCount} value={selectedAvatar} onChange={setSelectedAvatar} disabled={saving} />
              </Form.Item>
              <Row gutter={12}>
                <Col xs={24} sm={12}>
                  <Form.Item
                    label="用户名"
                    name="username"
                    rules={[{ required: true, message: '请输入用户名' }]}
                  >
                    <Input placeholder="3–32 位字母/数字/点/横线/下划线" />
                  </Form.Item>
                </Col>
                <Col xs={24} sm={12}>
                  <Form.Item label="绑定邮箱" name="email">
                    <Input placeholder="name@example.com（可留空）" />
                  </Form.Item>
                </Col>
              </Row>
              <Divider orientation="left" plain style={{ marginTop: 4 }}>修改密码（留空则不修改）</Divider>
              <Row gutter={12}>
                <Col xs={24} sm={8}>
                  <Form.Item label="原密码" name="current_password">
                    <Input.Password placeholder="修改密码时必填" autoComplete="current-password" />
                  </Form.Item>
                </Col>
                <Col xs={24} sm={8}>
                  <Form.Item label="新密码" name="new_password">
                    <Input.Password placeholder="6–128 位新密码" autoComplete="new-password" />
                  </Form.Item>
                </Col>
                <Col xs={24} sm={8}>
                  <Form.Item label="确认新密码" name="confirm_password">
                    <Input.Password placeholder="再次输入新密码" autoComplete="new-password" />
                  </Form.Item>
                </Col>
              </Row>
              <Button type="primary" htmlType="submit" icon={<SaveOutlined />} loading={saving}>
                保存个人信息
              </Button>
            </Form>
          </Card>
        </Col>

        <Col xs={24} lg={10}>
          <Card title={<Space><SafetyOutlined /><span>分组与权限</span></Space>} size="small">
            <Descriptions column={1} size="small" bordered>
              <Descriptions.Item label="账户角色">
                <Tag color={u.role === 'superadmin' ? 'gold' : 'blue'}>
                  {u.role === 'superadmin' ? '超级管理员' : '普通用户'}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label="功能权限">
                <Flex wrap="wrap" gap={4}>
                  {(u.permissions || []).map((p) => (
                    <Tag key={p}>{permMeta[p]?.label || p}</Tag>
                  ))}
                </Flex>
              </Descriptions.Item>
              <Descriptions.Item label="可用分组">
                {groups.length === 0 ? (
                  <Text type="secondary">暂未分配可用分组，请联系管理员</Text>
                ) : (
                  <Flex wrap="wrap" gap={6}>
                    {groups.map((g) => (
                      <Tag key={g.id} color="processing">
                        {g.name}（{(g.members || []).length} 个账户）
                      </Tag>
                    ))}
                  </Flex>
                )}
              </Descriptions.Item>
              <Descriptions.Item label="统一网关前缀">
                <Text code>{summary?.gateway?.api_prefix || '/v1'}</Text>
              </Descriptions.Item>
            </Descriptions>
          </Card>
        </Col>
      </Row>
    </Space>
  );
}
