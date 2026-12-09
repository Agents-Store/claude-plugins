// lib.mjs - the pure helpers of drive.mjs, kept apart so that they can be tested without a browser.

// A field whose label or attributes say it takes a secret. drive.mjs refuses to type into it: the person
// types such values on the screen link.
export const SECRET_FIELD = new RegExp(
  [
    'pass(word|code|phrase)', 'one[- ]?time', '\\botp\\b', 'verification code', 'security code', '2fa', 'two[- ]factor',
    '\\bpin\\b', '\\bcvv\\b', '\\bcvc\\b', 'card number',
    'recovery[- ]?(code|key|phrase)', 'backup[- ]?code', '\\bsecret\\b', '\\btokens?\\b', 'api[- ]?key', 'private[- ]?key',
    'access[- ]?key',
  ].join('|'),
  'i',
);

// snake_case and camelCase names are read as words: recovery_code, apiKey, otp_input.
const words = (s) => String(s ?? '').replace(/([a-z])([A-Z])/g, '$1 $2').replace(/_/g, ' ');

// info: { type, ac, attrs } read from the element (input type, autocomplete, name/id/aria-label/placeholder).
export function looksSecret(label, info = {}) {
  const { type = '', ac = '', attrs = '' } = info;
  return type === 'password'
    || /one-time-code|current-password|new-password/.test(ac)
    || SECRET_FIELD.test(words(label))
    || SECRET_FIELD.test(words(attrs));
}

// Only plain web addresses may be opened: no file:, javascript:, data: or chrome: addresses.
export const SAFE_URL = /^(https?:\/\/[^\s]+|about:blank)$/i;

export function cap(s, n) {
  return s.length > n ? `${s.slice(0, n)}\n...[+${s.length - n} chars, raise RB_N]` : s;
}

// Drops the noise of an aria snapshot: /url lines and bare generic or img lines that have no children.
export function compactAria(snap) {
  const lines = snap.split('\n').filter((l) => !/^\s*- \/url:|^\s*\/url:/.test(l));
  const indent = (l) => l.match(/^\s*/)[0].length;
  return lines
    .filter((l, i) => {
      if (!/^\s*- (generic|img)(:\s*)?$/.test(l)) return true;
      const next = lines[i + 1];
      return next !== undefined && indent(next) > indent(l);
    })
    .join('\n');
}

// Code that reads the account's cookies or storage. `eval` and `run` refuse it (exit 3), like a secret field.
export const FORBIDDEN_CODE = /cookies\(|storageState|document\.cookie|localStorage|sessionStorage|indexedDB/;

// A key press that types a character: a single character or Space, with no Control, Alt or Meta held.
export function isPrintableKey(key) {
  const parts = String(key ?? '').split('+');
  const last = parts[parts.length - 1] === '' && parts.length > 1 ? '+' : parts[parts.length - 1];
  const mods = parts.slice(0, -1);
  if (mods.some((m) => /^(control|ctrl|alt|meta|command|cmd|controlorMeta)$/i.test(m))) return false;
  return last.length === 1 || /^space$/i.test(last);
}
