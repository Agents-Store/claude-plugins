// lib.mjs - the pure helpers of drive.mjs, kept apart so that they can be tested without a browser.

// A field whose label or attributes say it takes a secret. drive.mjs refuses to type into it: the person
// types such values on the screen link.
export const SECRET_FIELD =
  /pass(word|code|phrase)|one[- ]?time|\botp\b|verification code|security code|2fa|two[- ]factor|\bpin\b|\bcvv\b|\bcvc\b|card number/i;

// info: { type, ac, attrs } read from the element (input type, autocomplete, name/id/aria-label/placeholder).
export function looksSecret(label, info = {}) {
  const { type = '', ac = '', attrs = '' } = info;
  return type === 'password'
    || /one-time-code|current-password|new-password/.test(ac)
    || SECRET_FIELD.test(label ?? '')
    || SECRET_FIELD.test(attrs);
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
