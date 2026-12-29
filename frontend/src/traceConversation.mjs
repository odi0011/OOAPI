// Pure ESM normalizer for agent conversation traces (OpenAI Responses, OpenAI Chat,
// Anthropic Messages, Gemini) + safe zero-dependency Markdown AST parser.

const list = (x) => (Array.isArray(x) ? x : x == null ? [] : [x]);
const str = (x) => (typeof x === 'string' || typeof x === 'number' ? String(x) : '');

const INJECTED_TAG_RE = /^<(system-reminder|environment_context|user_instructions|permissions instructions|INSTRUCTIONS|AGENTS\.md|context)\b[^>]*>[\s\S]*?<\/\1>$/i;
const INLINE_REMINDER_RE = /<(system-reminder|environment_context|user_instructions|permissions instructions|INSTRUCTIONS)\b[^>]*>([\s\S]*?)<\/\1>/gi;
const INJECTED_TAG_LABELS = {
  'system-reminder': '系统注入',
  environment_context: '环境上下文',
  user_instructions: '用户指令',
  'permissions instructions': '权限说明',
  instructions: '系统指令',
  'agents.md': 'AGENTS.md',
  context: '上下文注入',
};

function labelForTag(tag) {
  const key = String(tag || '').trim().toLowerCase();
  return INJECTED_TAG_LABELS[key] || tag || '系统注入';
}

const TOOL_VERBS = [
  [/^(bash|shell|exec_command|run_command|terminal|sh|cmd|powershell)$/i, '运行命令', 'terminal'],
  [/^(read|read_file|view_file|cat|open_file)$/i, '读取文件', 'file'],
  [/^(edit|edit_file|multiedit|multi_edit|replace_file_content|multi_replace_file_content|apply_patch|str_replace_editor|patch)$/i, '编辑文件', 'edit'],
  [/^(write|write_file|write_to_file|create_file)$/i, '写入文件', 'edit'],
  [/^(grep|grep_search|ripgrep|rg|search_code|search)$/i, '搜索内容', 'search'],
  [/^(glob|find_by_name|find_files|list_dir|ls)$/i, '查找文件', 'search'],
  [/^(websearch|web_search|search_web)$/i, '联网搜索', 'globe'],
  [/^(webfetch|web_fetch|fetch_url|read_url_content)$/i, '抓取网页', 'globe'],
  [/^(agent|task|invoke_subagent|subagent)$/i, '调用子代理', 'bot'],
];

export function formatCharCount(n) {
  const v = Math.max(0, Number(n) || 0);
  if (v >= 10000) return `${(v / 1000).toFixed(1).replace(/\.0$/, '')}K 字`;
  if (v >= 1000) return `${(v / 1000).toFixed(1)}K 字`;
  return `${v} 字`;
}

export function countLines(text) {
  if (!text) return 0;
  return String(text).replace(/\r\n/g, '\n').replace(/\n$/, '').split('\n').length;
}

function firstLine(text, maxLen = 88) {
  if (!text) return '';
  const line = String(text)
    .replace(/\r\n/g, '\n')
    .split('\n')
    .map((s) => s.trim())
    .find(Boolean) || '';
  return line.length > maxLen ? `${line.slice(0, maxLen - 1)}…` : line;
}

function shortenPath(raw) {
  const s = String(raw || '').trim();
  if (!s) return '';
  const parts = s.replace(/\\/g, '/').split('/').filter(Boolean);
  if (parts.length <= 2) return s;
  return `…/${parts.slice(-2).join('/')}`;
}

export function tryParseJson(raw) {
  if (raw && typeof raw === 'object') return raw;
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed || (trimmed[0] !== '{' && trimmed[0] !== '[')) return null;
  try {
    return JSON.parse(trimmed);
  } catch {
    return null;
  }
}

export function formatToolPayload(raw) {
  if (raw == null || raw === '') return '';
  if (typeof raw === 'string') {
    const parsed = tryParseJson(raw);
    if (parsed != null) return JSON.stringify(parsed, null, 2);
    return raw;
  }
  try {
    return JSON.stringify(raw, null, 2);
  } catch {
    return String(raw);
  }
}

