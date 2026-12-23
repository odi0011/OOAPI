// UI policy only; the backend separately enforces both authorization and transport.
export const OPENAI_API_BASE = 'https://api.openai.com/v1';
export const isOfficialOpenAI = (app) => app?.id === 'openai';
const standardRelayIds = new Set(['sub2api', 'newapi']);
export const isLegacyRelay = (app) =>
  app?.login_mode === 'relay' && !isOfficialOpenAI(app) && !standardRelayIds.has(app.id);

export function canEnterOpenAIKey(app, browser) {
  return isOfficialOpenAI(app) && app.credential_entry_enabled === true &&
    browser?.location?.protocol === 'https:' && browser?.isSecureContext === true;
}

export const canEnterOpenAISubscription = canEnterOpenAIKey;

const trimmed = (value) => String(value ?? '').trim();

export const DEFAULT_OPENAI_OAUTH_NAME = 'ChatGPT';
export const DEFAULT_OPENAI_API_KEY_NAME = 'OpenAI API';

export function officialAccountPayload(values, editing, options = {}) {
  const kind = options.kind || 'api_key';
  const name = trimmed(values.name) ||
    (editing ? '' : (kind === 'oauth' ? DEFAULT_OPENAI_OAUTH_NAME : DEFAULT_OPENAI_API_KEY_NAME));
  if (!name) throw new Error('请输入账户名称');
  const dots = typeof values.dots_enabled === 'boolean' ? { dots_enabled: values.dots_enabled } : {};
  if (kind === 'oauth') {
    const body = { name, ...(editing ? {} : { app: 'openai' }), ...dots };
    const credential = trimmed(values.credential);
    if (credential) body.credential = credential;
    if (!editing && !credential) throw new Error('请粘贴订阅凭据');
    const loginEmail = trimmed(values.login_email);
    if (loginEmail) body.login_email = loginEmail;
    if (typeof values.login_password === 'string' && values.login_password) {
      body.login_password = values.login_password;
    }
    const totp = trimmed(values.totp_secret);
    if (totp) body.totp_secret = totp;
    const proxyId = trimmed(values.proxy_id);
    const previousProxy = trimmed(options.account?.profile?.proxy_id);
    if (!editing) {
      if (proxyId) body.proxy_id = proxyId;
    } else if (proxyId !== previousProxy) {
      body.proxy_id = proxyId;
    }
    return body;
  }
  const apiKey = trimmed(values.api_key);
  if (!editing && !apiKey) throw new Error('请输入 OpenAI 项目 API Key');
  const proxyId = trimmed(values.proxy_id);
  const changed = editing ? proxyId !== trimmed(options.account?.profile?.proxy_id) : Boolean(proxyId);
  const proxy = values.proxy_id !== undefined && changed ? {proxy_id: proxyId} : {};
  return { name, ...(editing ? {} : { app: 'openai' }), ...proxy, ...(apiKey ? { api_key: apiKey } : {}) };
}

export function pickerApps(apps, query, includeLegacy) {
  const q = query.trim().toLowerCase();
  const visible = apps.filter((app) => (includeLegacy || q || !isLegacyRelay(app)) &&
    (!q || [app.name, app.short, app.id, app.region].some(v => String(v || '').toLowerCase().includes(q))));
  const rank = (app) => isOfficialOpenAI(app) ? 0 : app.id === 'sub2api' ? 1 : app.id === 'newapi' ? 2 : 3;
  return visible.sort((a, b) => rank(a) - rank(b));
}
