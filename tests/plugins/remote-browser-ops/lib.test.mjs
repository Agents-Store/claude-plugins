// Tests of the pure helpers of the driver (scripts/lib.mjs): the secret-field refusal, the address filter,
// the output caps. No browser needed. Run: node --test tests/plugins/remote-browser-ops/
import test from 'node:test';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import fs from 'node:fs';
import os from 'node:os';
import { spawnSync } from 'node:child_process';

const here = path.dirname(new URL(import.meta.url).pathname);
const libPath = process.env.RBO_LIB ?? path.join(here, '../../../plugins/remote-browser-ops/scripts/lib.mjs');
const { looksSecret, SAFE_URL, cap, compactAria, FORBIDDEN_CODE, isPrintableKey, pressDecision, probeFocus } = await import(pathToFileURL(libPath).href);

test('a password input is refused whatever its label says', () => {
  assert.equal(looksSecret('Email', { type: 'password' }), true);
});

test('one-time and saved-password autocomplete hints are refused', () => {
  for (const ac of ['one-time-code', 'current-password', 'new-password']) {
    assert.equal(looksSecret('Field', { ac }), true, ac);
  }
});

test('labels that name a secret are refused', () => {
  for (const label of ['Password', 'Confirm password', 'Passcode', '2FA code', 'Two-factor code', 'OTP',
    'One-time code', 'One time code', 'Verification code', 'Security code', 'PIN', 'CVV', 'CVC', 'Card number']) {
    assert.equal(looksSecret(label, {}), true, label);
  }
});

test('attributes that name a secret are refused', () => {
  assert.equal(looksSecret('Code', { attrs: 'otp-input' }), true);
  assert.equal(looksSecret('Field', { attrs: 'user_password' }), true);
});

test('ordinary fields are allowed', () => {
  for (const label of ['Email', 'Application name', 'Short description', 'Privacy policy URL', 'Pinterest handle', 'Opinion']) {
    assert.equal(looksSecret(label, { type: 'text', ac: 'off', attrs: 'title' }), false, label);
  }
});

test('only plain web addresses may be opened', () => {
  for (const ok of ['https://example.com', 'http://example.com/a?b=1', 'about:blank']) assert.equal(SAFE_URL.test(ok), true, ok);
  for (const no of ['file:///etc/passwd', 'javascript:alert(1)', 'data:text/html,x', 'chrome://settings', 'ftp://example.com',
    'https://example.com/a b', '', 'view-source:https://example.com']) assert.equal(SAFE_URL.test(no), false, no);
});

test('cap shortens long text and says how much was cut', () => {
  assert.equal(cap('abc', 10), 'abc');
  const out = cap('x'.repeat(50), 10);
  assert.ok(out.startsWith('xxxxxxxxxx\n...[+40 chars'));
  assert.ok(out.length < 80);
});

test('compactAria drops url lines and childless generic or img lines, keeps structure', () => {
  const snap = [
    '- navigation:',
    '  - link "Home":',
    '    - /url: /home',
    '  - generic',
    '  - img',
    '  - generic:',
    '    - text: kept child',
    '- button "Save"',
  ].join('\n');
  const out = compactAria(snap);
  assert.ok(!out.includes('/url'));
  assert.ok(!/^\s*- img$/m.test(out));
  assert.ok(!/^\s*- generic$/m.test(out));
  assert.ok(out.includes('- generic:\n    - text: kept child'));
  assert.ok(out.includes('- button "Save"'));
});

test('recovery codes, secrets, tokens and keys are refused', () => {
  for (const label of ['Recovery code', 'Backup code', 'Client secret', 'API key', 'Private key', 'Access token', 'Secret key',
    'Recovery phrase', 'Auth tokens']) {
    assert.equal(looksSecret(label, {}), true, label);
  }
  for (const label of ['Tokyo office', 'Keyboard shortcut', 'Secretary name', 'Monkey', 'Tokenization policy']) {
    assert.equal(looksSecret(label, { type: 'text' }), false, label);
  }
});

