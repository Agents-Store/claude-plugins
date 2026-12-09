// Tests of the pure helpers of the driver (scripts/lib.mjs): the secret-field refusal, the address filter,
// the output caps. No browser needed. Run: node --test tests/plugins/remote-browser-ops/
import test from 'node:test';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const here = path.dirname(new URL(import.meta.url).pathname);
const libPath = process.env.RBO_LIB ?? path.join(here, '../../../plugins/remote-browser-ops/scripts/lib.mjs');
const { looksSecret, SAFE_URL, cap, compactAria } = await import(pathToFileURL(libPath).href);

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
