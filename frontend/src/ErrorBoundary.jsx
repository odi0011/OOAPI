import React, { Component, lazy, Suspense } from 'react';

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

// Keep the antd error UI out of the initial entry graph; it is only fetched
// when an error boundary actually trips (or on rare stale-chunk fallback).
const ErrorFallback = lazyWithRetry(() => import('./ErrorFallback'));

function PlainErrorFallback({ stale, modal, onReset, onReload, onClose }) {
  const style = modal
    ? { position: 'fixed', inset: 0, zIndex: 1000, display: 'grid', placeItems: 'center', background: 'rgba(15, 23, 42, 0.45)' }
    : { padding: 24 };
  return (
    <div role="alert" style={style}>
      <div style={{ background: '#fff', borderRadius: 14, padding: 24, maxWidth: 420 }}>
        <strong>{stale ? '页面资源已更新' : '界面渲染异常'}</strong>
        <p>{stale ? '系统刚刚发布了新版本，请刷新页面后重试。' : '界面渲染出现异常，可尝试重试或刷新页面。'}</p>
        <button type="button" onClick={onReload}>刷新页面</button>
        {onClose && <button type="button" onClick={onClose}>关闭弹窗</button>}
        {!stale && <button type="button" onClick={onReset}>重试</button>}
      </div>
    </div>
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
    if (Object.prototype.hasOwnProperty.call(this.props, 'fallback')) return this.props.fallback;
    const props = {
      stale: isChunkLoadError(error),
      modal: Boolean(this.props.modal),
      onReset: this.reset,
      onReload: () => window.location.reload(),
      onClose: this.props.onReset ? this.reset : null,
    };
    return (
      <Suspense fallback={<PlainErrorFallback {...props} />}>
        <ErrorFallback {...props} />
      </Suspense>
    );
  }
}
