import React, { Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { Spin } from 'antd';
import { api } from './api';
import ErrorBoundary, { lazyWithRetry } from './ErrorBoundary';

const AuthView = lazyWithRetry(() => import('./AuthView'));
const ConsoleApp = lazyWithRetry(() => import('./App'));

const splash = <div className="shell ant-layout"><Spin fullscreen delay={150} /></div>;

export default function Root() {
  const [auth, setAuth] = useState({ loading: true, user: null, hasUsers: true, authConfig: null });
  const authRevision = useRef(0);

  const loadAuth = useCallback(async () => {
    const revision = ++authRevision.current;
    try {
      const res = await api('/api/auth/me', { cache: 'no-store' });
      if (revision !== authRevision.current) return;
      if (res.authenticated !== false && (!res.authenticated || !res.user)) {
        throw new Error('无效的会话响应');
      }
      setAuth({
        loading: false,
        user: res.user || null,
        hasUsers: Boolean(res.has_users),
        authConfig: res.auth_config || null,
      });
    } catch {
      if (revision === authRevision.current) setAuth((prev) => ({ ...prev, loading: false }));
    }
  }, []);

  useEffect(() => { loadAuth(); }, [loadAuth]);

  if (auth.loading) return splash;
  if (!auth.user) {
    return (
      <div className="shell ant-layout">
        <ErrorBoundary>
          <Suspense fallback={splash}>
            <AuthView
              open
              hasUsers={auth.hasUsers}
              authConfig={auth.authConfig}
              onAuth={(loggedInUser) => {
                setAuth((prev) => ({ ...prev, loading: false, user: loggedInUser, hasUsers: true }));
              }}
            />
          </Suspense>
        </ErrorBoundary>
      </div>
    );
  }
  return (
    <ErrorBoundary>
      <Suspense fallback={splash}>
        <ConsoleApp initialAuth={auth} />
      </Suspense>
    </ErrorBoundary>
  );
}
