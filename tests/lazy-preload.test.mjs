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
