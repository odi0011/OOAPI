import assert from 'node:assert/strict';
import test from 'node:test';
import {
  api,
  classifyFetchError,
  consumeSSE,
  errorMessage,
  setUnauthorizedHandler,
} from '../frontend/src/api.js';

function abortError() {
  return Object.assign(new Error('aborted'), { name: 'AbortError' });
}

const stall = (_path, { signal }) => new Promise((_resolve, reject) => {
  const fail = () => reject(signal.reason || abortError());
  if (signal.aborted) fail();
  else signal.addEventListener('abort', fail, { once: true });
});

test('errorMessage handles array details, strings, messages and fallback', () => {
  assert.equal(errorMessage({ detail: [{ msg: '字段必填' }, { msg: '格式错误' }] }, 422), '字段必填；格式错误');
  assert.equal(errorMessage({ detail: '会话已过期' }, 401), '会话已过期');
  assert.equal(errorMessage({ detail: { message: '无权访问' } }, 403), '无权访问');
  assert.equal(errorMessage({ detail: [] }, 400), '请求失败（400）');
  assert.equal(errorMessage(null, 502), '请求失败（502）');
});

test('errorMessage prefers the additive error envelope message/code', () => {
  assert.equal(errorMessage({
    detail: '旧 detail',
    code: 'forbidden',
    message: '无权执行此操作',
    request_id: 'req_123',
  }, 403), '无权执行此操作');
  assert.equal(errorMessage({ detail: { message: '旧对象' }, message: '新消息' }, 400), '新消息');
  assert.equal(errorMessage({ code: 'rate_limited' }, 429), '操作过于频繁，请稍后重试');
  assert.equal(errorMessage({ code: 'not_found', detail: '' }, 404), '请求的资源不存在');
  assert.equal(errorMessage({ code: 'unknown_code' }, 418), '请求失败（418）');
});

test('errorMessage localizes exposed English validation and not-found text', () => {
  assert.equal(errorMessage({ detail: [{ msg: 'Field required' }] }, 422), '该字段必填');
  assert.equal(errorMessage({ message: 'Input should be a valid integer' }, 422), '请输入有效的整数');
  assert.equal(errorMessage({ detail: { message: "String should have at most 12 characters" } }, 422), '最多 12 个字符');
  assert.equal(errorMessage({ detail: 'Invalid JSON' }, 422), 'JSON 格式无效');
  assert.equal(errorMessage({ detail: 'Not Found' }, 404), '请求的资源不存在');
  assert.equal(errorMessage({ detail: 'Input should be a valid string' }, 422), '请输入有效的文本');
});

test('classifyFetchError separates timeout, offline, http and network', () => {
  assert.equal(classifyFetchError(new TypeError('fetch failed'), { timedOut: true, online: true }), 'timeout');
  assert.equal(classifyFetchError(new TypeError('fetch failed'), { online: false }), 'offline');
  assert.equal(classifyFetchError(Object.assign(new Error('bad'), { status: 500 }), { online: true }), 'http');
  assert.equal(classifyFetchError(new TypeError('fetch failed'), { online: true }), 'network');
  assert.equal(classifyFetchError(Object.assign(new Error('offline'), { code: 'offline' })), 'offline');
  assert.equal(classifyFetchError(Object.assign(new Error('timeout'), { code: 'timeout' })), 'timeout');
});

test('api applies timeout, aborts the fetch signal and sets timeout error code/message', async (t) => {
  let receivedSignal = null;
  t.mock.method(globalThis, 'fetch', (path, options) => {
    receivedSignal = options.signal;
    assert.equal('timeout' in options, false, 'timeout option must not be forwarded to fetch');
    return stall(path, options);
  });
  const caller = new AbortController();
  await assert.rejects(api('/slow', { timeout: 15, signal: caller.signal }), (error) => {
    assert.equal(error.code, 'timeout');
    assert.equal(error.message, '请求超时，请稍后重试');
    return true;
  });
  assert.equal(receivedSignal.aborted, true);
  assert.equal(caller.signal.aborted, false, 'request timeout must not abort the caller signal');
});