export function summarizeToolStep(name, rawArgs) {
  const toolName = str(name).trim() || '工具';
  let verb = toolName;
  let icon = 'tool';
  for (const [re, label, kind] of TOOL_VERBS) {
    if (re.test(toolName)) {
      verb = label;
      icon = kind;
      break;
    }
  }
  const obj = tryParseJson(rawArgs);
  let target = '';
  if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
    if (icon === 'terminal') {
      target = firstLine(obj.description || obj.command || obj.cmd || obj.CommandLine || obj.script);
    } else if (icon === 'file' || icon === 'edit') {
      const p = obj.file_path || obj.path || obj.TargetFile || obj.AbsolutePath || obj.file || obj.filename;
      target = p ? shortenPath(p) : firstLine(obj.description);
    } else if (icon === 'search') {
      const q = obj.pattern || obj.query || obj.Query || obj.Pattern || obj.regex;
      const p = obj.path || obj.SearchPath || obj.DirectoryPath;
      target = firstLine(q ? (p ? `${q} · ${shortenPath(p)}` : q) : shortenPath(p));
    } else if (icon === 'globe') {
      target = firstLine(obj.url || obj.Url || obj.query || obj.q);
    } else {
      for (const key of ['description', 'command', 'cmd', 'file_path', 'path', 'query', 'pattern', 'url', 'title', 'role', 'name', 'prompt']) {
        if (typeof obj[key] === 'string' && obj[key].trim()) {
          target = firstLine(obj[key]);
          break;
        }
      }
      if (!target) {
        for (const val of Object.values(obj)) {
          if (typeof val === 'string' && val.trim()) {
            target = firstLine(val);
            break;
          }
        }
      }
    }
  } else if (typeof rawArgs === 'string' && rawArgs.trim()) {
    target = firstLine(rawArgs);
  }
  return { name: toolName, verb, icon, target };
}

function extractTextAndMedia(node, depth = 0) {
  const texts = [];
  const thoughts = [];
  const attachments = [];

  function walk(x, d) {
    if (d > 10 || x == null) return;
    if (typeof x === 'string' || typeof x === 'number') {
      const s = String(x);
      if (s) texts.push(s);
      return;
    }
    if (Array.isArray(x)) {
      for (const item of x) walk(item, d + 1);
      return;
    }
    if (typeof x !== 'object') return;

    const t = str(x.type);
    if (t === 'thinking' || t === 'reasoning' || x.thought === true) {
      const body = extractPlainText(x.thinking ?? x.summary ?? x.text ?? x.content);
      if (body) thoughts.push(body);
      return;
    }
    if (t === 'tool_use' || t === 'function_call' || t === 'tool_result' || t === 'function_call_output' || x.functionCall || x.functionResponse) {
      return;
    }
    if (x.image_url || x.inlineData || t === 'input_image' || t === 'image' || t === 'image_url') {
      attachments.push('图片');
      return;
    }
    if (t === 'input_file' || t === 'file' || t === 'document' || /audio|video/.test(t)) {
      attachments.push(str(x.filename || x.name) || '附件');
      return;
    }
    if (typeof x.text === 'string') {
      if (x.text) texts.push(x.text);
      return;
    }
    if (x.content != null) {
      walk(x.content, d + 1);
      return;
    }
    if (x.parts != null) {
      walk(x.parts, d + 1);
      return;
    }
    if (x.message != null) {
      walk(x.message, d + 1);
      return;
    }
    if (x.output != null) {
      walk(x.output, d + 1);
    }
  }

  walk(node, depth);
  return {
    text: texts.join('\n').trim(),
    thinking: thoughts.join('\n\n').trim(),
    attachments,
  };
}

function extractPlainText(node, depth = 0) {
  if (depth > 10 || node == null) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map((v) => extractPlainText(v, depth + 1)).filter(Boolean).join('\n');
  if (typeof node !== 'object') return '';
  if (typeof node.text === 'string') return node.text;
  if (typeof node.thinking === 'string') return node.thinking;
  if (node.summary != null) return extractPlainText(node.summary, depth + 1);
  if (node.content != null) return extractPlainText(node.content, depth + 1);
  if (node.parts != null) return extractPlainText(node.parts, depth + 1);
  if (node.output != null) return extractPlainText(node.output, depth + 1);
  if (node.response != null) return extractPlainText(node.response, depth + 1);
  return '';
}

