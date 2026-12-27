import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  balanceDeltaError,
  dateTimeError,
  emailError,
  hostingLimitsError,
  integerRangeError,
  keyQuotaError,
  nonNegativeIntegerError,
  odLimitError,
  positiveIntegerError,
  redeemAmountError,
  redeemCountError,
  redeemCustomCodeError,
  redeemMaxUsesError,
  redeemPrefixError,
  riskValueError,
  rpmLimitError,
  usernameError,
} from '../frontend/src/formValidation.mjs';
import {
  ACCOUNT_INCREMENT,
  HOSTING_CARD_INCREMENT,
  clampPage,
  growLimit,
  incrementalSlice,
  pageCount,
  pageSlice,
} from '../frontend/src/pagination.mjs';

const srcDir = fileURLToPath(new URL('../frontend/src/', import.meta.url));
const src = (name) => readFileSync(join(srcDir, name), 'utf8');

test('integer and positive integer validation covers max_tokens-style constraints', () => {
  assert.equal(positiveIntegerError(1024, 'max_tokens'), '');
  assert.equal(positiveIntegerError(1, 'max_tokens'), '');
  assert.match(positiveIntegerError(0, 'max_tokens'), /1–/);
  assert.match(positiveIntegerError(1.5, 'max_tokens'), /整数/);
  assert.match(positiveIntegerError('', 'max_tokens'), /请输入/);
  assert.match(positiveIntegerError(129, 'max_tokens', 128), /1–128/);

  assert.equal(integerRangeError(0, '调用次数', 0, 10), '');
  assert.match(integerRangeError(-1, '调用次数', 0, 10), /0–10/);
  assert.match(integerRangeError(1.2, '调用次数', 0, 10), /整数/);
  assert.match(integerRangeError('', '调用次数', 0, 10, { allowEmpty: false }), /请输入/);
  assert.equal(nonNegativeIntegerError(0, '每人上限'), '');
  assert.equal(nonNegativeIntegerError(8, '每人上限'), '');
  assert.match(nonNegativeIntegerError(-1, '每人上限'), /非负整数/);
  assert.match(nonNegativeIntegerError(2.5, '每人上限'), /非负整数/);
});

test('account and key validation matches backend login/email/key limits', () => {
  assert.equal(usernameError('alice_01'), '');
  assert.match(usernameError('ab'), /3–32/);
  assert.match(usernameError('bad name'), /3–32/);
  assert.equal(emailError('user@example.com'), '');
  assert.match(emailError(''), /请输入邮箱/);
  assert.match(emailError('bad@'), /有效的邮箱/);
  assert.match(emailError(`${'a'.repeat(60)}@${'b'.repeat(145)}.com`), /有效的邮箱/);
  assert.equal(emailError('', { required: false }), '');

  assert.equal(keyQuotaError(null), '');
  assert.equal(keyQuotaError(0), '');
  assert.equal(keyQuotaError(0.000001), '');
  assert.equal(keyQuotaError(1_000_000_000), '');
  assert.match(keyQuotaError(0.0000001), /至少为 0\.000001/);
  assert.match(keyQuotaError(-1), /0–1000000000/);
  assert.match(keyQuotaError(1_000_000_001), /0–1000000000/);

  assert.equal(odLimitError(0, '日限额'), '');
  assert.equal(odLimitError(10, '日限额'), '');
  assert.match(odLimitError(0.0000001, '日限额'), /至少为 0\.000001/);
  assert.equal(rpmLimitError(0), '');
  assert.equal(rpmLimitError(100000), '');
  assert.match(rpmLimitError(1.5), /整数/);
  assert.match(rpmLimitError(100001), /0–100000/);
});

