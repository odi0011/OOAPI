import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { preloadLazy } from '../frontend/src/lazyPreload.js';

test('preloadLazy reuses the loader and resolves successfully', async () => {
  const calls = [];
  const loader = async () => {
    calls.push('load');
    return { default: 'page' };
  };
  const first = preloadLazy(loader);
  const second = preloadLazy(loader);
  assert.equal(first, second, 'concurrent preloads share the same promise');
  assert.deepEqual(await first, { default: 'page' });
  await preloadLazy(loader);
  assert.equal(calls.length, 1, 'loader must not run twice for repeated intent');
});

test('preloadLazy swallows failures and does not retry automatically', async () => {
  let calls = 0;
  const loader = async () => {
    calls += 1;
    throw new Error('network down');
  };
  const first = await preloadLazy(loader);
  const second = await preloadLazy(loader);
  assert.equal(first, undefined);
  assert.equal(second, undefined);
  assert.equal(calls, 1);
  assert.equal(await preloadLazy(null), undefined);
});

test('nav items reuse lazy import loaders for hover/focus preloading', () => {
  const source = readFileSync(
    fileURLToPath(new URL('../frontend/src/App.jsx', import.meta.url)),
    'utf8',
  );
  assert.match(source, /const lazyImports = \{/);
  assert.match(source, /hosting: loadHostingModule/);
  assert.match(source, /const Hosting = lazyWithRetry\(lazyImports\.hosting\)/);
  assert.match(source, /community: \(\) => import\('\.\/CommunityPage'\)/);
  assert.match(source, /const CommunityPage = lazyWithRetry\(lazyImports\.community\)/);
  assert.match(source, /onMouseEnter=\{\(\) => preloadPage\(page\.key\)\}/);
  assert.match(source, /onFocus=\{\(\) => preloadPage\(page\.key\)\}/);
  assert.match(source, /preloadLazy\(loader\)/);
});

test('every navigation route has scoped hover/focus preload coverage', () => {
  const source = readFileSync(
    fileURLToPath(new URL('../frontend/src/App.jsx', import.meta.url)),
    'utf8',
  );
  assert.match(source, /start: \[lazyImports\.start, lazyImports\.blackHole\]/);
  assert.match(source, /accounts: \[lazyImports\.accountFilters, lazyImports\.inbox\]/);
  assert.match(source, /const loaders = Array\.isArray\(entry\) \? entry : \[entry\];/);
  assert.match(source, /for \(const loader of loaders\) preloadLazy\(loader\);/);
  assert.match(source, /preloadLazy\(lazyImports\.auth\)/);

  const pages = source.match(/const pages = \[([\s\S]*?)\];/)?.[1] || '';
  const adminPages = source.match(/const adminPages = \[([\s\S]*?)\];/)?.[1] || '';
  const navKeys = [...`${pages}\n${adminPages}`.matchAll(/key:\s*'([^']+)'/g)].map((match) => match[1]);
  const loaders = source.match(/const PAGE_LOADERS = \{([\s\S]*?)\n\};/)?.[1] || '';
  assert.ok(navKeys.length >= 14, 'expected all user and admin nav routes');
  for (const key of navKeys) {
    const entry = key.includes('-')
      ? new RegExp(`['"]${key}['"]\\s*:`)
      : new RegExp(`\\b${key}\\s*:`);
    assert.match(loaders, entry, `nav route ${key} must have a preload loader`);
  }

  // Modal/dialog chunks stay on demand so first-screen bandwidth is not wasted.
  for (const onDemand of ['accountDetail', 'connectionTest', 'accountEditor', 'quickGroup']) {
    assert.doesNotMatch(loaders, new RegExp(`lazyImports\\.${onDemand}`));
  }
});
