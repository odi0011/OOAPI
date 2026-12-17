import { useCallback, useEffect, useRef, useState } from 'react';
import {
  App, Avatar, Button, Card, Col, Form, Input, Row, Skeleton, Tooltip, Typography,
} from 'antd';
import {
  ArrowRightOutlined, CheckOutlined, CopyOutlined, KeyOutlined,
  LockOutlined, LogoutOutlined, SaveOutlined, UserOutlined, WalletOutlined,
} from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';
import AvatarPicker from './AvatarPicker';

const { Text } = Typography;

function splitODParts(value) {
  const formatted = fmtOD(value);
  const dot = formatted.indexOf('.');
  if (dot < 0 || formatted.length - dot - 1 <= 2) {
    return { main: formatted, tail: '' };
  }
  return {
    main: formatted.slice(0, dot + 3),
    tail: formatted.slice(dot + 3),
  };
}

function ODAmount({ value, unit, className = '' }) {
  const { main, tail } = splitODParts(value);
  return (
    <span className={`od-amount${className ? ` ${className}` : ''}`} title={`${fmtOD(value)}${unit ? ` ${unit}` : ''}`}>
      <span className="od-amount-main">{main}</span>
      {tail && <span className="od-amount-tail">{tail}</span>}
      {unit && <span className="od-amount-unit">{unit}</span>}
    </span>
  );
}

