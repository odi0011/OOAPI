let onUnauthorized = null;

const DEFAULT_REQUEST_TIMEOUT = 60000;
const ERROR_MESSAGES = {
  timeout: '请求超时，请稍后重试',
  offline: '当前离线，请检查网络后重试',
  network: '连接服务器失败，请检查网络后重试',
};
const ERROR_CODES = new Set(['timeout', 'offline', 'network', 'http']);
// Mirrors app/api_errors.py STATUS_MESSAGES so the new additive envelope
// (code/message) has a readable Chinese fallback even if message is absent.
const ERROR_CODE_MESSAGES = {
  invalid_request: '请求参数无效',
  unauthorized: '请先登录',
  payment_required: '需要完成支付或充值',
  forbidden: '无权执行此操作',
  not_found: '请求的资源不存在',
  method_not_allowed: '请求方法不允许',
  not_acceptable: '无法接受请求的响应格式',
  timeout: '请求超时，请稍后重试',
  conflict: '资源状态冲突，请刷新后重试',
  gone: '请求的资源已不存在',
  payload_too_large: '请求内容过大',
  unsupported_media_type: '不支持的媒体类型',
  validation_error: '请求参数无效',
  rate_limited: '操作过于频繁，请稍后重试',
  internal_error: '服务器内部错误，请稍后重试',
  not_implemented: '功能尚未实现',
  bad_gateway: '服务响应异常，请稍后重试',
  service_unavailable: '服务暂不可用，请稍后重试',
  gateway_timeout: '请求超时，请稍后重试',
};

function displayText(value) {
  return typeof value === 'string' && value.trim() ? value.trim() : '';
}

const ENGLISH_MESSAGE_PATTERNS = [
  [/^Field required$/i, () => '该字段必填'],
  [/^Input should be a valid string$/i, () => '请输入有效的文本'],
  [/^Input should be a valid integer(?:, unable to parse string as an integer)?$/i, () => '请输入有效的整数'],
  [/^Input should be a valid number(?:, unable to parse string as a number)?$/i, () => '请输入有效的数字'],
  [/^Input should be a valid boolean(?:, unable to parse string as a boolean)?$/i, () => '请输入有效的布尔值'],
  [/^Input should be a valid (?:dictionary|object)(?: to extract fields from)?$/i, () => '请输入有效的对象'],
  [/^Input should be a valid list$/i, () => '请输入有效的列表'],
  [/^Input should be a valid email address$/i, () => '请输入有效的邮箱地址'],
  [/^String should have at least (\d+) characters?$/i, (count) => `至少需要 ${count} 个字符`],
  [/^String should have at most (\d+) characters?$/i, (count) => `最多 ${count} 个字符`],
  [/^String should match pattern .+$/i, () => '格式不正确'],
  [/^String is too short$/i, () => '内容过短'],
  [/^String is too long$/i, () => '内容过长'],
  [/^Invalid JSON$/i, () => 'JSON 格式无效'],
  [/^JSON decode error$/i, () => 'JSON 格式无效'],
  [/^Input should be greater than or equal to (-?\d+(?:\.\d+)?)$/i, (limit) => `不能小于 ${limit}`],
  [/^Input should be greater than (-?\d+(?:\.\d+)?)$/i, (limit) => `需大于 ${limit}`],
  [/^Input should be less than or equal to (-?\d+(?:\.\d+)?)$/i, (limit) => `不能大于 ${limit}`],
  [/^Input should be less than (-?\d+(?:\.\d+)?)$/i, (limit) => `需小于 ${limit}`],
  [/^Input should be one of .+$/i, () => '取值不在允许范围'],
  [/^Invalid value$/i, () => '输入无效'],
  [/^Not Found$/i, () => '请求的资源不存在'],
];

export function localizeErrorMessage(text) {
  const value = displayText(text);
  if (!value) return '';
  for (const [pattern, translate] of ENGLISH_MESSAGE_PATTERNS) {
    const match = pattern.exec(value);
    if (match) return translate(match[1] || '');
  }
  return value;
}

export function setUnauthorizedHandler(handler) {
  onUnauthorized = handler;
}

export function errorMessage(body, status) {
  // New additive envelope fields first: top-level message is directly displayable.
  const message = localizeErrorMessage(body?.message);
  if (message) return message;
  const detail = body?.detail;
  if (Array.isArray(detail)) {
    const joined = detail.map((item) => localizeErrorMessage(item?.msg)).filter(Boolean).join('；');
    if (joined) return joined;
  } else if (typeof detail === 'string') {
    if (detail.trim()) return localizeErrorMessage(detail);
  } else if (localizeErrorMessage(detail?.message)) {
    return localizeErrorMessage(detail.message);
  }
  const codeMessage = ERROR_CODE_MESSAGES[body?.code];
  if (codeMessage) return codeMessage;
  return `请求失败（${status}）`;
}

function currentOnline() {
  return !(typeof navigator !== 'undefined' && navigator.onLine === false);
}

