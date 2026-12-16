import { useCallback, useEffect, useState } from 'react';
import {
  App, Avatar, Badge, Button, Card, Col, Divider, Flex, Form, Input, Row, Space, Spin, Tag, Typography,
} from 'antd';
import {
  KeyOutlined, LogoutOutlined, SaveOutlined, UserOutlined, WalletOutlined,
} from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';
import { AnimatedNumber } from './wallet';
import AvatarPicker from './AvatarPicker';

const { Title, Text } = Typography;

function Metric({ label, value, hint, formatter = fmtOD }) {
  return (
    <Card size="small" className="profile-metric" bordered={false}>
      <Text type="secondary" className="profile-metric-label">{label}</Text>
      <div className="profile-metric-value"><AnimatedNumber value={value} formatter={formatter} /></div>
      {hint && <Text type="secondary" className="profile-metric-hint">{hint}</Text>}
    </Card>
  );
}

export function ProfilePage({ user, avatarLibrary = [], avatarCount = 6, onUserUpdated, onLogout, onNavigate, canManageKeys, wallet }) {
  const { message } = App.useApp();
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
  }, [form, user.id, message]);

  useEffect(() => { load(); }, [load]);

  const handleSaveProfile = async (values) => {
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
      message.success(values.new_password ? '密码已更新，其他设备需重新登录' : '个人信息已更新');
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
  const live = wallet?.totals;
  const currency = live?.currency_name || summary?.currency_name || 'OD币';
  const balance = live?.balance_od ?? summary?.balance_od ?? u.balance_od ?? 0;
  const redeemed = live?.total_redeemed_od ?? summary?.total_redeemed_od ?? 0;
  const spent = live?.total_spent_od ?? summary?.total_spent_od ?? 0;
  const keyCount = live?.key_count ?? summary?.key_count ?? 0;
  const prefix = summary?.gateway?.api_prefix || '/v1';
  const integrated = Boolean(wallet?.connected);

  return (
    <Flex vertical gap={16} className="profile-page">
      <Card className="profile-hero" bordered={false}>
        <div className="profile-hero-orb orb-a" aria-hidden="true" />
        <div className="profile-hero-orb orb-b" aria-hidden="true" />
        <Flex className="profile-hero-main" justify="space-between" align="center" wrap="wrap" gap={20}>
          <Flex align="center" gap={16} style={{ minWidth: 0 }}>
            <div className="profile-avatar-wrap">
              <Avatar size={66} alt="" src={u.avatar || undefined} icon={!u.avatar ? <UserOutlined aria-hidden /> : undefined} />
              <span className={`profile-presence${integrated ? ' is-live' : ''}`} aria-hidden="true" />
            </div>
            <div style={{ minWidth: 0, overflowWrap: 'anywhere' }}>
              <Text className="profile-eyebrow">ODAI · PERSONAL CONSOLE</Text>
              <Flex align="center" gap={8} wrap>
                <Title level={2} className="profile-username">{u.username}</Title>
                <Tag color={u.role === 'superadmin' ? 'gold' : 'blue'} bordered={false}>
                  {u.role === 'superadmin' ? '超级管理员' : '普通用户'}
                </Tag>
              </Flex>
              <Text className="profile-meta">{u.email || '未绑定邮箱'} · 注册于 {u.created_at || '—'}</Text>
            </div>
          </Flex>

          <div className="profile-wallet">
            <Flex align="center" gap={8} wrap>
              <span className="profile-wallet-icon" aria-hidden="true"><WalletOutlined /></span>
              <Text className="profile-wallet-label">实时余额</Text>
              <Badge status={integrated ? 'success' : 'default'}
                text={<span className="profile-sync">{integrated ? '实时同步中' : '正在连接同步'}</span>} />
            </Flex>
            <div className="profile-wallet-value">
              <AnimatedNumber value={Number(balance || 0)} formatter={fmtOD} />
              <span>{currency}</span>
            </div>
            <Space wrap className="profile-actions">
              <Button type="primary" icon={<WalletOutlined aria-hidden />} onClick={() => onNavigate?.('redeem')}>
                去兑换 {currency}
              </Button>
              {canManageKeys && <Button icon={<KeyOutlined aria-hidden />} onClick={() => onNavigate?.('keys')}>
                管理 API Key
              </Button>}
              <Button danger icon={<LogoutOutlined aria-hidden />} onClick={onLogout}>退出登录</Button>
            </Space>
          </div>
        </Flex>
      </Card>

      <Row gutter={[14, 14]} className="profile-stats">
        <Col xs={12} lg={6}>
          <Metric label={`累计兑换 (${currency})`} value={redeemed} hint="包含全部历史兑换" />
        </Col>
        <Col xs={12} lg={6}>
          <Metric label={`累计消费 (${currency})`} value={spent} hint="包含已删除 Key 的消费" />
        </Col>
        <Col xs={12} lg={6}>
          <Metric label="名下 API Key" value={keyCount} formatter={(v) => `${Math.round(v).toLocaleString('zh-CN')} 个`} hint="实时更新数量" />
        </Col>
        <Col xs={12} lg={6}>
          <Card size="small" className="profile-metric profile-gateway" bordered={false}>
            <Text type="secondary" className="profile-metric-label">统一网关入口</Text>
            <div className="profile-prefix"><Text code copyable>{prefix}</Text></div>
            <Text type="secondary" className="profile-metric-hint">OpenAI / Claude / Gemini 适配</Text>
          </Card>
        </Col>
      </Row>

      <Card title="基本资料与账号安全" size="small" className="profile-form-card">
        <Form form={form} layout="vertical" onFinish={handleSaveProfile}>
          <Row gutter={[18, 4]} align="top">
            <Col xs={24} md={9}>
              <Form.Item>
                <AvatarPicker library={avatarLibrary} count={avatarCount} value={selectedAvatar}
                  onChange={setSelectedAvatar} disabled={saving} />
              </Form.Item>
            </Col>
            <Col xs={24} md={15}>
              <Row gutter={12}>
                <Col xs={24} sm={12}>
                  <Form.Item label="用户名" name="username"
                    rules={[{ required: true, message: '请输入用户名' },
                      { pattern: /^[A-Za-z0-9_.-]{3,32}$/, message: '需为 3–32 位字母、数字、点、横线或下划线' }]}>
                    <Input placeholder="3–32 位字母/数字/点/横线/下划线" autoComplete="username" />
                  </Form.Item>
                </Col>
                <Col xs={24} sm={12}>
                  <Form.Item label="绑定邮箱" name="email" rules={[{ type: 'email', max: 200, message: '请输入有效的邮箱地址' }]}>
                    <Input placeholder="name@example.com（可留空）" autoComplete="email" />
                  </Form.Item>
                </Col>
              </Row>
              <Divider orientation="left" plain className="profile-divider">修改密码（留空则不修改）</Divider>
              <Row gutter={12}>
                <Col xs={24} sm={8}>
                  <Form.Item label="原密码" name="current_password" dependencies={['new_password']}
                    rules={[({ getFieldValue }) => ({ required: !!getFieldValue('new_password'), message: '请填写原密码' })]}>
                    <Input.Password placeholder="修改密码时必填" autoComplete="current-password" />
                  </Form.Item>
                </Col>
                <Col xs={24} sm={8}>
                  <Form.Item label="新密码" name="new_password" rules={[{ min: 6, max: 128, message: '请输入 6–128 位密码' }]}>
                    <Input.Password placeholder="6–128 位新密码" autoComplete="new-password" />
                  </Form.Item>
                </Col>
                <Col xs={24} sm={8}>
                  <Form.Item label="确认新密码" name="confirm_password" dependencies={['new_password']}
                    rules={[({ getFieldValue }) => ({ validator: (_, value) => (value || '') === (getFieldValue('new_password') || '')
                      ? Promise.resolve() : Promise.reject(new Error('两次输入的新密码不一致')) })]}>
                    <Input.Password placeholder="再次输入新密码" autoComplete="new-password" />
                  </Form.Item>
                </Col>
              </Row>
            </Col>
          </Row>
          <Button type="primary" htmlType="submit" icon={<SaveOutlined aria-hidden />} loading={saving}>
            保存个人信息
          </Button>
        </Form>
      </Card>
    </Flex>
  );
}
