import { useEffect, useState } from 'react';
import { App, Avatar, Button, Col, Form, Input, Row, Typography } from 'antd';
import { LockOutlined, LogoutOutlined, SaveOutlined, UserOutlined } from '@ant-design/icons';
import { api } from './api';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import AvatarPicker from './AvatarPicker';

const { Text } = Typography;

export function ProfilePage({
  user,
  avatarLibrary = [],
  avatarCount = 6,
  onUserUpdated,
  onLogout,
}) {
  const { message } = App.useApp();
  const [savingProfile, setSavingProfile] = useState(false);
  const [savingPassword, setSavingPassword] = useState(false);
  const [selectedAvatar, setSelectedAvatar] = useState(user?.avatar || '');
  const [sessions, setSessions] = useState([]);
  const [loadingSessions, setLoadingSessions] = useState(false);
  const [revokingSessionId, setRevokingSessionId] = useState('');
  const [revokingOthers, setRevokingOthers] = useState(false);
  const [profileForm] = Form.useForm();
  const [passwordForm] = Form.useForm();

  const watchedUsername = Form.useWatch('username', profileForm);
  const watchedEmail = Form.useWatch('email', profileForm);

  const loadSessions = async () => {
    setLoadingSessions(true);
    try {
      const res = await api('/api/auth/sessions', { cache: 'no-store' });
      setSessions(Array.isArray(res?.sessions) ? res.sessions : []);
    } catch (err) {
      message.error(err.message || '加载登录会话失败');
    } finally {
      setLoadingSessions(false);
    }
  };

  useEffect(() => {
    setSelectedAvatar(user?.avatar || '');
    profileForm.setFieldsValue({
      username: user?.username || '',
      email: user?.email || '',
    });
  }, [user?.id, user?.username, user?.email, user?.avatar, profileForm]);

  useEffect(() => {
    if (!user?.id) {
      setSessions([]);
      return;
    }
    loadSessions();
  }, [user?.id]);

  const formatSessionTime = (value) => {
    if (value === undefined || value === null || value === '') return '—';
    const text = String(value);
    if (/^\d+$/.test(text)) {
      const date = new Date(Number(text) * 1000);
      if (!Number.isNaN(date.getTime())) {
        return date.toLocaleString('zh-CN', { hour12: false });
      }
    }
    return text;
  };

  const handleRevokeSession = async (sessionId) => {
    setRevokingSessionId(sessionId);
    try {
      await api(`/api/auth/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' });
      message.success('该设备已退出登录');
      await loadSessions();
    } catch (err) {
      message.error(err.message || '踢出会话失败');
    } finally {
      setRevokingSessionId('');
    }
  };

  const handleRevokeOthers = async () => {
    setRevokingOthers(true);
    try {
      const res = await api('/api/auth/sessions/revoke-others', { method: 'POST' });
      const revoked = Number(res?.revoked) || 0;
      message.success(revoked > 0 ? `已踢出 ${revoked} 个其他会话` : '没有其他登录会话');
      await loadSessions();
    } catch (err) {
      message.error(err.message || '踢出其他设备失败');
    } finally {
      setRevokingOthers(false);
    }
  };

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
      await loadSessions();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSavingPassword(false);
    }
  };

  const u = user || {};
  const createdDate = u.created_at ? String(u.created_at).slice(0, 10) : '—';
  const previewAvatar = selectedAvatar || u.avatar || undefined;

  const profileDirty = Boolean(
    (selectedAvatar && selectedAvatar !== (u.avatar || ''))
    || (watchedUsername !== undefined && watchedUsername.trim() !== (u.username || ''))
    || (watchedEmail !== undefined && watchedEmail.trim() !== (u.email || '')),
  );

  return (
    <div className="profile-page">
      <section className="profile-surface profile-header-card" aria-label="用户信息">
        <div className="profile-identity">
          <Avatar
            size={56}
            alt=""
            src={previewAvatar}
            icon={!previewAvatar ? <UserOutlined aria-hidden /> : undefined}
            className="profile-avatar"
          />
          <div className="profile-identity-body">
            <div className="profile-name-row">
              <h2 className="profile-username">{u.username}</h2>
              <span className={`profile-role-badge${u.role === 'superadmin' ? ' is-admin' : ''}`}>
                {u.role === 'superadmin' ? '超级管理员' : '普通用户'}
              </span>
            </div>
            <div className="profile-meta-row">
              <span className="profile-meta-item">{u.email || '未绑定邮箱'}</span>
              <span className="profile-meta-sep" aria-hidden="true">·</span>
              <Tooltip title={u.created_at || undefined}><span className="profile-meta-item">注册于 {createdDate}</span></Tooltip>
            </div>
          </div>
        </div>
        <Button
          className="profile-logout-btn"
          icon={<LogoutOutlined aria-hidden />}
          onClick={onLogout}
        >
          退出登录
        </Button>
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
                  rules={[
                    { type: 'email', message: '请输入有效的邮箱地址' },
                    { max: 200, message: '邮箱地址最多 200 个字符' },
                  ]}
                >
                  <Input placeholder="name@example.com（选填）" autoComplete="email" />
                </Form.Item>
              </Col>
            </Row>

            <div className="profile-panel-footer">
              <Text type="secondary" className="profile-panel-note">头像切换可即时预览，保存后生效</Text>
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
              rules={[
                { required: true, message: '请输入当前密码' },
                { max: 128, message: '当前密码最多 128 个字符' },
              ]}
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

          <section
            aria-labelledby="profile-sessions-title"
            style={{
              marginTop: 18,
              paddingTop: 16,
              borderTop: '1px solid var(--hairline)',
              display: 'flex',
              flexDirection: 'column',
              gap: 12,
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '10px 14px', flexWrap: 'wrap' }}>
              <div style={{ minWidth: 0 }}>
                <h4 id="profile-sessions-title" style={{ margin: 0, fontSize: 14, fontWeight: 600, color: 'var(--ink)' }}>
                  登录会话
                </h4>
                <Text type="secondary" className="profile-panel-note">查看已登录设备，可踢出不再使用的会话</Text>
              </div>
              <Button
                className="profile-logout-btn"
                icon={<LogoutOutlined aria-hidden />}
                loading={revokingOthers}
                disabled={loadingSessions}
                onClick={handleRevokeOthers}
              >
                踢出其他所有设备
              </Button>
            </div>

            {loadingSessions && sessions.length === 0 ? (
              <Text type="secondary" className="profile-panel-note">正在加载登录会话…</Text>
            ) : sessions.length === 0 ? (
              <Text type="secondary" className="profile-panel-note">暂无登录会话</Text>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {sessions.map((session) => (
                  <div
                    key={session.id}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 12,
                      padding: '10px 12px',
                      borderRadius: 10,
                      background: '#f8fafc',
                      border: '1px solid rgba(15, 23, 42, .055)',
                    }}
                  >
                    <div style={{ minWidth: 0, display: 'flex', flexDirection: 'column', gap: 3 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                        <span style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink)' }}>
                          {session.device_label || '未知设备'}
                        </span>
                        {session.current && <span className="profile-dirty-tag">当前会话</span>}
                        <span style={{ fontSize: 11.5, color: '#8c98aa' }}>
                          会话 {String(session.id || '').slice(0, 8)}
                        </span>
                      </div>
                      <span style={{ fontSize: 12, color: '#8c98aa' }}>
                        IP：{session.ip_masked || '未知'}
                      </span>
                      <span style={{ fontSize: 12, color: '#8c98aa' }}>
                        最近活跃：{formatSessionTime(session.last_seen_at)}
                      </span>
                      <span style={{ fontSize: 12, color: '#8c98aa' }}>
                        创建时间：{formatSessionTime(session.created_at)}
                      </span>
                      <span style={{ fontSize: 12, color: '#8c98aa' }}>
                        过期时间：{formatSessionTime(session.expires_at)}
                      </span>
                    </div>
                    {!session.current && (
                      <Button
                        danger
                        className="profile-logout-btn"
                        loading={revokingSessionId === session.id}
                        disabled={Boolean(revokingSessionId) && revokingSessionId !== session.id}
                        onClick={() => handleRevokeSession(session.id)}
                      >
                        踢出
                      </Button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </section>
        </section>
      </div>
    </div>
  );
}
