import React, { useState } from 'react';
import { Alert, Button, Flex, Form, Input, Typography } from 'antd';
import { OPENAI_API_BASE } from './openaiAccount.mjs';

export default function OpenAIOfficialFields({ editing, allowed, canRename, browserSecure, validateKey }) {
  const [rotating, setRotating] = useState(false);
  return <Flex vertical gap={8}>
    <div>
      <div><Typography.Text type="secondary">固定上游：</Typography.Text><Typography.Text code>{OPENAI_API_BASE}</Typography.Text></div>
      <Typography.Paragraph type="secondary" style={{ margin: '6px 0' }}>
        使用 OpenAI 项目 API Key，费用由对应 API 项目承担。ChatGPT 订阅不能作为共享网关上游；不要填写密码、Cookie 或订阅令牌。
      </Typography.Paragraph>
    </div>
    {!allowed && <Alert type="warning" showIcon message={browserSecure ? '此处未开放官方 Key 录入' : '请通过 HTTPS 管理入口添加或更换密钥'}
      description={browserSecure ? '仅限超管在已启用官方接入的受信入口操作。' : '当前页面不接收 OpenAI 密钥。'} />}
    <Form.Item name="name" label="账户名称" rules={[{ required: true, whitespace: true, message: '请输入账户名称' }]}>
      <Input maxLength={60} autoComplete="off" placeholder="例如：生产项目" disabled={!allowed && !canRename}/>
    </Form.Item>
    {allowed && editing && !rotating && <Flex align="center" gap={12}>
      <Typography.Text type="secondary">保留现有密钥</Typography.Text>
      <Button size="small" onClick={() => setRotating(true)}>更换密钥</Button>
    </Flex>}
    {allowed && (!editing || rotating) && <Form.Item name="api_key" label="项目 API Key" preserve={false} validateFirst
      rules={[{ required: true, whitespace: true, message: '请输入新的项目 API Key' }, validateKey]}>
      <Input.Password autoComplete="new-password" visibilityToggle={false} spellCheck={false} placeholder="输入项目 API Key" />
    </Form.Item>}
    {allowed && rotating && <Button type="link" size="small" style={{ alignSelf: 'flex-start', padding: 0 }}
      onClick={() => setRotating(false)}>取消更换，保留现有密钥</Button>}
  </Flex>;
}
