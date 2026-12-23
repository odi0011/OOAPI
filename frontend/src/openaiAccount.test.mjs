import test from 'node:test';
import assert from 'node:assert/strict';
import { canEnterOpenAIKey, canEnterOpenAISubscription, isLegacyRelay, officialAccountPayload, pickerApps } from './openaiAccount.mjs';
import { batchCredentialName, credentialButtonLabel, parseCredentialEntries } from './credentialBatch.mjs';
import { consecutiveFailureCount } from './accountFilterUtils.js';

const official = { id: 'openai', name: 'OpenAI 官方', credential_entry_enabled: true, login_mode: 'api_key' };
const https = { location: { protocol: 'https:' }, isSecureContext: true };
test('official entry requires explicit server permission, HTTPS and a secure context', () => {
  assert.ok(canEnterOpenAIKey(official, https));
  for (const enabled of [false, undefined, 'false', 'true', 1]) {
    assert.equal(canEnterOpenAIKey({ ...official, credential_entry_enabled: enabled }, https), false);
  }
  for (const browser of [null, { ...https, isSecureContext: false }, { ...https, location: { protocol: 'http:' } }]) {
    assert.equal(canEnterOpenAIKey(official, browser), false);
  }
  assert.equal(canEnterOpenAIKey({ id: 'sub2api', credential_entry_enabled: true }, https), false);
  assert.equal(canEnterOpenAISubscription(official, https), true);
  assert.equal(canEnterOpenAISubscription({ ...official, credential_entry_enabled: false }, https), false);
});
test('official payload has an allowlist and an omitted edit key is never replaced', () => {
  const values = { name: ' My project ', api_key: ' test-fixture-key ', base_url: 'https://invalid.example', proxy_id:'foreign', credential:'ignored', extra_headers:{ Ignore:'this' } };
  assert.deepEqual(officialAccountPayload(values, false), { app:'openai', name:'My project', proxy_id:'foreign', api_key:'test-fixture-key' });
  assert.deepEqual(officialAccountPayload({ ...values, api_key:'  ' }, true), { name:'My project', proxy_id:'foreign' });
  assert.deepEqual(officialAccountPayload(values, true), { name:'My project', proxy_id:'foreign', api_key:'test-fixture-key' });
  assert.throws(() => officialAccountPayload({ name:'demo' }, false));
  assert.deepEqual(officialAccountPayload({ api_key:'test-fixture-key' }, false),
    { app:'openai', name:'OpenAI API', api_key:'test-fixture-key' });
  assert.deepEqual(officialAccountPayload({ name:'  ', api_key:'test-fixture-key' }, false),
    { app:'openai', name:'OpenAI API', api_key:'test-fixture-key' });
});
test('subscription payload supports import and only sends changed proxy on edit', () => {
  const values = { name: ' Sub ', credential: ' rt_fixture ', proxy_id: 'px_1', api_key: 'ignored', base_url: 'https://invalid.example' };
  assert.deepEqual(officialAccountPayload(values, false, { kind: 'oauth' }),
    { name: 'Sub', app: 'openai', credential: 'rt_fixture', proxy_id: 'px_1' });
  const account = { profile: { proxy_id: 'px_1' } };
  assert.deepEqual(officialAccountPayload({ name: 'Sub', proxy_id: 'px_1' }, true, { kind: 'oauth', account }), { name: 'Sub' });
  assert.deepEqual(officialAccountPayload({ name: 'Sub', proxy_id: '', credential: ' at ' }, true, { kind: 'oauth', account }),
    { name: 'Sub', credential: 'at', proxy_id: '' });
  assert.throws(() => officialAccountPayload({ name: 'Sub' }, false, { kind: 'oauth' }));
  assert.deepEqual(officialAccountPayload({ credential: ' rt_fixture ' }, false, { kind: 'oauth' }),
    { name: 'ChatGPT', app: 'openai', credential: 'rt_fixture' });
  assert.deepEqual(officialAccountPayload({ name: '  ', credential: 'rt_fixture' }, false, { kind: 'oauth' }),
    { name: 'ChatGPT', app: 'openai', credential: 'rt_fixture' });
});
test('subscription payload only includes filled browser relogin credentials', () => {
  assert.deepEqual(officialAccountPayload({
    name: 'Sub', credential: 'rt_fixture',
    login_email: ' login@example.invalid ', login_password: 'pw-fixture',
    totp_secret: ' JBSWY3DPEHPK3PXP ',
  }, false, { kind: 'oauth' }), {
    name: 'Sub', app: 'openai', credential: 'rt_fixture',
    login_email: 'login@example.invalid', login_password: 'pw-fixture',
    totp_secret: 'JBSWY3DPEHPK3PXP',
  });
  assert.deepEqual(officialAccountPayload({
    name: 'Sub', login_email: ' ', login_password: '', totp_secret: '',
  }, true, { kind: 'oauth', account: { profile: {} } }), { name: 'Sub' });
});
test('official payload only includes Dot for subscriptions', () => {
  const base = { name: 'Dot account', api_key: 'sk-proj-fixture', dots_enabled: true };
  assert.deepEqual(officialAccountPayload(base, false), {
    app: 'openai', name: 'Dot account', api_key: 'sk-proj-fixture',
  });
  const oauth = { name: 'Dot sub', credential: 'rt_fixture', dots_enabled: false };
  assert.deepEqual(officialAccountPayload(oauth, false, { kind: 'oauth' }), {
    name: 'Dot sub', app: 'openai', dots_enabled: false, credential: 'rt_fixture',
  });
  assert.deepEqual(officialAccountPayload({ ...base, dots_enabled: undefined }, false), {
    app: 'openai', name: 'Dot account', api_key: 'sk-proj-fixture',
  });
});
test('picker promotes two relay presets without modifying the registry; legacy is searchable', () => {
  const registry=[{id:'workbuddy',login_mode:'callback'},{id:'voapi',login_mode:'relay'},{id:'newapi',login_mode:'relay'},{id:'oneapi',login_mode:'relay'},{id:'sub2api',login_mode:'relay'},official];
  const before=registry.map(a=>a.id);
  assert.deepEqual(pickerApps(registry,'',false).map(a=>a.id),['openai','sub2api','newapi','workbuddy']);
  assert.equal(pickerApps(registry,' VoApi ',false)[0].id,'voapi');
  assert.deepEqual(pickerApps(registry,'',true).slice(-2).map(a=>a.id),['voapi','oneapi']);
  assert.deepEqual(registry.map(a=>a.id),before);
  assert.equal(isLegacyRelay({ ...official, login_mode:'relay' }),false);
});