test('snake_case and camelCase attribute names are read as words', () => {
  for (const attrs of ['recovery_code', 'apiKey', 'otp_input', 'accessToken', 'client_secret', 'user_pin']) {
    assert.equal(looksSecret('Field', { type: 'text', attrs }), true, attrs);
  }
  for (const attrs of ['display_name', 'shortDescription', 'tokyo_office']) {
    assert.equal(looksSecret('Field', { type: 'text', attrs }), false, attrs);
  }
});

test('code that reads cookies or storage is forbidden, ordinary code is not', () => {
  for (const code of ['document.cookie', 'await page.context().cookies()', 'ctx.storageState()', 'localStorage.getItem("a")',
    'window.sessionStorage', 'indexedDB.open("x")']) {
    assert.equal(FORBIDDEN_CODE.test(code), true, code);
  }
  for (const code of ['document.title', 'document.querySelectorAll("a").length', 'return await page.title()']) {
    assert.equal(FORBIDDEN_CODE.test(code), false, code);
  }
});

test('printable keys are told from control keys', () => {
  for (const k of ['a', 'Z', '5', 'Shift+A', 'Space', '+', 'Digit1', 'KeyA', 'Numpad1', 'Shift+KeyA', 'Shift+Digit1', 'Minus', 'Unidentified']) {
    assert.equal(isPrintableKey(k), true, k);
  }
  for (const k of ['Enter', 'Tab', 'Escape', 'Control+a', 'Control+Shift+KeyA', 'Alt+x', 'Meta+c', 'ControlOrMeta+KeyA', 'ArrowLeft', 'ArrowDown',
    'Shift+Tab', 'Backspace', 'Delete', 'Home', 'End', 'PageUp', 'PageDown', 'F1', 'F12', 'Shift', 'Control', 'Alt', 'Meta', 'ShiftLeft', '']) {
    assert.equal(isPrintableKey(k), false, k);
  }
});

test('a press is decided from the probe, and anything unclear is a refusal', () => {
  const field = (extra) => ({ kind: 'field', label: 'Name', type: 'text', ac: '', attrs: '', ...extra });
  assert.equal(pressDecision('a', { kind: 'none' }).ok, true);
  assert.equal(pressDecision('KeyA', field()).ok, true);
  assert.equal(pressDecision('a', field({ type: 'password' })).ok, false);
  assert.equal(pressDecision('a', field({ label: 'Recovery code' })).ok, false);
  for (const probe of [null, undefined, 'x', 42, {}, { kind: 'blocked' }, { kind: 'weird' }]) {
    assert.equal(pressDecision('a', probe).ok, false, JSON.stringify(probe));
  }
  // a control key never needs the probe
  for (const probe of [null, { kind: 'blocked' }, field({ type: 'password' })]) assert.equal(pressDecision('Enter', probe).ok, true);
});

// probeFocus runs in the page; here it runs against small stand-ins for the DOM.
const el = (props) => ({ tagName: 'INPUT', type: 'text', autocomplete: '', name: '', id: '', placeholder: '', getAttribute: () => null, ...props });
const withDocument = (doc, fn) => {
  globalThis.document = doc;
  try { return fn(); } finally { delete globalThis.document; }
};
const body = { tagName: 'BODY' };

test('probeFocus reports nothing focused, a field, and looks through shadow roots', () => {
  const root = { tagName: 'HTML' };
  assert.deepEqual(withDocument({ activeElement: body, documentElement: root }, probeFocus), { kind: 'none' });
  assert.deepEqual(withDocument({ activeElement: null, documentElement: root }, probeFocus), { kind: 'none' });
  const r = withDocument({ activeElement: el({ type: 'password', id: 'p' }), documentElement: root }, probeFocus);
  assert.equal(r.kind, 'field');
  assert.equal(r.type, 'password');
  const inner = el({ type: 'password' });
  const host = el({ tagName: 'DIV', shadowRoot: { activeElement: inner } });
  assert.equal(withDocument({ activeElement: host, documentElement: root }, probeFocus).type, 'password');
});