export function classifyFetchError(error, options = {}) {
  const opts = options && typeof options === 'object' ? options : {};
  const explicitCode = ERROR_CODES.has(error?.code) ? error.code : null;
  if (explicitCode === 'timeout') return 'timeout';
  if (opts.timedOut === true || opts.timeout === true || opts.didTimeout === true
    || error?.name === 'TimeoutError') return 'timeout';
  if (explicitCode === 'offline') return 'offline';
  const online = Object.prototype.hasOwnProperty.call(opts, 'online')
    ? opts.online
    : (opts.isOnline !== undefined ? opts.isOnline
      : (error?.online !== undefined ? error.online : currentOnline()));
  if (online === false) return 'offline';
  if (explicitCode === 'http' || opts.status != null || error?.status != null) return 'http';
  return 'network';
}

function createFetchError(code, cause) {
  const err = new Error(ERROR_MESSAGES[code] || ERROR_MESSAGES.network);
  err.code = ERROR_MESSAGES[code] ? code : 'network';
  if (cause !== undefined) err.cause = cause;
  return err;
}

function abortError(reason) {
  if (reason instanceof Error) return reason;
  const err = new Error('请求已取消');
  err.name = 'AbortError';
  if (reason !== undefined) err.cause = reason;
  return err;
}

async function request(path, options = {}, parseResponse) {
  const { body, timeout, signal: callerSignal, ...fetchOptions } = options;
  const headers = new Headers(fetchOptions.headers);
  if (body !== undefined) headers.set('Content-Type', 'application/json');

  const controller = new AbortController();
  let timedOut = false;
  let timer;
  let abortListener;
  const timeoutMs = timeout === undefined ? DEFAULT_REQUEST_TIMEOUT : Number(timeout);
  const onCallerAbort = () => controller.abort(callerSignal?.reason);
  if (callerSignal) {
    if (callerSignal.aborted) controller.abort(callerSignal.reason);
    else {
      abortListener = onCallerAbort;
      callerSignal.addEventListener('abort', abortListener, { once: true });
    }
  }
  if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
  }
  const cleanup = () => {
    if (timer !== undefined) clearTimeout(timer);
    if (callerSignal && abortListener) callerSignal.removeEventListener('abort', abortListener);
  };

  try {
    if (callerSignal?.aborted) throw abortError(callerSignal.reason);
    let response;
    try {
      response = await fetch(path, {
        ...fetchOptions,
        headers,
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        signal: controller.signal,
      });
    } catch (error) {
      if (callerSignal?.aborted) throw error;
      if (timedOut) throw createFetchError('timeout', error);
      if (error?.name === 'AbortError') throw error;
      const code = classifyFetchError(error, { timedOut: false, online: currentOnline() });
      throw createFetchError(code, error);
    }
    if (!response.ok) {
      let data = null;
      try {
        data = await response.json();
      } catch (error) {
        if (callerSignal?.aborted) throw error;
        if (timedOut) throw createFetchError('timeout', error);
      }
      const err = new Error(errorMessage(data, response.status));
      err.code = 'http';
      err.status = response.status;
      err.errorCode = data?.code;
      err.requestId = data?.request_id;
      err.field = data?.detail?.field;
      err.sessionExpired = response.status === 401 &&
        response.headers.get('X-ODAI-Session') === 'invalid' && path !== '/api/auth/me';
      if (err.sessionExpired) onUnauthorized?.();
      throw err;
    }
    if (!parseResponse) return response;
    try {
      return await parseResponse(response);
    } catch (error) {
      if (callerSignal?.aborted) throw error;
      if (timedOut) throw createFetchError('timeout', error);
      if (error?.name === 'AbortError') throw error;
      throw error;
    }
  } finally {
    cleanup();
  }
}

export async function api(path, options) {
  return request(path, options, async (response) => {
    if (response.status === 204) return null;
    try {
      return await response.json();
    } catch (error) {
      if (error?.name === 'AbortError') throw error;
      throw new Error('服务器返回的数据格式有误，请重试');
    }
  });
}

// Both panel streams send one JSON payload per SSE data line. Keep partial UTF-8
// and unfinished lines until the next read, including a final line without LF.
export async function consumeSSE(path, body, onEvent) {
  // Long-lived stream: disable the request timeout, but reuse the same fetch
  // error classification for the connection/handshake phase.
  const response = await request(path, { method: 'POST', body, timeout: 0 });
  if (!response.body) {
    const err = new Error('没有收到响应');
    err.code = 'network';
    throw err;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let result;
  try {
    while (true) {
      const { value, done } = await reader.read();
      const lines = (buffer + decoder.decode(value, { stream: !done })).split(/\r?\n/);
      buffer = done ? '' : lines.pop();
      for (const line of lines) {
        if (!line.startsWith('data:')) continue;
        const event = JSON.parse(line.slice(5));
        if (event.type === 'error') throw Object.assign(new Error(event.message || '执行失败'), { result: event });
        if (event.type === 'done') result = event;
        else onEvent(event);
      }
      if (done) break;
    }
  } finally {
    reader.releaseLock();
  }
  if (!result) throw new Error('连接中断，未收到最终结果');
  return result;
}