test('hosting shared limits validation mirrors backend percent and integer ranges', () => {
  assert.equal(hostingLimitsError({ percent: 100, calls: 0, tokens: 0, images: 0 }, { canScale: true }), '');
  assert.equal(hostingLimitsError({ percent: 0, calls: 10, tokens: 1000, images: 2 }, { canScale: true }), '');
  assert.equal(hostingLimitsError({ percent: 50 }, { canScale: false }), '暂无可计算额度基数，共享比例只能为 0 或 100');
  assert.equal(hostingLimitsError({ percent: 0 }, { canScale: false }), '');
  assert.equal(hostingLimitsError({ percent: 100 }, { canScale: false }), '');
  assert.match(hostingLimitsError({ percent: null }), /请输入共享比例/);
  assert.match(hostingLimitsError({ percent: 101 }), /0–100/);
  assert.match(hostingLimitsError({ percent: 50, tokens: 1.5 }), /Token 数上限必须是整数/);
  assert.match(hostingLimitsError({ percent: 50, images: -1 }), /生图次数上限需在/);
  assert.match(hostingLimitsError({ percent: 50, calls: 1e15 + 1 }), /调用次数上限需在/);
});

test('redeem code creation validation matches backend bounds and count coupling', () => {
  assert.equal(redeemAmountError(0.000001), '');
  assert.equal(redeemAmountError(10_000_000), '');
  assert.match(redeemAmountError(''), /请输入单次面额/);
  assert.match(redeemAmountError(0), /0\.000001–10000000/);
  assert.match(redeemAmountError(10_000_001), /0\.000001–10000000/);

  assert.equal(redeemCountError(1), '');
  assert.equal(redeemCountError(100), '');
  assert.match(redeemCountError(0), /1–100/);
  assert.match(redeemCountError(101), /1–100/);
  assert.match(redeemCountError(1.5), /整数/);

  assert.equal(redeemMaxUsesError(1), '');
  assert.equal(redeemMaxUsesError(100000), '');
  assert.match(redeemMaxUsesError(0), /1–100000/);
  assert.match(redeemMaxUsesError(100001), /1–100000/);
  assert.match(redeemMaxUsesError(2.5), /整数/);

  assert.equal(redeemCustomCodeError('', 10), '');
  assert.equal(redeemCustomCodeError('ABCD-1234-EFGH', 1), '');
  assert.equal(redeemCustomCodeError('abcd_1234-efgh', 1), '');
  assert.match(redeemCustomCodeError('short', 1), /12–48/);
  assert.match(redeemCustomCodeError('ABCD-1234-EFGH', 2), /生成数量必须为 1/);
  assert.equal(redeemPrefixError('OD'), '');
  assert.equal(redeemPrefixError(''), '');
  assert.match(redeemPrefixError('中文'), /1–8/);
  assert.match(redeemPrefixError('123456789'), /1–8/);

  assert.equal(dateTimeError('2027-01-01 00:00:00', '过期时间'), '');
  assert.match(dateTimeError('2027-02-30 00:00:00', '过期时间'), /有效的日期时间/);
  assert.match(dateTimeError('2027-01-01', '过期时间'), /YYYY-MM-DD HH:MM:SS/);
});

test('settings risk and balance validators enforce backend numeric bounds', () => {
  assert.equal(riskValueError(5, '请求超时 (秒)', 5, 120), '');
  assert.match(riskValueError(4, '请求超时 (秒)', 5, 120), /5–120/);
  assert.match(riskValueError(3.5, '最大重试次数', 0, 10, { integer: true }), /整数/);
  assert.equal(riskValueError('', '继承项', 0, 10), '');

  assert.equal(balanceDeltaError(10), '');
  assert.equal(balanceDeltaError(-5), '');
  assert.match(balanceDeltaError(0), /0\.00000001–1000000000/);
  assert.match(balanceDeltaError(1_000_000_001), /0\.00000001–1000000000/);
});

test('pagination helpers clamp pages and compute incremental slices', () => {
  assert.equal(pageCount(0, 20), 1);
  assert.equal(pageCount(41, 20), 3);
  assert.equal(clampPage(0, 41, 20), 1);
  assert.equal(clampPage(99, 41, 20), 3);
  assert.equal(clampPage('2', 41, 20), 2);

  const items = Array.from({ length: 45 }, (_, index) => index);
  assert.deepEqual(pageSlice(items, 1, 20).at(0), 0);
  assert.deepEqual(pageSlice(items, 2, 20).at(0), 20);
  assert.equal(pageSlice(items, 2, 20).length, 20);
  assert.deepEqual(pageSlice(items, 3, 20).at(-1), 44);
  assert.equal(pageSlice(items, 3, 20).length, 5);
  assert.deepEqual(pageSlice(items, 99, 20).at(-1), 44);
  assert.deepEqual(pageSlice([], 1, 20), []);

  const first = incrementalSlice(items, ACCOUNT_INCREMENT);
  assert.equal(first.visible.length, 24);
  assert.equal(first.remaining, 21);
  assert.equal(first.visible.at(-1), 23);
  const second = incrementalSlice(items, growLimit(24, ACCOUNT_INCREMENT, items.length));
  assert.equal(second.visible.length, 45);
  assert.equal(second.remaining, 0);
  assert.equal(growLimit(40, HOSTING_CARD_INCREMENT, items.length), 45);
  assert.equal(growLimit(0, 10, 0), 0);
});

