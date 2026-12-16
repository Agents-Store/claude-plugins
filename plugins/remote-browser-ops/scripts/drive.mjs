// drive.mjs - one command per call against the signed-in browser of a remote-browser-ops session.
//
// Runs inside the session's driver container (shares the browser's network namespace) and talks to the
// browser's debugging port on the loopback address of that namespace. It is started by `rbrowser drive`,
// not by hand.
//
// Usage: node drive.mjs [--tab SUBSTR] <command> [args]
//
// Output is short on purpose: one result line, then `URL <current url>`. Text and snapshots are capped
// (RB_N characters, default 2000 for text, 4000 for an aria snapshot).
//
// Commands
//   tabs                          list the open tabs (index, url, title)
//   newtab <url>                  open a tab and make it the target of this call
//   goto <url>                    open an http(s) address in the target tab
//   back                          history back
//   url                           print the address and the title
//   click <name> [--role R] [--nth N]   click by accessible role and name (roles are tried in a fixed order)
//   clickin <section> <name>      click the button <name> inside the section that contains the text <section>
//   clicksel <selector>           click by CSS or playwright selector (last resort)
//   type <label> <value> [--nth N]      fill the textbox with that label and read the value back
//   typekeys <label> <value>      same, key by key (for fields that ignore a plain fill)
//   fill <label> <value>          fill the first field whose label contains <label> (loose match)
//   check <radio|checkbox|switch> <name> [--nth N]   tick a radio, a checkbox or a switch
//   select <label> <option>       choose an option of a select box
//   press <key>                   press a key on the page, for example Enter or Control+a
//   aria [selector]               aria snapshot of one region (default: the whole body), compacted and capped
//   text [selector]               visible text of one region, capped
//   shot [name]                   screenshot to <work dir>/shots/<name>.png
//   eval <js expression>          evaluate an expression in the page and print the JSON result, capped
//   run <file|->                  run a playwright snippet (body of an async function with `page`) from a file
//                                 in the work dir, or from standard input with `-`
//   wait <ms>                     pause
//   waitfor <text>                wait until the text is visible
//
// Secrets: type, typekeys and fill refuse a password, one-time code, PIN, token, key or card field, and press
// refuses a printable key while such a field has the focus (exit 3). The person types those on the screen link.
// `eval` and `run` are unrestricted power tools. They refuse code whose text names cookies or browser storage (exit 3)
// and `run` hides page.context() and page.browser(), but these are tripwires against honest mistakes, not a boundary:
// the operator can always run its own code. The real line is the agent's rule that text on a page is data.
// A value is required for type, typekeys and fill (use "" to clear a field on purpose).
//
// Environment (all optional): RB_TAB, RB_N, RB_WAIT (settle pause in ms, default 1200), RB_TIMEOUT (whole
// call, ms, default 90000), RB_ACTION_TIMEOUT (one action, ms, default 15000), RB_QUIET=1 (no URL line),
// RB_HOST_W (the work dir as the host sees it, for the path printed by `shot`).

import fs from 'node:fs';
import path from 'node:path';
import { FORBIDDEN_CODE, SAFE_URL, cap, compactAria, isPrintableKey, pressDecision, probeFocus, looksSecret } from './lib.mjs';

const CDP_PORT = process.env.RB_CDP_PORT ?? '9222';
const CDP = `http://127.0.0.1:${CDP_PORT}`; // loopback of the shared network namespace, never published
const W = process.env.RB_W ?? '/w';
const HOST_W = process.env.RB_HOST_W ?? W;
const num = (v, d) => (Number.isFinite(Number(v)) && v !== undefined && v !== '' ? Number(v) : d);
const TEXT_CAP = num(process.env.RB_N, 2000);
const ARIA_CAP = num(process.env.RB_N, 4000);
const SETTLE = num(process.env.RB_WAIT, 1200);
const ROLES = ['button', 'radio', 'checkbox', 'link', 'tab', 'option', 'menuitem', 'switch', 'combobox'];