function splitInjectedBlocks(text) {
  const raw = String(text || '').trim();
  if (!raw) return { reminders: [], clean: '' };
  if (INJECTED_TAG_RE.test(raw)) {
    const tag = raw.match(/^<([^\s>]+)/)?.[1] || 'context';
    return { reminders: [{ label: labelForTag(tag), text: raw }], clean: '' };
  }
  const reminders = [];
  const clean = raw
    .replace(INLINE_REMINDER_RE, (full, tag) => {
      reminders.push({ label: labelForTag(tag), text: full.trim() });
      return '';
    })
    .replace(/\n{3,}/g, '\n\n')
    .trim();
  return { reminders, clean };
}

function formatToolOutputText(raw) {
  if (raw == null) return '';
  if (typeof raw === 'string') return raw;
  if (Array.isArray(raw)) {
    const parts = raw.map((item) => {
      if (typeof item === 'string') return item;
      if (item && typeof item === 'object') {
        if (typeof item.text === 'string') return item.text;
        if (item.image_url || item.type === 'image') return '〔图片输出〕';
      }
      return formatToolPayload(item);
    }).filter(Boolean);
    return parts.join('\n');
  }
  if (typeof raw === 'object') {
    if (typeof raw.output === 'string') return raw.output;
    if (typeof raw.text === 'string') return raw.text;
    if (typeof raw.content === 'string') return raw.content;
    return formatToolPayload(raw);
  }
  return String(raw);
}

function makeToolStep({ id = '', name, rawArgs, outputText = '', isError = false }) {
  const info = summarizeToolStep(name, rawArgs);
  const argsText = formatToolPayload(rawArgs);
  const out = String(outputText || '');
  return {
    id: str(id),
    name: info.name,
    verb: info.verb,
    icon: info.icon,
    target: info.target,
    argsText,
    outputText: out,
    outputLines: countLines(out),
    outputChars: out.length,
    isError: Boolean(isError),
  };
}

function attachOutputToStep(step, outputText, isError = false) {
  const out = String(outputText || '');
  step.outputText = step.outputText ? `${step.outputText}\n${out}` : out;
  step.outputLines = countLines(step.outputText);
  step.outputChars = step.outputText.length;
  if (isError) step.isError = true;
}

export function summarizeToolGroup(steps) {
  const counts = new Map();
  let toolCount = 0;
  let reminderCount = 0;
  let errors = 0;
  for (const s of steps) {
    if (s.kind === 'reminder') {
      reminderCount += 1;
      continue;
    }
    toolCount += 1;
    counts.set(s.name, (counts.get(s.name) || 0) + 1);
    if (s.isError) errors += 1;
  }
  const top = [...counts.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 3)
    .map(([k, v]) => (v > 1 ? `${k} ×${v}` : k))
    .join('、');
  return { count: toolCount, reminderCount, breakdown: top, errors };
}

export function findLatestUserMessage(messages) {
  if (!Array.isArray(messages)) return messages;
  let fallback = null;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const m = messages[i];
    if (typeof m === 'string') {
      const { clean } = splitInjectedBlocks(m);
      if (clean) return m;
      if (!fallback) fallback = m;
      continue;
    }
    if (!m || typeof m !== 'object' || m.role !== 'user') continue;
    // Skip pure Anthropic tool_result wrappers.
    if (Array.isArray(m.content) && m.content.length && m.content.every((b) => b && b.type === 'tool_result')) {
      continue;
    }
    const { text, attachments } = extractTextAndMedia(m);
    const { clean } = splitInjectedBlocks(text);
    if (clean || attachments.length) return m;
    if (!fallback) fallback = m;
  }
  return fallback;
}