test('lazy routes and critical widgets are wrapped by scoped error boundaries', () => {
  const app = src('App.jsx');
  assert.match(app, /<ErrorBoundary key="start" onReset=\{\(\) => navigate\('accounts'\)\}>/);
  assert.match(app, /<ErrorBoundary key="accounts" onReset=\{\(\) => \{ setPanel\(null\); clearFilters\(\); refresh\(true\); \}\}>/);
  assert.match(app, /<ErrorBoundary key=\{activePage\} onReset=\{\(\) => navigate\('accounts'\)\}>/);
  assert.match(app, /<ErrorBoundary key="auth-view">/);
  assert.match(app, /<ErrorBoundary fallback=\{null\}>\s*<Suspense fallback=\{null\}>\s*<BlackHole/);
  assert.match(app, /<ErrorBoundary fallback=\{null\}>\s*<Suspense[\s\S]{0,500}<AccountFilters/);
  assert.match(app, /<ErrorBoundary fallback=\{null\}>\s*<Suspense[\s\S]{0,500}<Inbox/);

  const root = src('Root.jsx');
  assert.match(root, /<ErrorBoundary>\s*<Suspense[\s\S]{0,400}<AuthView/);
  assert.match(root, /<ErrorBoundary>\s*<Suspense[\s\S]{0,200}<ConsoleApp/);

  const hosting = src('Hosting.jsx');
  assert.match(hosting, /<ErrorBoundary modal onReset=\{\(\) => setFocus\(null\)\}>/);

  const boundary = src('ErrorBoundary.jsx');
  assert.match(boundary, /hasOwnProperty\.call\(this\.props, 'fallback'\)/);
});

