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

export function officialAccountPayload(values, editing) {
  const name = String(values.name || '').trim();
  if (!name) throw new Error('请输入账户名称');
  const apiKey = String(values.api_key || '').trim();
  if (!editing && !apiKey) throw new Error('请输入 OpenAI 项目 API Key');
  return { name, ...(editing ? {} : { app: 'openai' }), ...(apiKey ? { api_key: apiKey } : {}) };
}

export function pickerApps(apps, query, includeLegacy) {
  const q = query.trim().toLowerCase();
  const visible = apps.filter((app) => (includeLegacy || q || !isLegacyRelay(app)) &&
    (!q || [app.name, app.short, app.id, app.region].some(v => String(v || '').toLowerCase().includes(q))));
  const rank = (app) => isOfficialOpenAI(app) ? 0 : app.id === 'sub2api' ? 1 : app.id === 'newapi' ? 2 : 3;
  return visible.sort((a, b) => rank(a) - rank(b));
}
