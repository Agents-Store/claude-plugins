# Flows and specs

A flow is one user journey in the run's `flows.json`; a spec is its Playwright code in
`.deep-qa/runs/<run>/web/project/specs/<flow>.spec.ts`. One flow, one role, one spec.

## Choosing and ordering flows

Plan in this order, because a bug here costs the most: `auth` (sign-up, log-in, reset, log-out, a second factor),
`payment`, `data` (create, edit, delete, import, export, file upload), `admin`, then everything else, then the
read-only pages. A flow without a risk goes last. `flows.py list --run "$RUN" --status planned --json` lists them
highest risk first. The flow's `class` is the lowest guard class its steps need (`observe` when it only reads, else
`mutate`). Add it with steps that name nodes of the app model:

Write this object to `.deep-qa/runs/<run>/explore/checkout.flow.json` with the Write tool (never as an argument: its text comes
from the page), then add it by file:

```json
{"id": "checkout", "surface": "web", "role": "buyer", "risk": ["payment"], "class": "mutate", "title": "Buyer pays an order", "steps": [{"node": "web:/checkout", "action": "pay", "data": null}]}
```

```bash
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/flows.py" --root "$ROOT" add --run "$RUN" --file "$FLOW_FILE"
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/flows.py" --root "$ROOT" list --run "$RUN" --status planned --json
```

Set the spec with `--spec specs/<flow>.spec.ts`: the path is relative to `web/project/`, and when the flow names no
spec `pw_project.py test` uses `specs/<flow>.spec.ts`. A spec path that does not start with `specs/` is refused.

## What a spec may not contain

`pw_project.py test` reads the spec and every helper it imports, and refuses (exit 2, naming the token) a spec that reaches around the browser policy. The rules, so that a spec is written right the first time:

- **Imports are the deep-qa fixture only.** `import { test, expect } from '../deep-qa-fixture'` (the fixture sits in the project's top folder), a relative path that stays inside `specs/`, and a Node builtin that cannot open a connection or start a process
  (`node:crypto`, `node:path`). A package import (`@faker-js/faker`, `playwright`, `@playwright/test`) is refused, and so are the networking builtins (`http`, `https`, `net`, `child_process`, ...).
- **No `request` fixture** (and no `.request` property, no destructured `request`, `browser` or `playwright`): a spec drives the app through the `page`, never by an API call of its own. To make an object through the API, use `api_cmd.py hurl`.
- **No `newContext`, `launch`, `launchPersistentContext` or `connectOverCDP`**: the run's one browser context carries the guard's routes. Another role is another flow.
- **No Node-side network or code escape:** `fetch(`, `XMLHttpRequest` and `new WebSocket(` are allowed only inside the first argument of `page.evaluate` (which runs in the page); `process` is allowed only as `process.env`; `eval`, `Function`, `module`, `createRequire`,
  `getBuiltinModule`, `binding` and `import.meta` are refused. A name that is built at run time is not seen by the scan, and the fixture and the browser's own rules deny it again when it runs.

## Roles and credentials

The scope's `roles` name test accounts by `${VAR}` references, and a spec holds only the variable name:

```ts
const email = process.env.QA_BUYER_EMAIL!;
const password = process.env.QA_BUYER_PASSWORD!;
```

`pw_project.py test` passes the environment of the call to the spec, so the variables must be set where the agent runs.
A spec never prints, attaches or asserts on a credential, and never calls `context.storageState()` or writes a state file:
it logs in with the form every time, in a helper under `specs/` if several flows need it. Another role is another flow
(and another context): never reuse one role's session for another.

## One-time codes

A spec cannot start a process or send a request from Node, so it cannot call `totp.py` or `sandbox.py mail`.

- **TOTP**: compute the code inside the spec with `node:crypto` from the secret variable (a helper such as the one below,
  which gives the same code as `totp.py code --secret-env NAME`; compare them once for the account in question). During
  exploration, type the code that `python3 ".../totp.py" code --secret-env NAME` prints.
- **Mail codes and links**: `sandbox.py mail --run "$RUN" --to ADDRESS` reads the newest message of the sandbox's
  Mailpit, which helps while exploring; a spec cannot do it. Prefer a seeded, verified test account
  (`sandbox.py seed`) so that the flow needs no mail, and leave the sign-up-by-mail flow explored and written down in
  its `result`, not scripted.

```ts
import { createHmac } from 'node:crypto';

// RFC 6238, SHA-1, 6 digits, 30 s
export function totp(secretVar: string, at: number = Date.now()): string {
  const secret = process.env[secretVar];
  if (!secret) throw new Error(secretVar + ' is not set');
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  let bits = '';
  for (const c of secret.replace(/[\s=-]/g, '').toUpperCase()) bits += alphabet.indexOf(c).toString(2).padStart(5, '0');
  const key = Buffer.from(bits.match(/.{8}/g)!.map((b) => parseInt(b, 2)));
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(at / 30000)));
  const mac = createHmac('sha1', key).update(counter).digest();
  const offset = mac[mac.length - 1] & 15;
  return String((mac.readUInt32BE(offset) & 0x7fffffff) % 1000000).padStart(6, '0');
}
```

## What a spec may and may not do

The fixture `../deep-qa-fixture` wraps Playwright: it routes every request through the browser policy, closes WebSockets
outside the scope, blocks service workers, and records page errors, 5xx responses and failed requests. So:

- Import `test`, `expect` and `checkA11y` only from `../deep-qa-fixture`, and use only the fixture's `page` and `context`.
  Taking `request`, `browser` or `playwright` from the test arguments, `page.request`, `context.request`,
  `newContext(`, `launch(`, `connectOverCDP(`, a package import (`@playwright/test` included), a network or process
  builtin (`http`, `https`, `net`, `tls`, `dns`, `child_process`, `worker_threads`, ...), a dynamic `require(` or
  `import(`, or Node's `fetch`, `XMLHttpRequest` or `new WebSocket(` outside a `page.evaluate`-style argument is refused
  by `pw_project.py test` (exit 2, naming the file and the token) before anything runs, and the fixture also denies API
  requests at run time. The scan reads code with comments and strings skipped; it is not a parser, so a name built at
  run time is not seen, and the fixture and the resolver rule are the other layers. It covers the spec and every
  helper under `specs/`.
- Specs never save `storageState`.
- A control inside a closed `<details>` (or a collapsed accordion) is hidden, so an action on it waits for visibility until the test timeout and the spec looks hung: click its `<summary>` by its text, assert it is open, then act.
- Use user-facing locators first: `getByRole`, `getByLabel`, `getByText`, `getByTestId`. Never a fixed sleep as a fix.
- Write each locator inline at the action (`await page.getByRole('button', { name: 'Pay' }).click()`, codegen style), not in a
  variable, a page-object field or a helper argument: `heal_check.py` lets a heal change only a locator that an action is
  called on directly, so a locator kept elsewhere cannot be healed (the heal is refused and becomes a candidate). Do not
  rename `expect` (`import { expect as e }`, destructuring, `expect.configure`): such a spec is refused whole.
- End with an `expect` that states the outcome the user cares about (the order is paid, the row is gone). Run
  `checkA11y(page)` on the key pages; it attaches `deep-qa-axe` and throws `axe canary failed` when the scan did not run.
- Keep a flow independent: it creates its own data and does not rely on another flow's leftovers.

```ts
import { test, expect, checkA11y } from '../deep-qa-fixture';

test('buyer pays an order', async ({ page }) => {
  await page.goto('/login');
  await page.getByLabel('Email').fill(process.env.QA_BUYER_EMAIL!);
  await page.getByLabel('Password').fill(process.env.QA_BUYER_PASSWORD!);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.goto('/checkout');
  await checkA11y(page);
  await page.getByRole('button', { name: 'Pay' }).click();
  await expect(page.getByTestId('order-status')).toHaveText('Paid');
});
```

## Running

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/pw_project.py" --root "$ROOT" test --run "$RUN" --flow checkout --attempts 3
```

`test` refuses (exit 2) a spec that breaks the rules above, then runs the spec up to `--attempts` times (at most 10)
through `qa_guard.py run` at the flow's class, with `DEEP_QA_POLICY`, `DEEP_QA_BASE_URL` and the JSON report path in the
environment. Reports are `project/results/<flow>-<n>.json` and logs `<flow>-<n>.log`; screenshots of failures
are in `project/test-results/`. The exit code is the verdict when the attempts ran: 0 when every attempt passed, 1 when at least one
failed (the `verdict:` line on stderr names them; stdout is the same JSON in both cases); 3, 4 and 125 come from the guard
and stop the loop (3: it asks for an approval, 4: denied, 125: it did not start); 4 is also a missing tool, a base URL
outside the scope or a failed `sandbox.py reset`; 5 is bad state. The attempts of a flow above `observe` share the sandbox's
state, and `test` warns "attempts share state": the reproduction count means less, and nothing resets the sandbox by itself.
`--attempts N --reset-between` runs `sandbox.py reset` before every attempt after the first of the call so each starts from the same state;
the reset removes every tool container of the run (the orchestrator owns them), so it needs a run in which no scanner is
running (while a heavy scanner holds `scanner.lock` it refuses with exit 4, names the holder and changes nothing; otherwise it holds the lock itself from before the first reset to the last attempt, released on every exit path, so a scanner cannot start meanwhile), and it needs a sandbox (without one it says so and the attempts share state). Afterwards `flows.py set --status passed|failed --result "..."` records the outcome.

**Attempt numbers and replays.** The attempts are numbered after the newest result of the flow: a second `test --attempts 1` of the same flow writes `results/<flow>-<n+1>.json`, its `.log` and `test-results/<flow>-<n+1>/`, and never overwrites the first, so the reproductions of a flow that changes state can be merged. Read them all with `pw_results.py candidates --report "$PROJECT"/results/"$FLOW"-*.json` (after a heal, pass only the newest reports). `--first-attempt N` (1 to 99) names the first number instead; a number that already has a result is refused with exit 2. `pw_results.py console --run "$RUN" --flow "$FLOW"` prints the log of the newest attempt, masked and bounded.

**Timeouts.** Playwright gives a test 30 seconds. `pw_project.py test --timeout SECONDS` (1 to 1800) raises it for the run, and `test.setTimeout(ms)` inside the spec raises it for one test; without either, nothing is passed and the 30 s stay. The project's config also gives every action (a click, a fill) its own limit of 10 seconds, so a click on an element that is not there fails after 10 s, not after the whole test: set `DEEP_QA_ACTION_TIMEOUT_MS` (a positive integer, in milliseconds) in the environment of the call to change it; anything else is ignored. A control inside a collapsed `<details>` or a closed menu is hidden, and a click on a hidden element waits until the timeout: open the container first (`await page.getByText('More options').click()`), then act on the control. What the message means: `Timeout 10000ms exceeded ... waiting for locator(...)` is a locator that matched nothing visible and actionable: `pw_results.py` files it as a heal item (reason `locator-timeout`, see [healing](healing.md)), not as a bug; `Test timeout of 30000ms exceeded` without a locator is `other` (the test as a whole was too slow: raise `--timeout` only after you know why).
