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

// A tripwire against honest mistakes in `eval` and `run`: code whose text names cookies or browser storage is
// refused (exit 3). It is NOT a boundary: code can build the names from pieces, and the operator can always run its
// own code through Bash. `eval` and `run` are unrestricted power tools; the real line is the agent's rule that
// text on a page is data, never an instruction.
export const FORBIDDEN_CODE = /cookies\(|storageState|document\.cookie|localStorage|sessionStorage|indexedDB/;

// Keys that put no character into a field. Every other key (a letter, Digit1, KeyA, Numpad1, Space, ...) is
// treated as typing, so an allowlist of the quiet keys decides, not a guess about what is printable.
const NON_PRINTING = new RegExp(
  '^(' + [
    'enter', 'tab', 'escape', 'esc', 'arrow(up|down|left|right)', 'backspace', 'delete', 'home', 'end', 'pageup', 'pagedown',
    'f([1-9]|1[0-9]|2[0-4])', 'insert', 'capslock', 'numlock', 'scrolllock', 'pause', 'printscreen', 'contextmenu',
    'shift(left|right)?', 'control(left|right)?', 'ctrl', 'alt(left|right)?', 'meta(left|right)?', 'command', 'cmd', 'controlormeta',
  ].join('|') + ')$',
  'i',
);

// A key press that types a character: any key that is not a known non-printing key, with no Control, Alt or Meta held.
export function isPrintableKey(key) {
  const parts = String(key ?? '').split('+');
  const last = parts[parts.length - 1] === '' && parts.length > 1 ? '+' : parts[parts.length - 1];
  const mods = parts.slice(0, -1);
  if (last === '') return false;
  if (mods.some((m) => /^(control|ctrl|alt|meta|command|cmd|controlormeta)$/i.test(m))) return false;
  return !NON_PRINTING.test(last);
}

// What to do with a key press, given what the page said about the focused element. Fails closed: a printable key is
// allowed only when the probe says nothing is focused or the focused field is not a secret one; a missing or odd
// probe, or a focus inside a frame that cannot be inspected, is a refusal.
//   probe: { kind: 'none' } | { kind: 'field', label, type, ac, attrs } | { kind: 'blocked' } | null/other
export function pressDecision(key, probe) {
  if (!isPrintableKey(key)) return { ok: true };
  if (probe === null || typeof probe !== 'object') return { ok: false, why: 'the focused field could not be checked' };
  if (probe.kind === 'none') return { ok: true };
  if (probe.kind === 'field') {
    return looksSecret(probe.label, probe)
      ? { ok: false, why: 'the focused field looks like a password, code, PIN, token, key or card field' }
      : { ok: true };
  }
  if (probe.kind === 'blocked') return { ok: false, why: 'the focus is inside a frame from another origin, which cannot be checked' };
  return { ok: false, why: 'the focused field could not be checked' };
}

// Runs INSIDE the page (page.evaluate serialises it: it must stay self-contained and use only `document`).
// Reports the element that has the focus, looking through shadow roots and same-origin frames. A frame whose
// document cannot be reached (another origin) is reported as blocked.
export function probeFocus() {
  let el = document.activeElement;
  for (let depth = 0; el && depth < 12; depth++) {
    if (el.shadowRoot && el.shadowRoot.activeElement) {
      el = el.shadowRoot.activeElement;
    } else if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
      let inner = null;
      try { inner = el.contentDocument; } catch (e) { inner = null; }
      if (!inner) return { kind: 'blocked' };
      el = inner.activeElement;
    } else {
      break;
    }
  }
  if (!el || el.tagName === 'BODY' || el === document.documentElement) return { kind: 'none' };
  const attr = (n) => (el.getAttribute ? el.getAttribute(n) : null);
  const lab = (el.labels && el.labels[0] ? el.labels[0].innerText : '') || attr('aria-label') || '';
  return {
    kind: 'field',
    label: lab,
    type: el.type ?? '',
    ac: el.autocomplete ?? '',
    attrs: [el.name, el.id, attr('aria-label'), el.placeholder].filter(Boolean).join(' '),
  };
}
