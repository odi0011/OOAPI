import React, { useCallback, useEffect, useState } from 'react';
import { Alert, App as AntApp, Avatar, Checkbox, Flex, Select, Switch, Table, Tag, Typography } from 'antd';
import { UserOutlined } from '@ant-design/icons';
import { api } from './api';

export default function UserPermissions({ currentUserId }) {
  const { message } = AntApp.useApp();
  const [users, setUsers] = useState([]);
  const [meta, setMeta] = useState([]);
  const [loading, setLoading] = useState(true);
  const [savingId, setSavingId] = useState(null);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await api('/api/users');
      setUsers(res.users || []);
      setMeta(res.permissions_meta || []);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  async function patchUser(userId, body) {
    setSavingId(userId);
    try {
      const res = await api(`/api/users/${userId}`, { method: 'PATCH', body });
      setUsers((prev) => prev.map((item) => (item.id === userId ? res.user : item)));
      message.success('权限已更新');
    } catch (err) {
      message.error(err.message);
    } finally {
      setSavingId(null);
    }
  }

  const permOptions = meta.map((item) => ({ label: item.label, value: item.key }));

  const columns = [
    {
      title: '用户',
      dataIndex: 'username',
      key: 'username',
      width: 170,
      render: (name, row) => (
        <Flex align="center" gap={8}>
          <Avatar size={28} alt={name} src={row.avatar || undefined} icon={<UserOutlined aria-hidden />} />
          <Flex vertical style={{ minWidth: 0 }}>
            <Flex align="center" gap={6} wrap>
              <Typography.Text strong ellipsis>{name}</Typography.Text>
              {row.id === currentUserId && <Tag color="blue" bordered={false} style={{ marginInlineEnd: 0 }}>当前</Tag>}
            </Flex>
            {row.email && <Typography.Text type="secondary" style={{ fontSize: 12 }} ellipsis>{row.email}</Typography.Text>}
          </Flex>
        </Flex>
      ),
    },
    {
      title: '角色',
      dataIndex: 'role',
      key: 'role',
      width: 130,
      render: (role, row) => (
        <Select
          size="small"
          aria-label={`${row.username} 角色`}
          style={{ width: 112 }}
          value={role}
          disabled={savingId === row.id}
          options={[
            { value: 'superadmin', label: '超级管理员' },
            { value: 'viewer', label: '普通用户' },
          ]}
          onChange={(nextRole) => patchUser(row.id, { role: nextRole })}
        />
      ),
    },
    {
      title: '权限颗粒',
      dataIndex: 'permissions',
      key: 'permissions',
      render: (perms, row) => (
        <Checkbox.Group
          options={permOptions}
          value={perms}
          disabled={row.role === 'superadmin' || savingId === row.id}
          onChange={(nextPerms) => patchUser(row.id, { permissions: nextPerms })}
        />
      ),
    },
    {
      title: '状态',
      dataIndex: 'enabled',
      key: 'enabled',
      width: 72,
      render: (enabled, row) => (
        <Switch
          size="small"
          aria-label={`启用 ${row.username}`}
          checked={enabled}
          loading={savingId === row.id}
          onChange={(nextEnabled) => patchUser(row.id, { enabled: nextEnabled })}
        />
      ),
    },
  ];

  return (
    <Flex vertical gap={12}>
      {error && <Alert type="error" showIcon message={error} />}
      <Table
        rowKey="id"
        size="small"
        loading={loading}
        dataSource={users}
        columns={columns}
        pagination={false}
        scroll={{ x: 600 }}
      />
    </Flex>
  );
}