export function ProfilePage({
  user,
  avatarLibrary = [],
  avatarCount = 6,
  onUserUpdated,
  onLogout,
  onNavigate,
  canManageKeys,
  wallet,
}) {
  const { message } = App.useApp();
  const [loading, setLoading] = useState(true);
  const [summary, setSummary] = useState(null);
  const [savingProfile, setSavingProfile] = useState(false);
  const [savingPassword, setSavingPassword] = useState(false);
  const [selectedAvatar, setSelectedAvatar] = useState(user?.avatar || '');
  const [copiedPrefix, setCopiedPrefix] = useState(false);
  const copyTimerRef = useRef(null);
  const [profileForm] = Form.useForm();
  const [passwordForm] = Form.useForm();

  const watchedUsername = Form.useWatch('username', profileForm);
  const watchedEmail = Form.useWatch('email', profileForm);

  useEffect(() => () => clearTimeout(copyTimerRef.current), []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api('/api/me/summary');
      setSummary(data);
      const u = data.user || user;
      setSelectedAvatar(u?.avatar || '');
      profileForm.setFieldsValue({
        username: u?.username || '',
        email: u?.email || '',
      });
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [profileForm, user.id, message]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => { load(); }, [load]);

  const handleSaveProfile = async (values) => {
    setSavingProfile(true);
    try {
      const payload = {
        avatar: selectedAvatar || undefined,
        username: values.username?.trim(),
        email: values.email?.trim() ?? '',
      };
      const res = await api('/api/auth/profile', { method: 'PATCH', body: payload });
      if (res?.user && onUserUpdated) onUserUpdated(res.user);
      message.success('基本资料已更新');
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSavingProfile(false);
    }
  };

  const handleSavePassword = async (values) => {
    setSavingPassword(true);
    try {
      const res = await api('/api/auth/profile', {
        method: 'PATCH',
        body: {
          current_password: values.current_password,
          new_password: values.new_password,
        },
      });
      if (res?.user && onUserUpdated) onUserUpdated(res.user);
      passwordForm.resetFields();
      message.success('密码已更新，其他设备需重新登录');
    } catch (err) {
      message.error(err.message);
    } finally {
      setSavingPassword(false);
    }
  };

  if (loading && !summary) {
    return (
      <div className="profile-page">
        <Card className="profile-surface" aria-busy="true">
          <Skeleton active avatar={{ size: 56 }} paragraph={{ rows: 3 }} />
        </Card>
        <div className="profile-settings-grid">
          <Card className="profile-surface" aria-busy="true"><Skeleton active paragraph={{ rows: 4 }} /></Card>
          <Card className="profile-surface" aria-busy="true"><Skeleton active paragraph={{ rows: 4 }} /></Card>
        </div>
      </div>
    );
  }

  const u = summary?.user || user || {};
  const live = wallet?.totals;
  const currency = live?.currency_name || summary?.currency_name || 'OD币';
  const balance = live?.balance_od ?? summary?.balance_od ?? u.balance_od ?? 0;
  const redeemed = live?.total_redeemed_od ?? summary?.total_redeemed_od ?? 0;
  const spent = live?.total_spent_od ?? summary?.total_spent_od ?? 0;
  const keyCount = Math.round(Number(live?.key_count ?? summary?.key_count ?? 0));
  const prefix = summary?.gateway?.api_prefix || '/v1';
  const publicBase = (summary?.gateway?.public_base_url || '').replace(/\/+$/, '');
  const copyTarget = publicBase ? `${publicBase}${prefix}` : prefix;
  const integrated = Boolean(wallet?.connected);
  const createdDate = u.created_at ? String(u.created_at).slice(0, 10) : '—';
  const previewAvatar = selectedAvatar || u.avatar || undefined;

  const profileDirty = Boolean(
    summary && (
      (selectedAvatar && selectedAvatar !== (u.avatar || ''))
      || (watchedUsername !== undefined && watchedUsername.trim() !== (u.username || ''))
      || (watchedEmail !== undefined && watchedEmail.trim() !== (u.email || ''))
    ),
  );

  const copyGateway = async () => {
    try {
      await navigator.clipboard.writeText(copyTarget);
      setCopiedPrefix(true);
      clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => setCopiedPrefix(false), 1800);
      message.success(`已复制 ${copyTarget}`);
    } catch {
      message.error('复制失败，请手动复制');
    }
  };

  return (
    <div className="profile-page">
      <section className="profile-surface profile-overview" aria-label="账户与资产概览">
        <div className="profile-overview-top">
          <div className="profile-identity">
            <div className="profile-avatar-frame">
              <Avatar
                size={56}
                alt=""
                src={previewAvatar}
                icon={!previewAvatar ? <UserOutlined aria-hidden /> : undefined}
                className="profile-avatar"
              />
              <span
                className={`profile-presence${integrated ? ' is-live' : ''}`}
                title={integrated ? '余额实时同步中' : '正在连接同步'}
                aria-hidden="true"
              />
            </div>
            <div className="profile-identity-body">
              <div className="profile-name-row">
                <h2 className="profile-username">{u.username}</h2>
                <span className={`profile-role-badge${u.role === 'superadmin' ? ' is-admin' : ''}`}>
                  {u.role === 'superadmin' ? '超级管理员' : '普通用户'}
                </span>
              </div>
              <div className="profile-meta-row">
                <span className="profile-meta-group">
                  <span className="profile-meta-item">{u.email || '未绑定邮箱'}</span>
                  <span className="profile-meta-sep" aria-hidden="true">·</span>
                  <span className="profile-meta-item" title={u.created_at || undefined}>注册于 {createdDate}</span>
                </span>
                <span className={`profile-sync-chip${integrated ? ' is-live' : ''}`}>
                  <span className="profile-sync-dot" aria-hidden="true" />
                  {integrated ? '实时同步' : '连接同步中'}
                </span>
              </div>
            </div>
          </div>

          <div className="profile-balance-block">
            <div className="profile-balance-readout">
              <span className="profile-balance-label">可用余额</span>
              <ODAmount value={balance} unit={currency} className="is-hero" />
            </div>
            <div className="profile-actions">
              <Button type="primary" icon={<WalletOutlined aria-hidden />} onClick={() => onNavigate?.('redeem')}>
                去兑换 {currency}
              </Button>
              {canManageKeys && (
                <Button icon={<KeyOutlined aria-hidden />} onClick={() => onNavigate?.('keys')}>
                  管理 API Key
                </Button>
              )}
              <Button
                type="text"
                className="profile-logout-btn"
                icon={<LogoutOutlined aria-hidden />}
                onClick={onLogout}
              >
                退出登录
              </Button>
            </div>
          </div>
        </div>

        <div className="profile-ledger">
          <div className="profile-ledger-cell">
            <span className="profile-ledger-label">累计兑换</span>
            <div className="profile-ledger-value">
              <ODAmount value={redeemed} unit={currency} />
            </div>
            <span className="profile-ledger-hint">全部历史兑换</span>
          </div>

          <div className="profile-ledger-cell">
            <span className="profile-ledger-label">累计消费</span>
            <div className="profile-ledger-value">
              <ODAmount value={spent} unit={currency} />
            </div>
            <span className="profile-ledger-hint">含已删除 Key 消耗</span>
          </div>

          {canManageKeys ? (
            <button
              type="button"
              className="profile-ledger-cell is-interactive"
              onClick={() => onNavigate?.('keys')}
            >
              <span className="profile-ledger-label">
                名下 API Key
                <ArrowRightOutlined className="profile-ledger-arrow" aria-hidden />
              </span>
              <div className="profile-ledger-value">
                <span className="od-amount">
                  <span className="od-amount-main">{keyCount.toLocaleString('zh-CN')}</span>
                  <span className="od-amount-unit">个</span>
                </span>
              </div>
              <span className="profile-ledger-hint">点击前往密钥管理</span>
            </button>
          ) : (
            <div className="profile-ledger-cell">
              <span className="profile-ledger-label">名下 API Key</span>
              <div className="profile-ledger-value">
                <span className="od-amount">
                  <span className="od-amount-main">{keyCount.toLocaleString('zh-CN')}</span>
                  <span className="od-amount-unit">个</span>
                </span>
              </div>
              <span className="profile-ledger-hint">当前密钥数量</span>
            </div>
          )}

          <div className="profile-ledger-cell">
            <span className="profile-ledger-label">统一网关入口</span>
            <div className="profile-ledger-value profile-gateway-row">
              <Tooltip title={copyTarget}>
                <code className="profile-gateway-code">{prefix}</code>
              </Tooltip>
              <Button
                type="text"
                size="small"
                className={`profile-copy-btn${copiedPrefix ? ' is-copied' : ''}`}
                aria-label="复制网关入口"
                icon={copiedPrefix ? <CheckOutlined aria-hidden /> : <CopyOutlined aria-hidden />}
                onClick={copyGateway}
              >
                {copiedPrefix ? '已复制' : '复制'}
              </Button>
            </div>
            <span className="profile-ledger-hint">OpenAI · Claude · Gemini</span>
          </div>
        </div>
      </section>

      <div className="profile-settings-grid">
        <section className="profile-surface profile-panel" aria-labelledby="profile-basic-title">
          <div className="profile-panel-head">
            <h3 id="profile-basic-title" className="profile-panel-title">基本资料</h3>
            {profileDirty && <span className="profile-dirty-tag">未保存更改</span>}
          </div>
          <Form
            form={profileForm}
            layout="vertical"
            requiredMark={false}
            className="profile-panel-form"
            onFinish={handleSaveProfile}
          >
            <div className="profile-avatar-box">
              <AvatarPicker
                library={avatarLibrary}
                count={avatarCount}
                value={selectedAvatar}
                onChange={setSelectedAvatar}
                disabled={savingProfile}
                preserveSelection
                label="头像"
              />
            </div>

            <Row gutter={14}>
              <Col xs={24} sm={12}>
                <Form.Item
                  label="用户名"
                  name="username"
                  rules={[
                    { required: true, message: '请输入用户名' },
                    { pattern: /^[A-Za-z0-9_.-]{3,32}$/, message: '需为 3–32 位字母、数字、点、横线或下划线' },
                  ]}
                >
                  <Input placeholder="3–32 位字母/数字/点/横线/下划线" autoComplete="username" />
                </Form.Item>
              </Col>
              <Col xs={24} sm={12}>
                <Form.Item
                  label="绑定邮箱"
                  name="email"
                  rules={[{ type: 'email', max: 200, message: '请输入有效的邮箱地址' }]}
                >
                  <Input placeholder="name@example.com（选填）" autoComplete="email" />
                </Form.Item>
              </Col>
            </Row>

            <div className="profile-panel-footer">
              <Text type="secondary" className="profile-panel-note">头像切换可即时在顶部预览，保存后生效</Text>
              <Button type="primary" htmlType="submit" icon={<SaveOutlined aria-hidden />} loading={savingProfile}>
                保存基本资料
              </Button>
            </div>
          </Form>
        </section>

        <section className="profile-surface profile-panel" aria-labelledby="profile-security-title">
          <div className="profile-panel-head">
            <h3 id="profile-security-title" className="profile-panel-title">账号安全</h3>
            <span className="profile-panel-sub">修改登录密码</span>
          </div>
          <Form
            form={passwordForm}
            layout="vertical"
            requiredMark={false}
            className="profile-panel-form"
            onFinish={handleSavePassword}
          >
            <Form.Item
              label="当前密码"
              name="current_password"
              rules={[{ required: true, message: '请输入当前密码' }]}
            >
              <Input.Password placeholder="输入当前登录密码" autoComplete="current-password" />
            </Form.Item>

            <Row gutter={14}>
              <Col xs={24} sm={12}>
                <Form.Item
                  label="新密码"
                  name="new_password"
                  rules={[
                    { required: true, message: '请输入新密码' },
                    { min: 6, max: 128, message: '请输入 6–128 位密码' },
                  ]}
                >
                  <Input.Password placeholder="6–128 位新密码" autoComplete="new-password" />
                </Form.Item>
              </Col>
              <Col xs={24} sm={12}>
                <Form.Item
                  label="确认新密码"
                  name="confirm_password"
                  dependencies={['new_password']}
                  rules={[
                    { required: true, message: '请再次输入新密码' },
                    ({ getFieldValue }) => ({
                      validator: (_, value) => !value || value === getFieldValue('new_password')
                        ? Promise.resolve()
                        : Promise.reject(new Error('两次输入的新密码不一致')),
                    }),
                  ]}
                >
                  <Input.Password placeholder="再次输入新密码" autoComplete="new-password" />
                </Form.Item>
              </Col>
            </Row>

            <div className="profile-panel-footer">
              <Text type="secondary" className="profile-panel-note">修改密码后，其他已登录设备需重新登录</Text>
              <Button htmlType="submit" icon={<LockOutlined aria-hidden />} loading={savingPassword}>
                更新密码
              </Button>
            </div>
          </Form>
        </section>
      </div>
    </div>
  );
}
