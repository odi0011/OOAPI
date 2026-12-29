import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildConversationTimeline,
  extractReplyTimeline,
  findLatestUserMessage,
  parseInlineTokens,
  parseMarkdownBlocks,
  summarizeToolGroup,
} from './traceConversation.mjs';

test('OpenAI Responses pairs parallel function_call and function_call_output and collapses reminders', () => {
  const messages = [
    { role: 'system', content: 'Base system instructions' },
    { role: 'user', content: [{ type: 'input_text', text: '<system-reminder>\nEnvironment info\n</system-reminder>' }] },
    { role: 'user', content: [{ type: 'input_text', text: '帮我看下配置文件' }] },
    { type: 'function_call', call_id: 'c1', name: 'Bash', arguments: '{"command":"ls -la ~/.codex","description":"列出配置目录"}' },
    { type: 'function_call', call_id: 'c2', name: 'Read', arguments: '{"file_path":"/Users/demo/.codex/config.toml"}' },
    { type: 'function_call_output', call_id: 'c1', output: 'total 91\nconfig.toml\ncache' },
    { type: 'function_call_output', call_id: 'c2', output: 'model = "gpt-5"\n' },
    { role: 'assistant', content: '已检查配置，没有问题。' },
  ];

  const { entries } = buildConversationTimeline({ body: { tools: [{ name: 'Bash' }] }, messages });
  assert.equal(entries.length, 4);
  assert.equal(entries[0].kind, 'system_group');
  assert.equal(entries[0].items.length, 2);

  assert.equal(entries[1].kind, 'user');
  assert.equal(entries[1].text, '帮我看下配置文件');

  assert.equal(entries[2].kind, 'tool_group');
  assert.equal(entries[2].steps.length, 2);
  assert.equal(entries[2].steps[0].verb, '运行命令');
  assert.equal(entries[2].steps[0].target, '列出配置目录');
  assert.equal(entries[2].steps[0].outputLines, 3);
  assert.equal(entries[2].steps[1].verb, '读取文件');
  assert.equal(entries[2].steps[1].target, '…/.codex/config.toml');
  assert.match(entries[2].steps[1].outputText, /gpt-5/);

  assert.equal(entries[3].kind, 'assistant');
  assert.equal(entries[3].text, '已检查配置，没有问题。');

  const sum = summarizeToolGroup(entries[2].steps);
  assert.equal(sum.count, 2);
  assert.equal(sum.breakdown, 'Bash、Read');
});

test('Anthropic messages pair tool_use with user tool_result and separate thinking blocks', () => {
  const messages = [
    { role: 'user', content: '查一下错误日志' },
    {
      role: 'assistant',
      content: [
        { type: 'thinking', thinking: '先搜索日志文件中的 ERROR' },
        { type: 'tool_use', id: 'tu_1', name: 'Grep', input: { pattern: 'ERROR', path: 'logs/app.log' } },
      ],
    },
    {
      role: 'user',
      content: [
        { type: 'tool_result', tool_use_id: 'tu_1', content: 'line 10: ERROR timeout', is_error: true },
      ],
    },
    { role: 'assistant', content: [{ type: 'text', text: '定位到第 10 行超时。' }] },
  ];

  const { entries } = buildConversationTimeline({ body: { system: 'Anthropic sys' }, messages });
  assert.deepEqual(entries.map((e) => e.kind), ['system_group', 'user', 'thinking', 'tool_group', 'assistant']);
  assert.equal(entries[2].text, '先搜索日志文件中的 ERROR');
  assert.equal(entries[3].steps[0].verb, '搜索内容');
  assert.equal(entries[3].steps[0].isError, true);
  assert.match(entries[3].steps[0].outputText, /timeout/);

  // Latest human user message skips tool_result-only user wrapper
  const latest = findLatestUserMessage(messages);
  assert.equal(latest.content, '查一下错误日志');
});

test('findLatestUserMessage skips pure system-reminder messages', () => {
  const msgs = [
    { role: 'user', content: '真正的问题' },
    { role: 'user', content: '<system-reminder>\nToday is 2026-12-29\n</system-reminder>' },
  ];
  assert.equal(findLatestUserMessage(msgs).content, '真正的问题');
});

test('extractReplyTimeline preserves reasoning summary, tool calls, and assistant reply', () => {
  const trace = {
    reply: '已完成修改。',
    response: [
      { type: 'response.reasoning_summary_text.delta', delta: '先检查依赖，' },
      { type: 'response.reasoning_summary_text.delta', delta: '再更新配置。' },
      { type: 'response.output_item.added', output_index: 1, item: { id: 'fc1', call_id: 'call_1', type: 'function_call', name: 'Bash' } },
      { type: 'response.function_call_arguments.delta', item_id: 'fc1', delta: '{"command":"npm test"}' },
      { type: 'response.output_text.delta', delta: '已完成修改。' },
    ],
  };
  const entries = extractReplyTimeline(trace);
  assert.deepEqual(entries.map((e) => e.kind), ['thinking', 'tool_group', 'assistant']);
  assert.equal(entries[0].text, '先检查依赖，再更新配置。');
  assert.equal(entries[1].steps[0].target, 'npm test');
  assert.equal(entries[2].text, '已完成修改。');
});

test('mid-turn system-reminder injections stay folded inside the same turn tool_group', () => {
  const messages = [
    { role: 'system', content: 'System prompt' },
    { role: 'user', content: '帮我配置一下' },
    { type: 'function_call', call_id: 'a1', name: 'Bash', arguments: '{"command":"ls"}' },
    { type: 'function_call_output', call_id: 'a1', output: 'ok' },
    { role: 'user', content: '<system-reminder>periodic check</system-reminder>' },
    { type: 'function_call', call_id: 'a2', name: 'Read', arguments: '{"file_path":"a.toml"}' },
    { type: 'function_call_output', call_id: 'a2', output: 'k=v' },
    { role: 'assistant', content: '已完成配置。' },
  ];
  const { entries } = buildConversationTimeline({ messages });
  assert.deepEqual(entries.map((e) => e.kind), ['system_group', 'user', 'tool_group', 'assistant']);
  const sum = summarizeToolGroup(entries[2].steps);
  assert.equal(sum.count, 2);
  assert.equal(sum.reminderCount, 1);
  assert.equal(sum.breakdown, 'Bash、Read');
});

test('Markdown parser handles headings, lists, code blocks, links, and blocks javascript URLs', () => {
  const md = [
    '不用进入后台，有两种方法。',
    '',
    '### 方法一：直接在线检测',
    '- [检测 DKIM](https://mxtoolbox.com/dkim)',
    '- [危险链接](javascript:alert(1))',
    '',
    '```bash',
    'dig TXT default._domainkey.example.com',
    '```',
  ].join('\n');

  const blocks = parseMarkdownBlocks(md);
  assert.deepEqual(blocks.map((b) => b.type), ['p', 'heading', 'ul', 'code']);
  assert.equal(blocks[1].level, 3);
  assert.equal(blocks[3].lang, 'bash');

  const safeTokens = parseInlineTokens(blocks[2].items[0]);
  assert.equal(safeTokens[0].type, 'link');
  assert.equal(safeTokens[0].href, 'https://mxtoolbox.com/dkim');

  const blockedTokens = parseInlineTokens(blocks[2].items[1]);
  assert.equal(blockedTokens[0].type, 'text');
  assert.equal(blockedTokens[0].value, '危险链接');
});