test('timeout and caller signal are merged; caller cancellation is preserved', async (t) => {
  let receivedSignal = null;
  t.mock.method(globalThis, 'fetch', (path, options) => {
    receivedSignal = options.signal;
    return stall(path, options);
  });
  const caller = new AbortController();
  const pending = api('/cancel', { timeout: 500, signal: caller.signal });
  caller.abort();
  await assert.rejects(pending, (error) => {
    assert.equal(error.name, 'AbortError');
    assert.notEqual(error.code, 'timeout');
    return true;
  });
  assert.equal(receivedSignal.aborted, true);
});

test('zero or negative timeout disables the request timeout', async (t) => {
  const delays = [];
  const realSetTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => {
    delays.push(ms);
    return realSetTimeout(fn, 5);
  });
  t.mock.method(globalThis, 'fetch', stall);
  for (const timeout of [0, -1]) {
    const caller = new AbortController();
    const pending = api('/no-timeout', { timeout, signal: caller.signal });
    assert.deepEqual(delays, [], `timeout=${timeout} must not schedule a request timer`);
    caller.abort();
    await assert.rejects(pending, { name: 'AbortError' });
  }
});

test('api classifies offline and network failures', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => { throw new TypeError('fetch failed'); });
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  Object.defineProperty(globalThis, 'navigator', { value: { onLine: false }, configurable: true });
  try {
    await assert.rejects(api('/offline'), (error) => {
      assert.equal(error.code, 'offline');
      assert.equal(error.message, '当前离线，请检查网络后重试');
      return true;
    });
  } finally {
    if (descriptor) Object.defineProperty(globalThis, 'navigator', descriptor);
    else delete globalThis.navigator;
  }

  await assert.rejects(api('/network'), (error) => {
    assert.equal(error.code, 'network');
    assert.equal(error.message, '连接服务器失败，请检查网络后重试');
    return true;
  });
});

test('http errors retain status, field, sessionExpired and unauthorized handler semantics', async (t) => {
  let unauthorized = 0;
  setUnauthorizedHandler(() => { unauthorized += 1; });
  t.mock.method(globalThis, 'fetch', async () => ({
    ok: false,
    status: 401,
    headers: { get: (name) => (name === 'X-ODAI-Session' ? 'invalid' : null) },
    json: async () => ({ detail: { message: '登录已失效', field: 'token' } }),
  }));
  try {
    await assert.rejects(api('/api/keys'), (error) => {
      assert.equal(error.code, 'http');
      assert.equal(error.message, '登录已失效');
      assert.equal(error.status, 401);
      assert.equal(error.field, 'token');
      assert.equal(error.sessionExpired, true);
      return true;
    });
    assert.equal(unauthorized, 1);
  } finally {
    setUnauthorizedHandler(null);
  }
});

test('http errors retain additive envelope code/message/request id metadata', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => ({
    ok: false,
    status: 403,
    headers: { get: () => null },
    json: async () => ({
      detail: '旧文案',
      code: 'forbidden',
      message: '无权执行此操作',
      request_id: 'req_abc123',
    }),
  }));
  await assert.rejects(api('/api/keys'), (error) => {
    assert.equal(error.code, 'http');
    assert.equal(error.errorCode, 'forbidden');
    assert.equal(error.message, '无权执行此操作');
    assert.equal(error.requestId, 'req_abc123');
    assert.equal(error.status, 403);
    return true;
  });
});

test('consumeSSE keeps connection error classification without a total timeout', async (t) => {
  const delays = [];
  const realSetTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => {
    delays.push(ms);
    return realSetTimeout(fn, 5);
  });
  let failFetch;
  const fetchMock = t.mock.method(globalThis, 'fetch', () => new Promise((_resolve, reject) => {
    failFetch = () => reject(new TypeError('fetch failed'));
  }));
  const pending = consumeSSE('/api/stream', {}, () => {});
  assert.equal(fetchMock.mock.callCount(), 1);
  assert.deepEqual(delays, [], 'SSE connection must not schedule a total timeout');
  failFetch();
  await assert.rejects(pending, (error) => {
    assert.equal(error.code, 'network');
    assert.equal(error.message, '连接服务器失败，请检查网络后重试');
    return true;
  });
});