test('account lock streak counts consecutive non-image failures', () => {
  const failed = { kind: 'chat', status: 'failed' };
  const ok = { kind: 'chat', status: 'success' };
  const image = { kind: 'image', status: 'success' };
  assert.equal(consecutiveFailureCount(), 0);
  assert.equal(consecutiveFailureCount([failed, failed]), 2);
  assert.equal(consecutiveFailureCount([failed, failed, failed]), 3);
  assert.equal(consecutiveFailureCount([ok, failed, failed, failed]), 3);
  assert.equal(consecutiveFailureCount([failed, ok, failed, failed, failed]), 3);
  assert.equal(consecutiveFailureCount([failed, failed, ok]), 0);
  assert.equal(consecutiveFailureCount([failed, failed, image, failed, image]), 3);
  assert.equal(consecutiveFailureCount([failed, failed, { kind: 'chat', status: 'info' }]), 0);
});

test('credential batch parser splits one entry per line but keeps pretty JSON as one', () => {
  assert.deepEqual(parseCredentialEntries('rt_a\n\n  rt_b  \r\nrt_c'), ['rt_a', 'rt_b', 'rt_c']);
  assert.deepEqual(parseCredentialEntries('  rt_single  '), ['rt_single']);
  assert.deepEqual(parseCredentialEntries(''), []);
  const pretty = '{\n  "refresh_token": "rt_pretty",\n  "account_id": "acct_1"\n}';
  assert.deepEqual(parseCredentialEntries(pretty), [pretty]);
  assert.deepEqual(parseCredentialEntries('{"refresh_token":"rt_1"}\n{"refresh_token":"rt_2"}'), [
    '{"refresh_token":"rt_1"}', '{"refresh_token":"rt_2"}',
  ]);
  assert.deepEqual(parseCredentialEntries('{"token":"a"}\nrt_two'), ['{"token":"a"}', 'rt_two']);
  const brokenPretty = '{\n  "refresh_token": "rt_broken"';
  assert.deepEqual(parseCredentialEntries(brokenPretty), [brokenPretty]);
});
test('credential batch button label includes only multi-entry count and names get suffixes', () => {
  assert.equal(credentialButtonLabel('导入订阅账户', 0), '导入订阅账户');
  assert.equal(credentialButtonLabel('导入订阅账户', 1), '导入订阅账户');
  assert.equal(credentialButtonLabel('导入订阅账户', 3), '导入订阅账户（3）');
  assert.equal(credentialButtonLabel('添加账户', 2), '添加账户（2）');
  assert.equal(batchCredentialName('OpenAI', 1), 'OpenAI');
  assert.equal(batchCredentialName('OpenAI', 2), 'OpenAI 2');
  const long = 'x'.repeat(60);
  const suffixed = batchCredentialName(long, 12);
  assert.equal(suffixed.length, 60);
  assert.ok(suffixed.endsWith(' 12'));
  assert.equal(batchCredentialName('  ', 2), '');
});
