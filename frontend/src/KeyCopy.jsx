import { App } from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { CopyOutlined } from '@ant-design/icons';
import { useState } from 'react';
import { api } from './api';

async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(text); return; } catch { /* fallback */ }
  }
  let copied = false;
  const write = event => {
    if (!event.clipboardData) return;
    event.preventDefault();
    event.clipboardData.setData('text/plain', text);
    copied = true;
  };
  document.addEventListener('copy', write, true);
  try {
    if (!document.execCommand('copy') || !copied) throw new Error('复制失败，请检查浏览器剪贴板权限');
  } finally {
    document.removeEventListener('copy', write, true);
  }
}

export function KeyCopy({ item, address }) {
  const { message } = App.useApp();
  const [busy, setBusy] = useState(false);
  const label = address ? '复制网关地址' : '复制 API Key';
  if (item && !item.can_copy) return <Tooltip title="旧 API Key 未保存原文，无法复制">
    <code className="legacy-prefix">{item.key_prefix}</code>
  </Tooltip>;
  async function copy() {
    if (busy) return;
    setBusy(true);
    try {
      const value = address || (await api(`/api/my/keys/${item.id}/copy`, {method:'POST',cache:'no-store'}))?.value;
      if (!value) throw new Error('暂时无法复制');
      await copyText(value);
      message.success(address ? '网关地址已复制' : 'API Key 已复制');
    } catch (err) { message.error(err.message); }
    finally { setBusy(false); }
  }
  return <Tooltip title={label}><button className="key-copy" type="button" disabled={busy}
    aria-label={address ? label : label + ' ' + item.name} onClick={copy}>
    <code>{address || item.key_prefix}</code><CopyOutlined aria-hidden />
  </button></Tooltip>;
}
