// Small pure pagination helpers shared by incremental lists and node tests.

export const ACCOUNT_INCREMENT = 24;
export const HOSTING_CARD_INCREMENT = 24;

export function pageCount(total, pageSize) {
  const size = Math.max(1, Number(pageSize) || 1);
  const count = Math.max(0, Number(total) || 0);
  return Math.max(1, Math.ceil(count / size));
}

export function clampPage(page, total, pageSize) {
  const current = Math.max(1, Math.floor(Number(page) || 1));
  return Math.min(current, pageCount(total, pageSize));
}

export function pageSlice(items = [], page = 1, pageSize = 20) {
  const size = Math.max(1, Number(pageSize) || 1);
  const current = clampPage(page, items.length, size);
  const start = (current - 1) * size;
  return items.slice(start, start + size);
}

export function incrementalSlice(items = [], limit = ACCOUNT_INCREMENT) {
  const list = Array.isArray(items) ? items : [];
  const safeLimit = Math.max(0, Number(limit) || 0);
  const visible = list.slice(0, safeLimit);
  return { visible, remaining: Math.max(0, list.length - visible.length) };
}

export function growLimit(limit, step, total) {
  return Math.min(Math.max(0, Number(total) || 0), Math.max(0, Number(limit) || 0) + Math.max(1, Number(step) || 1));
}