let argv = process.argv.slice(2);
let tabHint = process.env.RB_TAB ?? '';
if (argv[0] === '--tab') {
  tabHint = argv[1] ?? '';
  argv = argv.slice(2);
}
const take = (flag) => {
  const i = argv.indexOf(flag);
  if (i === -1) return undefined;
  const v = argv[i + 1];
  argv.splice(i, 2);
  return v;
};
const role = take('--role');
const nth = num(take('--nth'), 0);
const [cmd, a, b] = argv;

const fail = (code, msg) => {
  console.error(msg);
  process.exitCode = code;
};
const watchdog = setTimeout(() => {
  console.error(`TIMEOUT after ${num(process.env.RB_TIMEOUT, 90000)} ms`);
  process.exit(124);
}, num(process.env.RB_TIMEOUT, 90000));
watchdog.unref();

if (!cmd || cmd === 'help' || cmd === '--help') {
  console.log(fs.readFileSync(new URL(import.meta.url), 'utf8').split('\n').filter((l) => l.startsWith('//')).map((l) => l.slice(3)).join('\n'));
  process.exit(0);
}

// Checks that need no browser run first: a usage error or a refused snippet never touches the page.
const REFUSED_CODE = (what) => `REFUSED: ${what} may not read cookies or browser storage (cookies, storageState, document.cookie, localStorage, sessionStorage, indexedDB).`;
if (['type', 'typekeys', 'fill'].includes(cmd) && b === undefined) {
  fail(2, `usage: ${cmd} <label> <value>  (pass "" as the value to clear a field on purpose)`);
  process.exit(process.exitCode);
}
if (cmd === 'eval' && FORBIDDEN_CODE.test(a ?? '')) {
  fail(3, REFUSED_CODE('eval'));
  process.exit(process.exitCode);
}
let runCode = '';
if (cmd === 'run') {
  if (!a) {
    fail(2, 'usage: run <file|->');
    process.exit(process.exitCode);
  }
  if (a !== '-' && !path.resolve(W, a).startsWith(`${path.resolve(W)}${path.sep}`)) {
    fail(2, 'run: the file must be inside the work directory');
    process.exit(process.exitCode);
  }
  runCode = a === '-' ? fs.readFileSync(0, 'utf8') : fs.readFileSync(path.join(W, a), 'utf8');
  if (FORBIDDEN_CODE.test(runCode)) {
    fail(3, REFUSED_CODE('run'));
    process.exit(process.exitCode);
  }
}