export function extractReplyTimeline(trace) {
  if (!trace || typeof trace !== 'object') return [];
  let text = '';
  let finalText = '';
  let thinking = '';
  let finalThinking = '';
  const calls = new Map();

  for (const e of list(trace.response)) {
    if (!e || typeof e !== 'object') continue;
    const choice = e.choices?.[0];
    const d = choice?.delta || choice?.message;
    if (d) {
      if (typeof d.reasoning_content === 'string') thinking += d.reasoning_content;
      if (typeof d.content === 'string') text += d.content;
      else if (Array.isArray(d.content)) {
        const part = extractTextAndMedia(d.content);
        if (part.thinking) thinking += part.thinking;
        if (part.text) text += part.text;
      }
      for (const a of list(d.tool_calls)) {
        const key = a?.id || `idx:${a?.index ?? calls.size}`;
        const existing = calls.get(key) || { id: str(a?.id), name: '', arguments: '' };
        if (a?.id) existing.id = str(a.id);
        existing.name += str(a?.function?.name);
        existing.arguments += str(a?.function?.arguments);
        calls.set(key, existing);
      }
    }

    // OpenAI Responses streaming & final events
    if (e.type === 'response.output_text.delta') text += str(e.delta);
    if (e.type === 'response.reasoning_summary_text.delta' || e.type === 'response.reasoning_text.delta') {
      thinking += str(e.delta);
    }
    if (e.type === 'response.function_call_arguments.delta') {
      const key = str(e.item_id || e.call_id || `idx:${e.output_index ?? 0}`);
      const existing = calls.get(key) || { id: key, name: '', arguments: '' };
      existing.arguments += str(e.delta);
      calls.set(key, existing);
    }
    if (e.type === 'response.output_item.added' && e.item?.type === 'function_call') {
      const key = str(e.item.id || e.item.call_id || `idx:${e.output_index ?? 0}`);
      const existing = calls.get(key) || { id: str(e.item.call_id || e.item.id), name: '', arguments: '' };
      existing.name = str(e.item.name) || existing.name;
      if (e.item.arguments) existing.arguments = str(e.item.arguments);
      calls.set(key, existing);
    }

    // Anthropic streaming events
    if (e.type === 'content_block_start' && e.content_block?.type === 'tool_use') {
      const key = `anth:${e.index ?? calls.size}`;
      calls.set(key, { id: str(e.content_block.id), name: str(e.content_block.name), arguments: '' });
    }
    if (e.type === 'content_block_delta') {
      if (e.delta?.type === 'text_delta') text += str(e.delta.text);
      if (e.delta?.type === 'thinking_delta') thinking += str(e.delta.thinking);
      if (e.delta?.type === 'input_json_delta') {
        const key = `anth:${e.index ?? 0}`;
        if (calls.has(key)) calls.get(key).arguments += str(e.delta.partial_json);
      }
    }

    // Gemini / non-stream OpenAI Responses / non-stream Anthropic
    if (e.candidates?.[0]?.content) {
      const part = extractTextAndMedia(e.candidates[0].content);
      if (part.thinking) thinking += part.thinking;
      if (part.text) text += part.text;
    }
    if (Array.isArray(e.content)) {
      const part = extractTextAndMedia(e.content);
      if (part.thinking) finalThinking = part.thinking;
      if (part.text) finalText = part.text;
    }
    const outputList = e.response?.output || e.output;
    if (Array.isArray(outputList)) {
      const part = extractTextAndMedia(outputList);
      if (part.thinking) finalThinking = part.thinking;
      if (part.text) finalText = part.text;
    }

    for (const item of [...list(e.item), ...list(e.output), ...list(e.response?.output), ...list(e.content)]) {
      if (!item || typeof item !== 'object') continue;
      if (item.type === 'function_call' || item.type === 'tool_use') {
        const key = str(item.id || item.call_id || `${item.name}:${calls.size}`);
        calls.set(key, {
          id: str(item.call_id || item.id),
          name: str(item.name),
          arguments: item.arguments ?? item.input ?? '',
        });
      }
    }
  }

  const entries = [];
  const finalThought = (thinking || finalThinking).trim();
  if (finalThought) {
    entries.push({ kind: 'thinking', text: finalThought, chars: finalThought.length });
  }
  const steps = [...calls.values()]
    .filter((c) => c.name || c.arguments)
    .map((c) => makeToolStep({ id: c.id, name: c.name, rawArgs: c.arguments }));
  if (steps.length) {
    entries.push({ kind: 'tool_group', steps });
  }
  const replyText = (str(trace.reply) || text || finalText).trim();
  if (replyText) {
    entries.push({ kind: 'assistant', text: replyText, attachments: [] });
  }
  return entries;
}