test('probeFocus descends into same-origin frames and blocks on other origins', () => {
  const root = { tagName: 'HTML' };
  const inner = el({ type: 'password' });
  const same = { tagName: 'IFRAME', contentDocument: { activeElement: inner } };
  assert.equal(withDocument({ activeElement: same, documentElement: root }, probeFocus).type, 'password');
  const nested = { tagName: 'IFRAME', contentDocument: { activeElement: { tagName: 'IFRAME', contentDocument: { activeElement: inner } } } };
  assert.equal(withDocument({ activeElement: nested, documentElement: root }, probeFocus).type, 'password');
  const emptyFrame = { tagName: 'IFRAME', contentDocument: { activeElement: body } };
  assert.deepEqual(withDocument({ activeElement: emptyFrame, documentElement: root }, probeFocus), { kind: 'none' });
  const cross = { tagName: 'IFRAME', contentDocument: null };
  assert.deepEqual(withDocument({ activeElement: cross, documentElement: root }, probeFocus), { kind: 'blocked' });
  const throwing = { tagName: 'FRAME', get contentDocument() { throw new Error('SecurityError'); } };
  assert.deepEqual(withDocument({ activeElement: throwing, documentElement: root }, probeFocus), { kind: 'blocked' });
});

test('probeFocus stays self-contained: it survives being serialised the way page.evaluate does', () => {
  const rebuilt = new Function(`return (${probeFocus.toString()})`)();
  assert.deepEqual(withDocument({ activeElement: body, documentElement: {} }, rebuilt), { kind: 'none' });
});

// drive.mjs itself: refusals and usage errors happen before it touches a browser.
const drive = path.join(path.dirname(libPath), 'drive.mjs');
const runDrive = (args, input) => {
  const w = fs.mkdtempSync(path.join(os.tmpdir(), 'rbo-drive-'));
  try {
    fs.writeFileSync(path.join(w, 'snippet.js'), input ?? '');
    const r = spawnSync('node', [drive, ...args], { env: { PATH: process.env.PATH, RB_W: w, RB_TIMEOUT: '5000' }, input: input ?? '', encoding: 'utf8' });
    return { code: r.status, err: r.stderr };
  } finally {
    fs.rmSync(w, { recursive: true, force: true });
  }
};

test('drive eval and run refuse cookie and storage access with exit 3', () => {
  for (const code of ['document.cookie', 'localStorage.getItem("k")', 'sessionStorage.length', 'indexedDB.databases()']) {
    const r = runDrive(['eval', code]);
    assert.equal(r.code, 3, `eval ${code}`);
    assert.match(r.err, /REFUSED/);
  }
  const viaStdin = runDrive(['run', '-'], 'return await page.context().cookies();');
  assert.equal(viaStdin.code, 3);
  assert.equal(runDrive(['run', 'snippet.js'], 'return await page.context().storageState();').code, 3);
});

test('drive eval and run with ordinary code are not refused', () => {
  assert.notEqual(runDrive(['eval', 'document.title']).code, 3);
  assert.notEqual(runDrive(['run', '-'], 'return await page.title();').code, 3);
});

test('drive run keeps to the work directory', () => {
  assert.equal(runDrive(['run', '../../etc/hostname']).code, 2);
});

test('drive type, typekeys and fill without a value fail with a usage error, an empty value is allowed through', () => {
  for (const c of ['type', 'typekeys', 'fill']) {
    const r = runDrive([c, 'Name']);
    assert.equal(r.code, 2, c);
    assert.match(r.err, /usage/);
  }
  assert.notEqual(runDrive(['type', 'Name', '']).code, 2);
});

