import React, { Component, lazy } from 'react';
import { Button, Modal, Result } from 'antd';

const CHUNK_RELOAD_KEY = 'odai_chunk_reload_at';

function isChunkLoadError(error) {
  const msg = String(error?.message || error || '');
  return (
    error?.name === 'ChunkLoadError' ||
    /Failed to fetch dynamically imported module|Importing a module script failed|Loading chunk .* failed|error loading dynamically imported module/i.test(msg)
  );
}

function reloadOnceForStaleChunk() {
  try {
    const last = Number(sessionStorage.getItem(CHUNK_RELOAD_KEY) || 0);
    if (Date.now() - last > 15000) {
      sessionStorage.setItem(CHUNK_RELOAD_KEY, String(Date.now()));
      window.location.reload();
      return true;
    }
  } catch {
    /* ignore storage errors */
  }
  return false;
}

if (typeof window !== 'undefined') {
  window.addEventListener('vite:preloadError', (event) => {
    event.preventDefault();
    reloadOnceForStaleChunk();
  });
}

export function lazyWithRetry(loader) {
  return lazy(() =>
    loader().catch((error) => {
      if (isChunkLoadError(error) && reloadOnceForStaleChunk()) {
        return new Promise(() => {});
      }
      throw error;
    })
  );
}

export default class ErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error) {
    if (isChunkLoadError(error)) {
      reloadOnceForStaleChunk();
    }
  }

  reset = () => {
    this.setState({ error: null });
    this.props.onReset?.();
  };

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    const stale = isChunkLoadError(error);
    const title = stale ? '页面资源已更新' : '界面渲染异常';
    const subTitle = stale
      ? '系统刚刚发布了新版本，请刷新页面后重试。'
      : '界面渲染出现异常，可尝试重试或刷新页面。';
    const actions = [
      !stale && <Button key="retry" type="primary" onClick={this.reset}>重试</Button>,
      <Button key="reload" type={stale ? 'primary' : 'default'} onClick={() => window.location.reload()}>刷新页面</Button>,
      this.props.onReset && <Button key="close" onClick={this.reset}>关闭弹窗</Button>,
    ].filter(Boolean);

    if (this.props.modal) {
      return (
        <Modal open centered footer={null} onCancel={this.reset} width={440}>
          <Result status={stale ? 'info' : 'error'} title={title} subTitle={subTitle} extra={actions} />
        </Modal>
      );
    }
    return <Result status={stale ? 'info' : 'error'} title={title} subTitle={subTitle} extra={actions} />;
  }
}
