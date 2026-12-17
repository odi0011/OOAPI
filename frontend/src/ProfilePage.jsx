import { useEffect, useId, useState } from 'react';
import { App, Avatar, Button, Form, Input, Spin, Tag } from 'antd';
import { LogoutOutlined, SafetyOutlined, UserOutlined } from '@ant-design/icons';
import { api } from './api';
import AvatarPicker from './AvatarPicker';
import './profile-page.css';

const usernameRule = {
  pattern: /^[A-Za-z0-9_.-]{3,32}$/,
  message: '需为 3–32 位字母、数字、点、横线或下划线',
};

function PanelHeading({ id, icon, title, description }) {
  return (
    <div className="od-profile-panel-heading">
      <span className="od-profile-panel-icon" aria-hidden="true">{icon}</span>
      <div>
        <h3 id={id}>{title}</h3>
        <p>{description}</p>
      </div>
    </div>
  );
}

export function ProfilePage({ user, avatarLibrary = [], avatarCount = 6, onUserUpdated, onLogout }) {
  const { message } = App.useApp();
  const [profileForm] = Form.useForm();
  const [passwordForm] = Form.useForm();
  const [savedUser, setSavedUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(null);
  const [selectedAvatar, setSelectedAvatar] = useState(user?.avatar || '');
  const [showAvatarPicker, setShowAvatarPicker] = useState(false);
  const id = useId();
  const accountId = user?.id;

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setSavedUser(null);
    setShowAvatarPicker(false);
    passwordForm.resetFields();
    (async () => {
      let nextUser = user;
      try {
        const data = await api('/api/me/summary');
        nextUser = data?.user || user;
      } catch (err) {
        if (!cancelled) message.error(err.message);
      } finally {
        if (!cancelled) {
          setSavedUser(nextUser);
          setSelectedAvatar(nextUser?.avatar || '');
          profileForm.setFieldsValue({ username: nextUser?.username || '', email: nextUser?.email || '' });
          setLoading(false);
        }
      }
    })();
    return () => { cancelled = true; };
    // Only reload when switching accounts; wallet and in-session user refreshes must not clear edits.
  }, [accountId, message, profileForm, passwordForm]);

  const u = savedUser || user || {};
  const pending = saving !== null;
  const canChooseAvatar = avatarLibrary.length > 0 && avatarCount > 0;
  const isSuperadmin = u.role === 'superadmin';

  const saveProfile = async (values) => {
    setSaving('profile');
    const payload = {
      username: values.username.trim(),
      email: values.email?.trim() ?? '',
      avatar: selectedAvatar || undefined,
    };
    try {
      const res = await api('/api/auth/profile', { method: 'PATCH', body: payload });
      const updated = res?.user || { ...u, ...payload, avatar: selectedAvatar };
      setSavedUser(updated);
      setSelectedAvatar(updated.avatar || '');
      setShowAvatarPicker(false);
      profileForm.setFieldsValue({ username: updated.username || '', email: updated.email || '' });
      if (res?.user) onUserUpdated?.(res.user);
      message.success('个人资料已更新');
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(null);
    }
  };

  const savePassword = async ({ current_password, new_password }) => {
    setSaving('password');
    try {
      const res = await api('/api/auth/profile', { method: 'PATCH', body: { current_password, new_password } });
      if (res?.user) {
        setSavedUser(res.user);
        onUserUpdated?.(res.user);
      }
      passwordForm.resetFields();
      message.success('密码已更新，其他设备需重新登录');
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(null);
    }
  };

  return (
    <div className="od-profile" aria-busy={loading}>
      <section className="od-profile-identity" aria-labelledby={id + '-identity'}>
        <div className="od-profile-person">
          <Avatar className="od-profile-avatar" size={54} alt="" src={u.avatar || undefined}
            icon={!u.avatar ? <UserOutlined aria-hidden="true" /> : undefined} />
          <div className="od-profile-person-copy">
            <div className="od-profile-person-title">
              <h2 id={id + '-identity'}>{u.username || '用户资料'}</h2>
              {u.role && <Tag color={isSuperadmin ? 'gold' : 'blue'} bordered={false}>
                {isSuperadmin ? '超级管理员' : '普通用户'}
              </Tag>}
            </div>
            {u.created_at && <p>注册于 {u.created_at}</p>}
          </div>
        </div>
        <Button className="od-profile-logout" icon={<LogoutOutlined aria-hidden="true" />}
          onClick={onLogout} disabled={!onLogout || pending}>退出登录</Button>
      </section>

      <Spin spinning={loading} tip="正在加载资料…">
        <div className="od-profile-forms">
          <section className="od-profile-panel" aria-labelledby={id + '-profile'}>
            <PanelHeading id={id + '-profile'} icon={<UserOutlined />} title="基本资料"
              description="修改头像、用户名和绑定邮箱。" />
            <Form name="personal-profile" form={profileForm} layout="vertical" onFinish={saveProfile}
              disabled={loading || pending} requiredMark={false} className="od-profile-form">
              <div className="od-profile-avatar-row">
                <Avatar className="od-profile-avatar" size={40} alt="" src={selectedAvatar || undefined}
                  icon={!selectedAvatar ? <UserOutlined aria-hidden="true" /> : undefined} />
                <Button htmlType="button" aria-expanded={showAvatarPicker} aria-controls={id + '-avatar-options'}
                  disabled={!canChooseAvatar || loading || pending}
                  onClick={() => setShowAvatarPicker((open) => !open)}>
                  {showAvatarPicker ? '收起头像' : '更换头像'}
                </Button>
              </div>
              <div id={id + '-avatar-options'} hidden={!showAvatarPicker}>
                {showAvatarPicker && (
                  <AvatarPicker library={avatarLibrary} count={avatarCount} value={selectedAvatar}
                    onChange={setSelectedAvatar} disabled={loading || pending} />
                )}
              </div>
              <Form.Item label="用户名" name="username" rules={[
                { required: true, message: '请输入用户名' }, usernameRule,
              ]}>
                <Input placeholder="输入用户名" autoComplete="username" />
              </Form.Item>
              <Form.Item label="绑定邮箱" name="email"
                rules={[{ type: 'email', max: 200, message: '请输入有效的邮箱地址' }]}>
                <Input type="email" placeholder="输入邮箱地址" autoComplete="email" />
              </Form.Item>
              <div className="od-profile-submit">
                <Button type="primary" htmlType="submit" loading={saving === 'profile'}>保存资料</Button>
              </div>
            </Form>
          </section>

          <section className="od-profile-panel" aria-labelledby={id + '-password'}>
            <PanelHeading id={id + '-password'} icon={<SafetyOutlined />} title="修改密码"
              description="通过当前密码验证身份。" />
            <Form name="personal-password" form={passwordForm} layout="vertical" onFinish={savePassword}
              disabled={loading || pending} requiredMark={false} className="od-profile-form">
              <Form.Item label="当前密码" name="current_password"
                rules={[{ required: true, message: '请输入当前密码' }]}>
                <Input.Password placeholder="输入当前登录密码" autoComplete="current-password" />
              </Form.Item>
              <Form.Item label="新密码" name="new_password" rules={[
                { required: true, message: '请输入新密码' },
                { min: 6, max: 128, message: '请输入 6–128 位密码' },
              ]}>
                <Input.Password placeholder="6–128 位字符" autoComplete="new-password" />
              </Form.Item>
              <Form.Item label="确认新密码" name="confirm_password" dependencies={['new_password']} rules={[
                { required: true, message: '请再次输入新密码' },
                ({ getFieldValue }) => ({
                  validator: (_, value) => !value || value === getFieldValue('new_password')
                    ? Promise.resolve() : Promise.reject(new Error('两次输入的新密码不一致')),
                }),
              ]}>
                <Input.Password placeholder="再次输入新密码" autoComplete="new-password" />
              </Form.Item>
              <div className="od-profile-submit">
                <Button type="primary" htmlType="submit" loading={saving === 'password'}>更新密码</Button>
              </div>
            </Form>
          </section>
        </div>
      </Spin>
    </div>
  );
}
