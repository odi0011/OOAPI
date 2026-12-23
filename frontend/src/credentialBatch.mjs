// Helpers for pasting one credential per line into a single import form.
// Supports raw tokens, JSONL, and a single pretty-printed JSON document.

function isJsonObjectLine(line) {
  if (!line || (line[0] !== '{' && line[0] !== '[')) return false;
  try {
    const value = JSON.parse(line);
    return value !== null && typeof value === 'object';
  } catch {
    return false;
  }
}

export function parseCredentialEntries(input) {
  const text = String(input ?? '').replace(/\r\n?/g, '\n').trim();
  if (!text) return [];
  // A complete JSON object/array is one credential even when pretty-printed
  // across multiple lines.
  if (isJsonObjectLine(text)) return [text];
  const lines = text
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
  if (lines.length <= 1) return lines;
  // Multiple one-line JSON objects (or a JSONL file / JSON followed by raw
  // tokens) are independent entries.
  if (isJsonObjectLine(lines[0])) return lines;
  // Something that starts like a JSON document but does not parse as a whole
  // or as standalone-object lines is probably a broken/pretty credential:
  // leave it as one entry so the backend reports one clear validation error
  // instead of treating indentation lines as separate credentials.
  if (text[0] === '{' || text[0] === '[') return [text];
  return lines;
}

export function credentialButtonLabel(label, count) {
  return count > 1 ? `${label}（${count}）` : label;
}

export function batchCredentialName(base, number) {
  const clean = String(base ?? '').trim();
  if (!clean) return '';
  if (!Number.isInteger(number) || number <= 1) return clean.slice(0, 60);
  const suffix = ` ${number}`;
  return clean.slice(0, Math.max(1, 60 - suffix.length)) + suffix;
}