// drive.mjs against a stand-in for playwright-core: what `press` does with the focused field.
const withFakePlaywright = (active, args, extraEnv = {}, input = undefined) => {
  const w = fs.mkdtempSync(path.join(os.tmpdir(), 'rbo-fake-'));
  try {
    fs.mkdirSync(path.join(w, 'node_modules/playwright-core'), { recursive: true });
    fs.writeFileSync(path.join(w, 'node_modules/playwright-core/package.json'), '{"name":"playwright-core","version":"0.0.0","type":"module","main":"index.js"}');
    fs.writeFileSync(path.join(w, 'node_modules/playwright-core/index.js'), `
const page = {
  url: () => 'https://example.com/',
  title: async () => 'Example',
  evaluate: async (fn) => {
    if (String(fn).includes('visibilityState')) return 'visible';
    if (process.env.FAKE_THROW) throw new Error('evaluation failed');
    return JSON.parse(process.env.FAKE_ACTIVE ?? 'null');
  },
  context: () => ctx,
  browser: () => ctx,
  mainFrame: () => ({}),
  title2: async () => 'x',
  setDefaultTimeout() {},
  bringToFront: async () => {},
  waitForTimeout: async () => {},
  keyboard: { press: async (k) => { console.log('FAKEPRESS ' + k); } },
};
const ctx = { pages: () => [page], newPage: async () => page };
export const chromium = { connectOverCDP: async () => ({ contexts: () => [ctx], close: async () => {} }) };
`);
    fs.copyFileSync(drive, path.join(w, 'drive.mjs'));
    fs.copyFileSync(libPath, path.join(w, 'lib.mjs'));
    const r = spawnSync('node', [path.join(w, 'drive.mjs'), ...args], {
      env: { PATH: process.env.PATH, RB_W: w, RB_TIMEOUT: '5000', RB_WAIT: '0', FAKE_ACTIVE: JSON.stringify(active), ...extraEnv }, input, encoding: 'utf8',
    });
    return { code: r.status, out: r.stdout, err: r.stderr };
  } finally {
    fs.rmSync(w, { recursive: true, force: true });
  }
};

const F = (extra) => ({ kind: 'field', label: 'Name', type: 'text', ac: '', attrs: '', ...extra });

test('press refuses a printable key while a secret field has the focus', () => {
  for (const active of [
    F({ label: '', type: 'password' }),
    F({ label: 'Client secret' }),
    F({ label: 'Code', ac: 'one-time-code' }),
    F({ label: '', attrs: 'recovery_code' }),
  ]) {
    for (const key of ['a', 'KeyA', 'Digit1', 'Numpad1', 'Shift+KeyA']) {
      const r = withFakePlaywright(active, ['press', key]);
      assert.equal(r.code, 3, `${key} ${JSON.stringify(active)}`);
      assert.doesNotMatch(r.out, /FAKEPRESS/);
      assert.match(r.err, /REFUSED/);
    }
  }
});

test('press fails closed: a focus inside another origin, an error or no answer refuses a printable key', () => {
  for (const active of [{ kind: 'blocked' }, null, {}, 'oops']) {
    const r = withFakePlaywright(active, ['press', 'KeyA']);
    assert.equal(r.code, 3, JSON.stringify(active));
    assert.doesNotMatch(r.out, /FAKEPRESS/);
  }
  const thrown = withFakePlaywright(F(), ['press', 'a'], { FAKE_THROW: '1' });
  assert.equal(thrown.code, 3);
  assert.doesNotMatch(thrown.out, /FAKEPRESS/);
});

test('press lets control keys through whatever the probe says, and printable keys through ordinary fields', () => {
  const secret = F({ label: 'Password', type: 'password' });
  for (const key of ['Enter', 'Tab', 'Control+a', 'Escape', 'ArrowLeft', 'Shift+Tab']) {
    for (const active of [secret, { kind: 'blocked' }, null]) {
      const r = withFakePlaywright(active, ['press', key], active === null ? { FAKE_THROW: '1' } : {});
      assert.equal(r.code, 0, key);
      assert.match(r.out, new RegExp(`FAKEPRESS ${key.replace('+', '\\+')}`));
    }
  }
  assert.match(withFakePlaywright(F(), ['press', 'a']).out, /FAKEPRESS a/);
  assert.match(withFakePlaywright({ kind: 'none' }, ['press', 'KeyA']).out, /FAKEPRESS KeyA/);
});

test('run gets a page without context() and browser(), the rest works', () => {
  const a = withFakePlaywright({ kind: 'none' }, ['run', '-'], {}, "return await page['con' + 'text']().pages().length;");
  assert.notEqual(a.code, 0);
  assert.match(a.err, /not available in run snippets/);
  const c = withFakePlaywright({ kind: 'none' }, ['run', '-'], {}, "return page['bro' + 'wser']() === null;");
  assert.notEqual(c.code, 0);
  assert.match(c.err, /not available in run snippets/);
  const b = withFakePlaywright({ kind: 'none' }, ['run', '-'], {}, "return page.url() + ' ' + (await page.title());");
  assert.equal(b.code, 0);
  assert.match(b.out, /https:\/\/example\.com\/ Example/);
});
