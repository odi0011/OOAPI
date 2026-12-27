import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join, relative } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../frontend/src', import.meta.url));

function sourceFiles(dir) {
  const files = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) files.push(...sourceFiles(full));
    else if (/\.(?:js|jsx|ts|tsx)$/.test(entry.name) && !/\.test\./.test(entry.name)) files.push(full);
  }
  return files;
}

const BANNED_TERMS = [
  ['账号', '统一使用「账户」'],
  ['帐号', '统一使用「账户」'],
  ['词元', '统一使用「Token」'],
  ['代管', '统一使用「托管」'],
  ['OD 币', '统一写作「OD币」'],
  ['API 密钥', '统一使用「API Key」'],
  ['多key调度', '统一使用「多 API Key 调度」'],
];

test('frontend source uses the unified terminology set', () => {
  const violations = [];
  for (const file of sourceFiles(root)) {
    const text = readFileSync(file, 'utf8');
    for (const [term, rule] of BANNED_TERMS) {
      if (text.includes(term)) violations.push(`${relative(root, file)}: ${term} (${rule})`);
    }
  }
  assert.deepEqual(violations, []);
});

test('frontend source keeps the mainstream terms and dedicated secret wording', () => {
  const all = sourceFiles(root).map((file) => readFileSync(file, 'utf8')).join('\n');
  for (const term of ['账户', 'API Key', 'Token', '托管', '分组', '余额', '额度']) {
    assert.ok(all.includes(term), `expected mainstream term ${term}`);
  }
  // TOTP secrets intentionally stay distinct from API Key.
  assert.match(all, /TOTP 密钥/);
});
