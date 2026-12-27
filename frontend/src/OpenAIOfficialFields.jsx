import React, { useState } from 'react';
import { Alert, Button, Flex, Form, Input, Segmented, Spin, Switch, Typography } from 'antd';
import { ExportOutlined } from '@ant-design/icons';
import { ProxySelect } from './proxyTags';
import { DEFAULT_OPENAI_API_KEY_NAME, DEFAULT_OPENAI_OAUTH_NAME } from './openaiAccount.mjs';

const accountLabel = (account) => account?.profile?.email || account?.profile?.uid || '已保存 ChatGPT 订阅';

export default function OpenAIOfficialFields({
  editing, allowed, canRename, browserSecure, validateKey,
  kind, onKindChange, oauthMode, onOauthModeChange,
  account, proxies, session, onStartOAuth, oauthStarting, credentialCount = 0,
}) {
  const [rotating, setRotating] = useState(false);
  const oauth = kind === 'oauth';
  const waiting = session?.status === 'pending';
  const failed = session?.status === 'error';
  const proxyRequired = oauth && !editing && proxies.length > 0;

  const proxyField = <Form.Item label="代理节点" name="proxy_id"
    rules={proxyRequired ? [{ required: true, message: '请选择代理节点' }] : []}>
    <ProxySelect proxies={proxies} aria-label="代理节点" placeholder={proxyRequired ? '请选择代理节点' : '不选即直连'} />
  </Form.Item>;

  const authSession = waiting ? <Flex vertical gap={12} className="authorization">
    <Alert type="info" showIcon message="在浏览器打开授权页并登录 ChatGPT"
      description={session.callback_hint || '授权后浏览器会跳转到 localhost:1455 并提示无法访问，请复制地址栏完整链接（包含 code 和 state）。'} />
    <Button href={session.auth_url} target="_blank" rel="noopener noreferrer" icon={<ExportOutlined aria-hidden />}>打开授权页</Button>
    <Typography.Text type="secondary" copyable={{ text: session.auth_url }} ellipsis style={{ maxWidth: '100%' }}>
      或复制授权链接
    </Typography.Text>
    <Flex align="center" gap={8} role="status"><Spin size="small" />等待完成授权</Flex>
    <Form.Item name="callback_url" label="回调链接" validateFirst
      rules={[{ required: true, whitespace: true, message: '请粘贴回调链接或授权码' }]}>
      <Input placeholder="http://localhost:1455/auth/callback?code=...&state=..." autoComplete="off" spellCheck={false} />
    </Form.Item>
  </Flex> : null;

  const sessionError = failed ? <Alert type="error" showIcon message={session.message || '授权失败，请重新发起'} /> : null;

  const gateWarning = !allowed && <Alert type="warning" showIcon message={browserSecure ? '当前入口未开放官方 OpenAI 凭据录入' : '请通过 HTTPS 管理入口添加或更换凭据'}
    description={browserSecure ? '请通过已启用官方接入的受信 HTTPS 入口操作。' : '当前页面不接收 OpenAI API Key 或订阅 Token。'} />;

  const dotField = allowed && <>
    <Form.Item name="dots_enabled" valuePropName="checked" label="Dot 模型">
      <Switch checkedChildren="已启用" unCheckedChildren="未启用" aria-label="启用 Dot 模型" />
    </Form.Item>

  </>;

  if (oauth) {
    return <Flex vertical gap={8}>
      {!editing && <Form.Item label="接入方式">
        <Segmented block aria-label="OpenAI 接入方式" value={kind} onChange={onKindChange} options={[
          { value: 'oauth', label: 'ChatGPT 订阅' },
          { value: 'api_key', label: '项目 API Key' },
        ]} />
      </Form.Item>}
      {editing && <Form.Item label="接入方式">
        <Segmented block disabled value="oauth" options={[{ value: 'oauth', label: 'ChatGPT 订阅' }]} />
      </Form.Item>}
      {gateWarning}
      <Form.Item name="name" label={editing ? '账户名称' : '账户名称（选填）'}
        rules={editing ? [{ required: true, whitespace: true, message: '请输入账户名称' }] : []}>
        <Input maxLength={60} autoComplete="off" disabled={!allowed && !canRename}
          placeholder={editing ? '例如：ChatGPT 订阅号' : `留空默认 ${DEFAULT_OPENAI_OAUTH_NAME}（例如：ChatGPT 订阅号）`} />
      </Form.Item>
      {dotField}
      {editing && <Alert type="info" showIcon
        message={`当前订阅账户：${accountLabel(account)}${account?.profile?.plan_type ? ` · ${account.profile.plan_type}` : ''}`}
        description={account?.profile?.has_refresh_token === false
          ? '该账户仅保存了 access token，过期后需要重新授权或导入 refresh token。'
          : '凭据已加密保存。可在下方重新授权，或导入新的凭据替换。'} />}
      {!editing && !waiting && <Form.Item label="添加方式">
        <Segmented block aria-label="ChatGPT 订阅添加方式" value={oauthMode} onChange={onOauthModeChange} options={[
          { value: 'login', label: '一键登录' },
          { value: 'import', label: '导入凭据' },
        ]} />
      </Form.Item>}
      {!waiting && !editing && oauthMode === 'login' && <Alert type="info" showIcon
        message="点击下方「一键登录」发起 OpenAI 官方授权"
        description="将生成 OpenAI 官方授权链接；完成登录后浏览器会跳转到 localhost:1455，复制地址栏完整链接贴回即可自动导入。" />}
      {!waiting && (editing || oauthMode === 'import') && <>
        <Form.Item name="credential" label={editing ? '导入新凭据（留空保留当前订阅）' : '订阅凭据'}
          rules={!editing ? [{ required: true, whitespace: true, message: '请粘贴订阅凭据' }] : []}>
          <Input.TextArea autoSize={{ minRows: 3, maxRows: 7 }} autoComplete="off" spellCheck={false}
            disabled={!allowed}
            placeholder={editing ? '留空不修改；可粘贴 RT / AT / auth.json 替换订阅凭据' : '粘贴 refresh token（rt_...）、access token，或 Codex auth.json / Sub2API / CLIProxyAPI 凭据 JSON；每行一个可批量导入'} />
        </Form.Item>
        <Typography.Paragraph type="secondary" style={{ marginTop: -8, marginBottom: 0 }}>
          支持 JSON 凭据与 refresh token / access token。仅 access token 时过期后无法自动续期；建议使用带 refresh token 的 auth.json。
          {!editing && credentialCount > 1 && ` 已检测到 ${credentialCount} 个凭据，将按行依次导入并自动为账户名称追加序号。`}
          {!editing && credentialCount <= 1 && ' 支持每行一个凭据；检测到多条时将依次导入。'}
        </Typography.Paragraph>
      </>}
      {!waiting && proxyField}
      {allowed && !waiting && (editing || oauthMode === 'import') && <Flex vertical gap={8} className="openai-login-fields">
        <Typography.Text strong>自动重登凭据（可选）</Typography.Text>
        <Typography.Text type="secondary">
          保存 ChatGPT 登录邮箱、密码与 TOTP 密钥到官方保险库；OAuth 授权被撤销时自动用独立持久浏览器重新登录。留空保留现有设置。
        </Typography.Text>
        <Form.Item name="login_email" label="ChatGPT 登录邮箱">
          <Input autoComplete="off" spellCheck={false} placeholder={editing ? '留空保留已保存的登录邮箱' : 'name@example.com'} />
        </Form.Item>
        <Form.Item name="login_password" label="ChatGPT 登录密码">
          <Input.Password autoComplete="new-password" visibilityToggle={false} spellCheck={false} placeholder={editing ? '留空保留已保存的登录密码' : 'ChatGPT 网页登录密码'} />
        </Form.Item>
        <Form.Item name="totp_secret" label="TOTP 密钥">
          <Input.Password autoComplete="new-password" visibilityToggle={false} spellCheck={false} placeholder={editing ? '留空保留已保存的 TOTP 密钥' : 'Base32 TOTP 密钥（32 位）'} />
        </Form.Item>
      </Flex>}
      {waiting && authSession}
      {failed && sessionError}
      {allowed && editing && !waiting && (
        <Button onClick={onStartOAuth} loading={oauthStarting} style={{ alignSelf: 'flex-start' }}>
          重新授权（一键登录）
        </Button>
      )}
      {!editing && oauthMode === 'login' && !waiting && proxies.length === 0 && (
        <Typography.Text type="secondary">未配置代理节点时将从服务器直连 OpenAI。</Typography.Text>
      )}
    </Flex>;
  }

  return <Flex vertical gap={8}>
    {!editing && <Form.Item label="接入方式">
      <Segmented block aria-label="OpenAI 接入方式" value={kind} onChange={onKindChange} options={[
        { value: 'oauth', label: 'ChatGPT 订阅' },
        { value: 'api_key', label: '项目 API Key' },
      ]} />
    </Form.Item>}
    {editing && <Form.Item label="接入方式">
      <Segmented block disabled value="api_key" options={[{ value: 'api_key', label: '项目 API Key' }]} />
    </Form.Item>}
    {gateWarning}
    <Form.Item name="name" label={editing ? '账户名称' : '账户名称（选填）'}
      rules={editing ? [{ required: true, whitespace: true, message: '请输入账户名称' }] : []}>
      <Input maxLength={60} autoComplete="off" disabled={!allowed && !canRename}
        placeholder={editing ? '例如：生产项目' : `留空默认 ${DEFAULT_OPENAI_API_KEY_NAME}（例如：生产项目）`} />
    </Form.Item>
    {allowed && proxyField}
    {allowed && editing && !rotating && <Flex align="center" gap={12}>
      <Typography.Text type="secondary">保留现有 API Key</Typography.Text>
      <Button size="small" onClick={() => setRotating(true)}>更换 API Key</Button>
    </Flex>}
    {allowed && (!editing || rotating) && <Form.Item name="api_key" label="项目 API Key" preserve={false} validateFirst
      rules={[{ required: true, whitespace: true, message: '请输入新的项目 API Key' }, validateKey]}>
      <Input.Password autoComplete="new-password" visibilityToggle={false} spellCheck={false} placeholder="输入项目 API Key" />
    </Form.Item>}
    {allowed && rotating && <Button type="link" size="small" style={{ alignSelf: 'flex-start', padding: 0 }}
      onClick={() => setRotating(false)}>取消更换，保留现有 API Key</Button>}
  </Flex>;
}
