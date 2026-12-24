let onUnauthorized = null;

export function setUnauthorizedHandler(handler) {
  onUnauthorized = handler;
}

function errorMessage(body, status) {
  const detail = body?.detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg).filter(Boolean).join('；');
  return (typeof detail === 'string' ? detail : detail?.message) || `请求失败（${status}）`;
}

async function request(path, { body, ...options } = {}) {
  let response;
  try {
    const headers = new Headers(options.headers);
    if (body !== undefined) headers.set('Content-Type', 'application/json');
    response = await fetch(path, {
      ...options, headers,
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new Error('连接服务器失败，请检查网络后重试');
  }
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const err = new Error(errorMessage(data, response.status));
    err.status = response.status;
    err.field = data?.detail?.field;
    err.sessionExpired = response.status === 401 &&
      response.headers.get('X-ODAI-Session') === 'invalid' && path !== '/api/auth/me';
    if (err.sessionExpired) onUnauthorized?.();
    throw err;
  }
  return response;
}

export async function api(path, options) {
  const response = await request(path, options);
  if (response.status === 204) return null;
  return response.json().catch(() => { throw new Error('服务器返回的数据格式有误，请重试'); });
}

// Both panel streams send one JSON payload per SSE data line. Keep partial UTF-8
// and unfinished lines until the next read, including a final line without LF.
export async function consumeSSE(path, body, onEvent) {
  const response = await request(path, { method: 'POST', body });
  if (!response.body) throw new Error('没有收到响应');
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