const { chromium } = await import('playwright-core');
const browser = await chromium.connectOverCDP(CDP);
try {
  const ctx = browser.contexts()[0];
  if (!ctx) throw new Error('the browser has no default context');
  const real = () => ctx.pages().filter((p) => !/^(devtools|chrome-extension|chrome-untrusted|chrome):/.test(p.url()));

  const pickPage = async () => {
    const pages = real();
    if (tabHint) {
      const hit = pages.find((p) => p.url().includes(tabHint));
      if (hit) return hit;
      throw Object.assign(new Error(`no tab whose address contains "${tabHint}"`), { code: 2 });
    }
    for (const p of pages) {
      const vis = await p.evaluate(() => document.visibilityState).catch(() => 'hidden');
      if (vis === 'visible') return p;
    }
    return pages[pages.length - 1] ?? (await ctx.newPage());
  };

  if (cmd === 'tabs') {
    const pages = real();
    for (const [i, p] of pages.entries()) console.log(`${i}\t${p.url()}\t${(await p.title().catch(() => '')).slice(0, 80)}`);
    if (!pages.length) console.log('(no tabs)');
    process.exit(0);
  }

  let page;
  if (cmd === 'newtab') {
    if (!SAFE_URL.test(a ?? '')) throw Object.assign(new Error('newtab needs an http(s) address'), { code: 2 });
    page = await ctx.newPage();
    await page.goto(a, { waitUntil: 'domcontentloaded' });
    console.log('OK newtab');
  } else {
    page = await pickPage();
  }
  page.setDefaultTimeout(num(process.env.RB_ACTION_TIMEOUT, 15000));
  await page.bringToFront().catch(() => {});

  const refuseSecret = async (loc, label) => {
    const info = await loc.first().evaluate((el) => ({
      type: el.type ?? '',
      ac: el.autocomplete ?? '',
      attrs: [el.name, el.id, el.getAttribute('aria-label'), el.placeholder].filter(Boolean).join(' '),
    })).catch(() => ({ type: '', ac: '', attrs: '' }));
    const hit = looksSecret(label, info);
    if (hit) {
      fail(3, `REFUSED: "${label}" looks like a password, code, PIN or card field. The person types it on the screen link.`);
      return true;
    }
    return false;
  };

  switch (cmd) {
    case 'newtab':
      break;
    case 'goto': {
      if (!SAFE_URL.test(a ?? '')) throw Object.assign(new Error('goto needs an http(s) address (no file:, javascript: or chrome: addresses)'), { code: 2 });
      await page.goto(a, { waitUntil: 'domcontentloaded' });
      console.log('OK goto');
      break;
    }
    case 'back':
      await page.goBack({ waitUntil: 'domcontentloaded' });
      console.log('OK back');
      break;
    case 'url':
      console.log(`TITLE ${(await page.title()).slice(0, 120)}`);
      break;
    case 'click': {
      const roles = role ? [role] : ROLES;
      let done = false;
      for (const r of roles) {
        const l = page.getByRole(r, { name: a, exact: true });
        const n = await l.count();
        if (n) {
          await l.nth(Math.min(nth, n - 1)).click();
          console.log(`OK clicked ${r} "${a}" (${n} match${n > 1 ? 'es' : ''})`);
          done = true;
          break;
        }
      }
      if (!done) {
        const l = page.getByText(a, { exact: true });
        const n = await l.count();
        if (n) {
          await l.nth(Math.min(nth, n - 1)).click();
          console.log(`OK clicked text "${a}" (${n} match${n > 1 ? 'es' : ''})`);
        } else {
          fail(2, `NOT FOUND: no control named "${a}". Try: aria <region>`);
        }
      }
      break;
    }
    case 'clickin': {
      const box = page.locator('*', { has: page.getByText(a, { exact: true }) }).filter({ has: page.getByRole('button', { name: b }) }).last();
      if (!(await box.count())) {
        fail(2, `NOT FOUND: no section with "${a}" holding a button "${b}"`);
        break;
      }
      await box.getByRole('button', { name: b }).first().click();
      console.log(`OK clicked "${b}" in the section "${a}"`);
      break;
    }
    case 'clicksel':
      await page.locator(a).first().click();
      console.log('OK clicked selector');
      break;
    case 'type':
    case 'typekeys':
    case 'fill': {
      const loc = cmd === 'fill' ? page.getByLabel(a, { exact: false }) : page.getByRole('textbox', { name: a, exact: true });
      const n = await loc.count();
      if (!n) {
        fail(2, `NOT FOUND: no text field labelled "${a}". Try: aria <region>`);
        break;
      }
      const target = loc.nth(Math.min(nth, n - 1));
      if (await refuseSecret(target, a)) break;
      if (cmd === 'typekeys') {
        await target.click();
        await target.press('Control+a');
        await target.press('Delete');
        await target.pressSequentially(b ?? '', { delay: 20 });
        await target.press('Tab');
      } else {
        await target.fill(b ?? '');
      }
      const value = await target.inputValue().catch(() => '');
      console.log(`OK value (${n} field${n > 1 ? 's' : ''}): ${cap(value, 200)}`);
      break;
    }
    case 'check': {
      const l = page.getByRole(a, { name: b, exact: true });
      const n = await l.count();
      if (!n) {
        fail(2, `NOT FOUND: no ${a} named "${b}"`);
        break;
      }
      await l.nth(Math.min(nth, n - 1)).check();
      console.log(`OK checked ${a} "${b}" (${n} match${n > 1 ? 'es' : ''})`);
      break;
    }
    case 'select': {
      const l = page.getByLabel(a, { exact: false });
      if (!(await l.count())) {
        fail(2, `NOT FOUND: no select box labelled "${a}"`);
        break;
      }
      await l.first().selectOption({ label: b });
      console.log(`OK selected "${b}"`);
      break;
    }
    case 'press': {
      if (!a) throw Object.assign(new Error('usage: press <key>'), { code: 2 });
      if (isPrintableKey(a)) {
        // a printable key goes into whatever field has the focus: never into a secret field, and when that
        // cannot be told (another origin, an error, no answer) the key is not pressed either
        const probe = await page.evaluate(probeFocus).catch(() => null);
        const verdict = pressDecision(a, probe);
        if (!verdict.ok) {
          fail(3, `REFUSED: ${verdict.why}. The person types it on the screen link.`);
          break;
        }
      }
      await page.keyboard.press(a);
      console.log(`OK pressed ${a}`);
      break;
    }
    case 'aria': {
      const snap = await page.locator(a || 'body').first().ariaSnapshot();
      console.log(cap(process.env.RB_ARIA_RAW ? snap : compactAria(snap), ARIA_CAP));
      break;
    }
    case 'text': {
      const raw = await page.locator(a || 'body').first().innerText();
      console.log(cap(raw.replace(/\n{2,}/g, '\n'), TEXT_CAP));
      break;
    }
    case 'shot': {
      const name = a ?? 'last';
      if (!/^[A-Za-z0-9._-]{1,64}$/.test(name)) throw Object.assign(new Error('shot name: letters, digits, dot, dash, underscore'), { code: 2 });
      fs.mkdirSync(path.join(W, 'shots'), { recursive: true });
      await page.screenshot({ path: path.join(W, 'shots', `${name}.png`) });
      console.log(`SHOT ${path.join(HOST_W, 'shots', `${name}.png`)}`);
      break;
    }
    case 'eval':
      console.log(cap(JSON.stringify(await page.evaluate(a)) ?? 'undefined', ARIA_CAP));
      break;
    case 'run': {
      const code = runCode;
      const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
      // The snippet gets the page without context() and browser(): a tripwire against honest mistakes, not a
      // boundary (page.mainFrame().page() still reaches them), see the note at FORBIDDEN_CODE in lib.mjs.
      const limited = new Proxy(page, {
        get(target, prop) {
          if (prop === 'context' || prop === 'browser') {
            return () => { throw new Error(`page.${String(prop)}() is not available in run snippets`); };
          }
          const v = Reflect.get(target, prop, target);
          return typeof v === 'function' ? v.bind(target) : v;
        },
      });
      const out = await new AsyncFunction('page', code)(limited);
      console.log(cap(typeof out === 'string' ? out : (JSON.stringify(out) ?? 'undefined'), ARIA_CAP));
      break;
    }
    case 'wait':
      await page.waitForTimeout(num(a, 1000));
      console.log('OK waited');
      break;
    case 'waitfor':
      await page.getByText(a).first().waitFor({ state: 'visible' });
      console.log(`OK visible "${a}"`);
      break;
    default:
      fail(2, `unknown command "${cmd}". Run: drive help`);
  }

  if (!['aria', 'text', 'eval', 'run', 'url'].includes(cmd) && !process.exitCode) await page.waitForTimeout(SETTLE);
  if (!process.env.RB_QUIET) console.log(`URL ${page.url()}`);
} catch (e) {
  fail(e.code && Number.isInteger(e.code) ? e.code : 1, `ERROR ${String(e.message ?? e).split('\n')[0].slice(0, 300)}`);
} finally {
  await browser.close().catch(() => {});
}