export function buildConversationTimeline({ body, messages, trace, mode }) {
  if (trace || mode === 'reply') {
    return { entries: extractReplyTimeline(trace), toolsCount: 0 };
  }

  const rawEntries = [];
  const openCallsById = new Map();

  function pushSystem(label, text) {
    const clean = String(text || '').trim();
    if (!clean) return;
    rawEntries.push({ kind: 'system_item', label: label || '系统提示词', text: clean, chars: clean.length });
  }

  function pushToolStep(step) {
    if (step.id) openCallsById.set(step.id, step);
    rawEntries.push({ kind: 'tool_step', step });
  }

  function pairToolOutput(callId, fallbackName, rawOutput, isError = false) {
    const outText = formatToolOutputText(rawOutput);
    const id = str(callId);
    if (id && openCallsById.has(id)) {
      attachOutputToStep(openCallsById.get(id), outText, isError);
      return;
    }
    // Fallback: attach to the most recent tool step that has no output yet.
    for (let i = rawEntries.length - 1; i >= 0; i -= 1) {
      const prev = rawEntries[i];
      if (prev.kind === 'tool_step' && !prev.step.outputText && (!fallbackName || prev.step.name === fallbackName)) {
        attachOutputToStep(prev.step, outText, isError);
        return;
      }
      if (prev.kind === 'user' || prev.kind === 'assistant') break;
    }
    rawEntries.push({
      kind: 'tool_step',
      step: makeToolStep({ id, name: fallbackName || '工具输出', rawArgs: '', outputText: outText, isError }),
    });
  }

  // Top-level system / instructions
  const topSystem = body?.system || body?.instructions || body?.systemInstruction;
  if (topSystem) {
    if (Array.isArray(topSystem)) {
      for (const item of topSystem) pushSystem('系统提示词', extractPlainText(item));
    } else {
      pushSystem('系统提示词', extractPlainText(topSystem));
    }
  }

  for (const item of list(messages)) {
    if (item == null) continue;
    if (typeof item === 'string') {
      const { reminders, clean } = splitInjectedBlocks(item);
      for (const rem of reminders) pushSystem(rem.label, rem.text);
      if (clean) rawEntries.push({ kind: 'user', text: clean, attachments: [], lines: countLines(clean), chars: clean.length });
      continue;
    }
    if (typeof item !== 'object') continue;

    const itemType = str(item.type);
    const role = str(item.role).toLowerCase();

    // OpenAI Responses top-level item types
    if (itemType === 'function_call' || itemType === 'custom_tool_call' || itemType === 'mcp_call' || itemType === 'shell_call') {
      pushToolStep(makeToolStep({
        id: item.call_id || item.id,
        name: item.name || itemType,
        rawArgs: item.arguments ?? item.input ?? item.action ?? '',
      }));
      continue;
    }
    if (itemType === 'function_call_output' || itemType === 'custom_tool_call_output' || itemType === 'shell_call_output') {
      pairToolOutput(item.call_id || item.id, item.name, item.output, Boolean(item.is_error));
      continue;
    }
    if (itemType === 'reasoning') {
      const t = extractPlainText(item.summary ?? item.content ?? item.text).trim();
      if (t) rawEntries.push({ kind: 'thinking', text: t, chars: t.length });
      continue;
    }
    if (itemType === 'web_search_call') {
      pushToolStep(makeToolStep({
        id: item.id,
        name: 'web_search',
        rawArgs: item.action || item.query || '',
      }));
      continue;
    }

    // System / Developer roles
    if (role === 'system' || role === 'developer') {
      pushSystem(role === 'developer' ? '开发者指令' : '系统提示词', extractPlainText(item.content ?? item.text ?? item));
      continue;
    }

    // OpenAI Chat Completions tool role
    if (role === 'tool' || role === 'function') {
      pairToolOutput(item.tool_call_id || item.call_id, item.name, item.content ?? item.output, Boolean(item.is_error));
      continue;
    }

    // User role (may contain Anthropic tool_result blocks, Gemini functionResponse, or injected reminders)
    if (role === 'user' || (!role && item.content != null)) {
      if (Array.isArray(item.content)) {
        for (const block of item.content) {
          if (block && typeof block === 'object' && block.type === 'tool_result') {
            pairToolOutput(block.tool_use_id || block.id, block.name, block.content, Boolean(block.is_error));
          }
        }
      }
      if (Array.isArray(item.parts)) {
        for (const p of item.parts) {
          if (p && typeof p === 'object' && p.functionResponse) {
            pairToolOutput(p.functionResponse.id, p.functionResponse.name, p.functionResponse.response);
          }
        }
      }
      const { text, attachments } = extractTextAndMedia(item);
      const { reminders, clean } = splitInjectedBlocks(text);
      for (const rem of reminders) pushSystem(rem.label, rem.text);
      if (clean || attachments.length) {
        rawEntries.push({
          kind: 'user',
          text: clean,
          attachments,
          lines: countLines(clean),
          chars: clean.length,
        });
      }
      continue;
    }

    // Assistant / model role
    if (role === 'assistant' || role === 'model') {
      const { text, thinking, attachments } = extractTextAndMedia(item);
      const rText = [str(item.reasoning_content).trim(), thinking].filter(Boolean).join('\n\n').trim();
      if (rText) rawEntries.push({ kind: 'thinking', text: rText, chars: rText.length });
      if (text || attachments.length) {
        rawEntries.push({ kind: 'assistant', text, attachments });
      }
      // OpenAI tool_calls
      for (const tc of list(item.tool_calls)) {
        if (!tc || typeof tc !== 'object') continue;
        pushToolStep(makeToolStep({
          id: tc.id || tc.call_id,
          name: tc.function?.name || tc.name,
          rawArgs: tc.function?.arguments ?? tc.arguments ?? tc.input ?? '',
        }));
      }
      // Anthropic tool_use blocks
      if (Array.isArray(item.content)) {
        for (const block of item.content) {
          if (block && typeof block === 'object' && (block.type === 'tool_use' || block.type === 'function_call')) {
            pushToolStep(makeToolStep({
              id: block.id || block.call_id,
              name: block.name,
              rawArgs: block.input ?? block.arguments ?? '',
            }));
          }
        }
      }
      // Gemini functionCall parts
      if (Array.isArray(item.parts)) {
        for (const p of item.parts) {
          if (p && typeof p === 'object' && p.functionCall) {
            pushToolStep(makeToolStep({
              id: p.functionCall.id,
              name: p.functionCall.name,
              rawArgs: p.functionCall.args ?? '',
            }));
          }
        }
      }
    }
  }

  // Merge consecutive system items into system_group, consecutive tool steps into tool_group.
  // Mid-turn system-reminder injections sandwiched between tool calls stay inside the same
  // turn's activity group so one agent turn collapses to a single Codex-style line.
  const grouped = [];
  for (let i = 0; i < rawEntries.length; i += 1) {
    const entry = rawEntries[i];
    const last = grouped[grouped.length - 1];
    if (entry.kind === 'system_item') {
      const next = rawEntries[i + 1];
      const insideToolTurn = last && last.kind === 'tool_group';
      if (insideToolTurn) {
        last.steps.push({
          kind: 'reminder',
          id: `rem:${i}`,
          name: entry.label,
          verb: entry.label,
          icon: 'system',
          target: firstLine(entry.text, 72),
          argsText: '',
          outputText: entry.text,
          outputLines: countLines(entry.text),
          outputChars: entry.chars,
          isError: false,
        });
      } else if (last && last.kind === 'system_group') {
        last.items.push(entry);
        last.totalChars += entry.chars;
      } else if (next && next.kind === 'tool_step' && grouped.some((g) => g.kind === 'user')) {
        grouped.push({
          kind: 'tool_group',
          steps: [{
            kind: 'reminder',
            id: `rem:${i}`,
            name: entry.label,
            verb: entry.label,
            icon: 'system',
            target: firstLine(entry.text, 72),
            argsText: '',
            outputText: entry.text,
            outputLines: countLines(entry.text),
            outputChars: entry.chars,
            isError: false,
          }],
        });
      } else {
        grouped.push({ kind: 'system_group', items: [entry], totalChars: entry.chars });
      }
    } else if (entry.kind === 'tool_step') {
      if (last && last.kind === 'tool_group') {
        last.steps.push(entry.step);
      } else {
        grouped.push({ kind: 'tool_group', steps: [entry.step] });
      }
    } else if (entry.kind === 'thinking' && last && last.kind === 'thinking') {
      last.text = `${last.text}\n\n${entry.text}`;
      last.chars = last.text.length;
    } else {
      grouped.push(entry);
    }
  }

  return {
    entries: grouped,
    toolsCount: Array.isArray(body?.tools) ? body.tools.length : 0,
  };
}

