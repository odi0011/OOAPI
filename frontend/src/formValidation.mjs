// Shared client-side validation helpers kept pure so node tests can cover them.
// Messages follow the backend constraints (Chinese, same numeric bounds).

export const EMAIL_RE = /^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i;
export const USERNAME_RE = /^[A-Za-z0-9_.-]{3,32}$/;

export function isBlank(value) {
  return value === undefined || value === null || (typeof value === 'string' && value.trim() === '');
}

export function integerRangeError(value, label, min, max, { allowEmpty = true } = {}) {
  if (isBlank(value)) return allowEmpty ? '' : `请输入${label}`;
  const number = Number(value);
  if (!Number.isFinite(number) || !Number.isInteger(number)) return `${label}必须是整数`;
  if (number < min || number > max) return `${label}需在 ${min}–${max} 之间`;
  return '';
}

export function positiveIntegerError(value, label, max = Number.MAX_SAFE_INTEGER) {
  return integerRangeError(value, label, 1, max, { allowEmpty: false });
}

export function nonNegativeIntegerError(value, label) {
  if (isBlank(value)) return `请输入${label}`;
  const number = Number(value);
  if (!Number.isFinite(number) || !Number.isInteger(number) || number < 0) return `${label}必须是非负整数`;
  return '';
}

export function numberRangeError(value, label, min, max, { integer = false, allowEmpty = true } = {}) {
  if (isBlank(value)) return allowEmpty ? '' : `请输入${label}`;
  const number = Number(value);
  if (!Number.isFinite(number)) return `${label}必须是有限数字`;
  if (integer && !Number.isInteger(number)) return `${label}必须是整数`;
  if (number < min || number > max) return `${label}应在 ${min}–${max} 之间`;
  return '';
}

export function emailError(value, { required = true } = {}) {
  const text = String(value ?? '').trim();
  if (!text) return required ? '请输入邮箱地址' : '';
  if (text.length > 200 || !EMAIL_RE.test(text)) return '请输入有效的邮箱地址';
  return '';
}

export function usernameError(value) {
  const text = String(value ?? '').trim();
  if (!text) return '请输入用户名';
  if (!USERNAME_RE.test(text)) return '需为 3–32 位字母、数字或 _ . -';
  return '';
}

export function keyQuotaError(value) {
  if (isBlank(value)) return '';
  const number = Number(value);
  if (!Number.isFinite(number)) return 'OD币额度上限必须是数字';
  if (number < 0 || number > 1_000_000_000) return 'OD币额度上限需在 0–1000000000 之间';
  if (number > 0 && number < 0.000001) return 'OD币额度上限至少为 0.000001 OD币';
  return '';
}

export function odLimitError(value, label = '限额') {
  if (isBlank(value)) return '';
  const number = Number(value);
  if (!Number.isFinite(number)) return `${label}必须是数字`;
  if (number < 0 || number > 1_000_000_000) return `${label}需在 0–1000000000 之间`;
  if (number > 0 && number < 0.000001) return `${label}至少为 0.000001 OD币`;
  return '';
}

export function rpmLimitError(value) {
  if (isBlank(value)) return '';
  const number = Number(value);
  if (!Number.isFinite(number) || !Number.isInteger(number)) return '每分钟请求限制 RPM 必须是整数';
  if (number < 0 || number > 100_000) return '每分钟请求限制 RPM 需在 0–100000 之间';
  return '';
}

export function hostingPercentError(value) {
  if (isBlank(value)) return '请输入共享比例';
  const number = Number(value);
  if (!Number.isFinite(number)) return '共享比例必须是数字';
  if (number < 0 || number > 100) return '共享比例需在 0–100 之间';
  return '';
}

export function hostingDailyLimitError(value, label) {
  return integerRangeError(value, label, 0, 1e15, { allowEmpty: true });
}

export function hostingLimitsError(limits = {}, { canScale = true } = {}) {
  const percentError = hostingPercentError(limits.percent);
  if (percentError) return percentError;
  if (!canScale && Number(limits.percent) > 0 && Number(limits.percent) < 100) {
    return '暂无可计算额度基数，共享比例只能为 0 或 100';
  }
  for (const [key, label] of [['calls', '调用次数上限'], ['tokens', 'Token 数上限'], ['images', '生图次数上限']]) {
    const error = hostingDailyLimitError(limits[key], label);
    if (error) return error;
  }
  return '';
}

export function redeemAmountError(value) {
  if (isBlank(value)) return '请输入单次面额';
  const number = Number(value);
  if (!Number.isFinite(number)) return '兑换面额必须是数字';
  if (number < 0.000001 || number > 10_000_000) return '兑换面额应在 0.000001–10000000 OD币之间';
  return '';
}

export function redeemCountError(value) {
  return integerRangeError(value, '生成张数', 1, 100, { allowEmpty: false });
}

export function redeemMaxUsesError(value) {
  return integerRangeError(value, '每码最大使用次数', 1, 100_000, { allowEmpty: false });
}

export function redeemCustomCodeError(value, count = 1) {
  const code = String(value ?? '').trim();
  if (!code) return '';
  if (!/^[A-Za-z0-9_-]{12,48}$/.test(code)) return '自定义兑换码需为 12–48 位字母、数字、横线或下划线';
  if (Number(count) > 1) return '自定义兑换码时生成数量必须为 1';
  return '';
}

export function redeemPrefixError(value) {
  const prefix = String(value ?? '').trim();
  if (!prefix) return '';
  if (!/^[A-Za-z0-9]{1,8}$/.test(prefix)) return '自定义前缀仅支持 1–8 位字母或数字';
  return '';
}

export function dateTimeError(value, label = '时间') {
  const text = String(value ?? '').trim();
  if (!text) return '';
  const match = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(text);
  if (!match) return `${label}格式应为 YYYY-MM-DD HH:MM:SS`;
  const [, y, mo, d, h, mi, s] = match.map(Number);
  const date = new Date(Date.UTC(y, mo - 1, d, h, mi, s));
  if (
    date.getUTCFullYear() !== y || date.getUTCMonth() !== mo - 1 || date.getUTCDate() !== d
    || date.getUTCHours() !== h || date.getUTCMinutes() !== mi || date.getUTCSeconds() !== s
  ) {
    return `${label}不是有效的日期时间`;
  }
  return '';
}

export function riskValueError(value, label, min, max, { integer = false } = {}) {
  return numberRangeError(value, label, min, max, { integer, allowEmpty: true });
}

export function balanceDeltaError(value) {
  if (isBlank(value)) return '请输入调账金额';
  const number = Number(value);
  if (!Number.isFinite(number)) return '调账金额必须是数字';
  const abs = Math.abs(number);
  if (abs < 0.00000001 || abs > 1_000_000_000) return '变动金额绝对值应在 0.00000001–1000000000 之间';
  return '';
}
