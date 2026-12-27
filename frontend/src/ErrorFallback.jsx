import React from 'react';
import { Button, Modal, Result } from 'antd';

export default function ErrorFallback({ stale, modal, onReset, onReload, onClose }) {
  const title = stale ? '页面资源已更新' : '界面渲染异常';
  const subTitle = stale
    ? '系统刚刚发布了新版本，请刷新页面后重试。'
    : '界面渲染出现异常，可尝试重试或刷新页面。';
  const actions = [
    !stale && <Button key="retry" type="primary" onClick={onReset}>重试</Button>,
    <Button key="reload" type={stale ? 'primary' : 'default'} onClick={onReload}>刷新页面</Button>,
    onClose && <Button key="close" onClick={onClose}>关闭弹窗</Button>,
  ].filter(Boolean);

  if (modal) {
    return (
      <Modal open centered footer={null} onCancel={onReset} width={440}>
        <Result status={stale ? 'info' : 'error'} title={title} subTitle={subTitle} extra={actions} />
      </Modal>
    );
  }
  return <Result status={stale ? 'info' : 'error'} title={title} subTitle={subTitle} extra={actions} />;
}
