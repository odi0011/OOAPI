import React, { useCallback, useEffect, useState } from 'react';
import {
  Alert, App as AntApp, Avatar, Button, Card, Checkbox, Flex, Input, InputNumber,
  Modal, Select, Space, Switch, Table, Tag, Typography,
} from 'antd';
import { UserOutlined, WalletOutlined } from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';
import { balanceDeltaError } from './formValidation.mjs';

export default function UserPermissions({ currentUserId, onAuditChange, asPage = false, onBalanceChanged }) {
  const { message } = AntApp.useApp();
  const [users, setUsers] = useState([]);
  const [meta, setMeta] = useState([]);
  const [loading, setLoading] = useState(true);
  const [savingId, setSavingId] = useState(null);
  const [balUser, setBalUser] = useState(null);
  const [balDelta, setBalDelta] = useState(10);
  const [balReason, setBalReason] = useState('');
  const [balSaving, setBalSaving] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api('/api/users');
      setUsers(res.users || []);
      setMeta(res.permissions_meta || []);
    } catch (err) {
      message.error(err.message);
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
      if ('content_audit' in body) {
        if (userId === currentUserId) onAuditChange?.(res.user.content_audit);
        message.success(res.user.content_audit === 'pending' ? '等待用户确认审计告知' : body.content_audit ? '内容审计已开启' : '内容审计已关闭');
      } else message.success('权限已更新');
    } catch (err) {
      message.error(err.message);
    } finally {
      setSavingId(null);
    }
  }

  async function submitBalance() {
    if (!balUser) return;
    const problem = balanceDeltaError(balDelta);
    if (problem) { message.error(problem); return; }
    setBalSaving(true);
    try {
      const res = await api(`/api/admin/users/${balUser.id}/balance`, {
        method: 'POST',
        body: { delta_od: Number(balDelta || 0), reason: balReason },
      });
      setUsers((prev) => prev.map((u) => (u.id === balUser.id ? { ...u, balance_od: res.balance_after } : u)));
      if (balUser.id === currentUserId) onBalanceChanged?.(res.balance_after);
      message.success(`已调整 ${balUser.username} 余额至 ${fmtOD(res.balance_after)} OD币`);
      setBalUser(null);
      setBalReason('');
    } catch (err) {
      message.error(err.message);
    } finally {
      setBalSaving(false);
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
          <Avatar size={28} alt="" src={row.avatar || undefined} icon={<UserOutlined aria-hidden />} />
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
      title: 'OD币余额',
      dataIndex: 'balance_od',
      key: 'balance_od',
      width: 150,
      render: (v, row) => (
        <Space size={6}>
          <Tag color="gold">{fmtOD(v)}</Tag>
          <Button
            size="small"
            type="link"
            icon={<WalletOutlined aria-hidden />}
            style={{ padding: 0 }}
            onClick={() => { setBalUser(row); setBalDelta(10); setBalReason(''); }}
          >
            调账
          </Button>
        </Space>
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
          aria-label={`${row.username} 权限`}
          options={permOptions}
          value={perms}
          disabled={row.role === 'superadmin' || savingId === row.id}
          onChange={(nextPerms) => patchUser(row.id, { permissions: nextPerms })}
        />
      ),
    },
    ...(users.some(u=>u.id===currentUserId && u.role==='superadmin') ? [{
      title:'内容审计', key:'content_audit', width:100,
      render:(_,row)=><Flex vertical gap={4} align="start">
        <Switch size="small" aria-label={row.username+' 内容审计'} checked={['pending','active'].includes(row.content_audit)}
          disabled={savingId!==null} onChange={v=>patchUser(row.id,{content_audit:v})} />
        {row.content_audit==='pending' && <Tag color="gold" bordered={false}>待确认</Tag>}
      </Flex>
    }] : []),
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

  const content = (
    <Flex vertical gap={12}>
      <Table
        rowKey="id"
        size="small"
        loading={loading}
        dataSource={users}
        columns={columns}
        pagination={{ pageSize: 20, showSizeChanger: false, hideOnSinglePage: true, showTotal: (total) => `共 ${total} 个用户` }}
        scroll={{ x: 'max-content' }}
      />
      <Modal
        open={Boolean(balUser)}
        title={`调整 OD币余额 · ${balUser?.username || ''}`}
        onCancel={() => setBalUser(null)}
        onOk={submitBalance}
        confirmLoading={balSaving}
        destroyOnHidden
      >
        <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Typography.Text type="secondary">
            当前余额：{fmtOD(balUser?.balance_od)} OD币（正数为充值，负数为扣减）
          </Typography.Text>
          <InputNumber aria-label="调账金额" value={balDelta} onChange={(v) => setBalDelta(v)} step={5} style={{ width: '100%' }} addonAfter="OD币" />
          <Input aria-label="调账原因备注" placeholder="调账原因备注（选填）" value={balReason} onChange={(e) => setBalReason(e.target.value)} maxLength={120} />
        </Space>
      </Modal>
    </Flex>
  );

  return asPage ? <Card size="small" title="用户与权限管理（超管）">{content}</Card> : content;
}