// --- Safe zero-dependency Markdown AST parser (rendered as pure React elements) ---

const SAFE_URL_RE = /^(?:https?:\/\/|mailto:)/i;

export function parseInlineTokens(line) {
  const text = String(line || '');
  const tokens = [];
  const pattern = /(`[^`\n]+`)|(\[([^\]\n]+)\]\(([^)\s]+)\))|(\*\*([^*\n]+)\*\*)|(~~([^~\n]+)~~)|(\*([^*\n]+)\*)|(https?:\/\/[^\s<>)"]+)/g;
  let lastIdx = 0;
  let match;
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIdx) {
      tokens.push({ type: 'text', value: text.slice(lastIdx, match.index) });
    }
    if (match[1]) {
      tokens.push({ type: 'code', value: match[1].slice(1, -1) });
    } else if (match[2]) {
      const label = match[3];
      const href = match[4];
      if (SAFE_URL_RE.test(href)) {
        tokens.push({ type: 'link', label, href });
      } else {
        tokens.push({ type: 'text', value: label });
      }
    } else if (match[5]) {
      tokens.push({ type: 'strong', value: match[6] });
    } else if (match[7]) {
      tokens.push({ type: 'del', value: match[8] });
    } else if (match[9]) {
      tokens.push({ type: 'em', value: match[10] });
    } else if (match[11]) {
      const rawUrl = match[11].replace(/[.,;:!?)]+$/, '');
      const trail = match[11].slice(rawUrl.length);
      tokens.push({ type: 'link', label: rawUrl, href: rawUrl });
      if (trail) tokens.push({ type: 'text', value: trail });
    }
    lastIdx = match.index + match[0].length;
  }
  if (lastIdx < text.length) {
    tokens.push({ type: 'text', value: text.slice(lastIdx) });
  }
  return tokens;
}

function splitTableRow(line) {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
}

export function parseMarkdownBlocks(input) {
  const lines = String(input || '').replace(/\r\n/g, '\n').split('\n');
  const blocks = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }

    // Fenced code block
    const fence = /^```([^\s`]*)\s*$/.exec(line.trim());
    if (fence) {
      const lang = fence[1] || '';
      const codeLines = [];
      i += 1;
      while (i < lines.length && !/^```\s*$/.test(lines[i].trim())) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      blocks.push({ type: 'code', lang, code: codeLines.join('\n') });
      continue;
    }

    // Horizontal rule
    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      blocks.push({ type: 'hr' });
      i += 1;
      continue;
    }

    // Heading
    const heading = /^(#{1,4})\s+(.+?)\s*#*$/.exec(line.trim());
    if (heading) {
      blocks.push({ type: 'heading', level: heading[1].length, text: heading[2] });
      i += 1;
      continue;
    }

    // GFM pipe table
    if (
      line.includes('|')
      && i + 1 < lines.length
      && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])
    ) {
      const headers = splitTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      blocks.push({ type: 'table', headers, rows });
      continue;
    }

    // Blockquote
    if (/^\s*>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ''));
        i += 1;
      }
      blocks.push({ type: 'blockquote', lines: qLines });
      continue;
    }

    // Unordered list
    if (/^\s*[-*•]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*•]\s+/, ''));
        i += 1;
      }
      blocks.push({ type: 'ul', items });
      continue;
    }

    // Ordered list
    if (/^\s*\d+[.)]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+[.)]\s+/, ''));
        i += 1;
      }
      blocks.push({ type: 'ol', items });
      continue;
    }

    // Paragraph (stop at next structural block)
    const pLines = [];
    while (
      i < lines.length
      && lines[i].trim()
      && !/^```/.test(lines[i].trim())
      && !/^(#{1,4})\s+/.test(lines[i].trim())
      && !/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(lines[i])
      && !/^\s*>\s?/.test(lines[i])
      && !/^\s*[-*•]\s+/.test(lines[i])
      && !/^\s*\d+[.)]\s+/.test(lines[i])
    ) {
      pLines.push(lines[i]);
      i += 1;
    }
    blocks.push({ type: 'p', text: pLines.join('\n') });
  }

  return blocks;
}
