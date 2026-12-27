// Module-level preload cache for Vite dynamic imports.  The same loader
// function passed to lazyWithRetry() is reused here so the browser fetches the
// chunk once; failures are swallowed and never retried automatically.
const preloaded = new WeakMap();

export function preloadLazy(loader) {
  if (typeof loader !== 'function') return Promise.resolve();
  const existing = preloaded.get(loader);
  if (existing) return existing;
  const pending = Promise.resolve()
    .then(() => loader())
    .catch(() => undefined);
  preloaded.set(loader, pending);
  return pending;
}