test('form validation helpers are wired into the main forms', () => {
  const keys = src('KeysPage.jsx');
  assert.match(keys, /keyQuotaError/);
  assert.match(keys, /rpmLimitError/);

  const userKeys = src('UserKeysModal.jsx');
  assert.match(userKeys, /keyQuotaError/);
  assert.match(userKeys, /odLimitError/);
  assert.match(userKeys, /rpmLimitError/);
  assert.match(userKeys, /dateTimeError/);

  const hostingLimits = src('HostingLimits.jsx');
  assert.match(hostingLimits, /hostingLimitsError\(limits, \{ canScale \}\)/);

  const redeem = src('AdminRedeemPage.jsx');
  assert.match(redeem, /redeemAmountError/);
  assert.match(redeem, /redeemCountError/);
  assert.match(redeem, /redeemMaxUsesError/);
  assert.match(redeem, /redeemCustomCodeError\(value, form\.getFieldValue\('count'\)\)/);
  assert.match(redeem, /redeemPrefixError/);

  const settings = src('Settings.jsx');
  assert.match(settings, /riskValueError/);
  assert.match(settings, /positiveIntegerError\(image\?\.interval, '生图间隔（分钟）', 10080\)/);
  assert.match(settings, /integerRangeError\(values\.auth\?\.avatar_choice_count, '头像展示数量', 1, 24/);
  assert.match(settings, /integerRangeError\(values\.smtp\?\.port, 'SMTP 端口', 1, 65535/);

  const authSettings = src('AuthSettings.jsx');
  assert.match(authSettings, /emailError\(testEmail\)/);

  const profile = src('ProfilePage.jsx');
  assert.match(profile, /请输入 6–128 位密码/);
  assert.match(profile, /两次输入的新密码不一致/);

  const userPermissions = src('UserPermissions.jsx');
  assert.match(userPermissions, /balanceDeltaError\(balDelta\)/);
});

test('large lists are paginated or incrementally rendered', () => {
  const app = src('App.jsx');
  assert.match(app, /incrementalSlice\(shown, accountLimit\)/);
  assert.match(app, /显示更多（剩余 \{remainingAccounts\} 个账户）/);

  const hosting = src('Hosting.jsx');
  assert.match(hosting, /incrementalSlice\(cardRows, cardLimit\)/);
  assert.match(hosting, /显示更多（剩余 \{remainingCardRows\} 个账户）/);
  assert.match(hosting, /pageSize: 25/);

  const userPermissions = src('UserPermissions.jsx');
  assert.match(userPermissions, /pagination=\{\{ pageSize: 20, showSizeChanger: false, hideOnSinglePage: true/);

  const logs = src('LogsPage.jsx');
  assert.match(logs, /pagination=\{\{ pageSize: 20/);
  assert.match(logs, /limit: isAdminView \? '150' : '100'/);

  const redeem = src('AdminRedeemPage.jsx');
  assert.match(redeem, /pagination=\{\{ pageSize: 15/);
  assert.match(redeem, /pagination=\{\{ pageSize: 20/);

  const inbox = src('Inbox.jsx');
  assert.match(inbox, /PAGE_SIZE=20/);
  assert.match(inbox, /visible\.slice\(0,limit\)/);
  assert.match(inbox, /setLimit\(v=>v\+PAGE_STEP\)/);

  const community = src('CommunityLobby.jsx');
  assert.match(community, /list\.slice\(0,8\)/);
  assert.match(community, /list\.length>8/);

  const userKeys = src('UserKeysModal.jsx');
  assert.match(userKeys, /pagination=\{\{ pageSize: 10/);
});

test('keyboard patterns and modal dismiss affordances stay covered', () => {
  const keys = src('KeysPage.jsx');
  assert.match(keys, /role="button"[\s\S]{0,120}tabIndex=\{0\}[\s\S]{0,260}onKeyDown/);

  const models = src('Models.jsx');
  assert.match(models, /role="button" tabIndex=\{0\}[\s\S]{0,300}onKeyDown/);
  assert.match(models, /e\.key === 'Escape' && open/);

  const ownerCards = src('OwnerCards.jsx');
  assert.match(ownerCards, /className="oc-card"[\s\S]{0,100}role="button"[\s\S]{0,120}tabIndex=\{0\}[\s\S]{0,300}onKeyDown/);
  assert.match(ownerCards, /onRow=\{\(r\) => \(\{[\s\S]{0,250}tabIndex: 0[\s\S]{0,500}onKeyDown/);

  const logs = src('LogsPage.jsx');
  assert.match(logs, /onRow=\{showSensitive \? row=>\(\{tabIndex:0/);
  assert.match(logs, /if\(e\.target!==e\.currentTarget\)return;if\(e\.key==='Enter'\|\|e\.key===' '\)/);

  const relay = src('RelayKeyTags.jsx');
  assert.match(relay, /role="checkbox"[\s\S]{0,200}tabIndex=\{disabled \? -1 : 0\}[\s\S]{0,200}onKeyDown/);

  const proxyTags = src('proxyTags.jsx');
  assert.match(proxyTags, /<Button[\s\S]{0,220}onClick=\{onClick\}/);

  const modalFiles = readdirSync(srcDir)
    .filter((name) => /\.(?:jsx|tsx)$/.test(name))
    .filter((name) => /<Modal\b/.test(src(name)));
  for (const name of modalFiles) {
    if (name === 'AuthView.jsx') {
      assert.match(src(name), /keyboard=\{false\}/, 'auth gate intentionally cannot be dismissed');
      continue;
    }
    assert.match(src(name), /onCancel=/, `${name} Modal must have an onCancel handler`);
  }
  assert.match(src('AuthView.jsx'), /maskClosable=\{false\}[\s\S]{0,120}keyboard=\{false\}/);

  const hover = src('hoverIntent.jsx');
  assert.match(hover, /isEscapeKeyEvent\(event\)/);
  assert.match(hover, /focusElement\(triggerElRef\.current\)/);
});
