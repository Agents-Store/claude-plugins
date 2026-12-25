// Drives the route, WebSocket, page and axe handlers of assets/deep-qa-fixture.ts with stub objects.
// argv[2] is a folder holding a copy of the assets and stubs of '@playwright/test' and '@axe-core/playwright';
// stdin is {policy_file: bool, urls: [...], sockets: [...]}; stdout is what the handlers did.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const dir = process.argv[2];
const input = JSON.parse(readFileSync(0, 'utf8'));
const attachments = [];
const testInfo = {
  outputPath: (name) => 'out/' + name,
  attach: async (name, options) => attachments.push({ name, body: options.body, contentType: options.contentType }),
};
globalThis.__deepQaInfo = testInfo;
globalThis.__axeTags = null;

const { test, checkA11y, REQUIRE_POLICY } = await import(pathToFileURL(join(dir, 'deep-qa-fixture.ts')).href);
const fixtures = test.fixtures;

// run a fixture function up to its use() call; teardown() lets it finish
async function setup(fixture, deps) {
  const fn = Array.isArray(fixture) ? fixture[0] : fixture;
  let release;
  const released = new Promise((resolve) => (release = resolve));
  let ready;
  const readyPromise = new Promise((resolve) => (ready = resolve));
  let value;
  const finished = fn(deps, async (v) => { value = v; ready(); await released; }, testInfo);
  await Promise.race([readyPromise, finished.then(() => { throw new Error('the fixture never called use'); })]);
  return { value, teardown: async () => { release(); await finished; } };
}

const out = { REQUIRE_POLICY };
try {
  const state = await setup(fixtures._deepQa, {});
  const options = await setup(fixtures.contextOptions, { contextOptions: { viewport: null } });
  out.contextOptions = options.value;

  const routes = [];
  const sockets = [];
  const listeners = {};
  const apiRequest = () => ({
    tracing: { chunks: 1 }, dispose: async () => 'disposed',
    get: async () => 'real-get', _innerFetch: async () => 'real-fetch',
  });
  const context = {
    request: apiRequest(),
    route: async (pattern, handler) => routes.push({ pattern: String(pattern), handler }),
    routeWebSocket: async (pattern, handler) => sockets.push({ pattern: String(pattern), handler }),
    on: (event, handler) => { listeners['context:' + event] = handler; },
  };
  const ctx = await setup(fixtures.context, { context, _deepQa: state.value });
  const outcome = async (fn) => { try { return { ok: String(await fn()) }; } catch (error) { return { error: String(error.message) }; } };
  out.contextRequest = {
    get: await outcome(() => context.request.get('x')),
    fetch: await outcome(() => context.request._innerFetch({})),
    tracing: context.request.tracing.chunks,
    dispose: await outcome(() => context.request.dispose()),
  };
  out.requestFixture = await outcome(async () => (await setup(fixtures.request, { request: { tag: 'base' }, _deepQa: state.value })).value.tag);
  out.patterns = { route: routes.map((r) => r.pattern), websocket: sockets.map((s) => s.pattern) };

  out.requests = [];
  for (const [url, method] of input.requests) {
    const calls = [];
    const route = {
      request: () => ({ url: () => url, method: () => method }),
      continue: async () => calls.push('continue'),
      abort: async (reason) => calls.push('abort:' + reason),
    };
    await routes[0].handler(route);
    out.requests.push({ url, method, calls });
  }
  out.sockets = [];
  for (const url of input.sockets) {
    const calls = [];
    const ws = { url: () => url, connectToServer: () => calls.push('connect'), close: (o) => calls.push('close:' + o.code + ':' + o.reason) };
    sockets[0].handler(ws);
    out.sockets.push({ url, calls });
  }

  const page = { request: apiRequest(), on: (event, handler) => { listeners[event] = handler; } };
  const pg = await setup(fixtures.page, { page, context, _deepQa: state.value, baseURL: 'https://shop.example.test' });
  const response = (url, status, method = 'GET') => ({ url: () => url, status: () => status, request: () => ({ method: () => method }) });
  const failed = (url, errorText, method = 'GET', navigation = false) => ({ url: () => url, method: () => method, isNavigationRequest: () => navigation, failure: () => ({ errorText }) });
  listeners.pageerror(new Error('boom'));
  listeners.response(response('https://shop.example.test/api/cart?token=x', 503, 'POST'));
  listeners.response(response('https://shop.example.test/ok', 200));
  listeners.response(response('https://evil.example.com/x', 500));
  listeners.response(response('https://cdn.example.test/lib.js', 502));
  listeners.requestfailed(failed('https://evil.example.com/x', 'net::ERR_BLOCKED_BY_CLIENT'));
  listeners.requestfailed(failed('https://redirect.example.net/y', 'net::ERR_NAME_NOT_RESOLVED'));
  out.hookedContextPages = typeof listeners['context:page'];
  out.pageRequest = { get: await outcome(() => page.request.get('x')), tracing: page.request.tracing.chunks };
  const popup = { request: apiRequest(), on: () => {} };
  listeners['context:page'](popup);
  out.popupRequest = await outcome(() => popup.request.get('x'));

  await pg.teardown();
  await ctx.teardown();
  await options.teardown();
  await state.teardown();
} catch (error) {
  out.error = String(error && error.message);
}

if (input.axe) {
  out.axe = [];
  for (const mode of input.axe) {
    globalThis.__axe = async () => {
      if (mode === 'throws') throw new Error('axe is broken');
      if (mode === 'no-passes') return { violations: [] };
      if (mode === 'empty') return { passes: [], violations: [] };
      return { passes: [{ id: 'document-title' }], violations: [{ id: 'color-contrast', impact: 'serious', help: 'Contrast', helpUrl: 'https://axe.example.test/c',
        nodes: [{ html: '<b>SECRET-HTML</b>', target: ['#a'], failureSummary: 'Fix it' }] }] };
    };
    const before = attachments.length;
    try {
      const violations = await checkA11y({ url: () => 'https://shop.example.test/admin/users?x=1#top' });
      out.axe.push({ mode, violations: violations.length, attached: attachments.slice(before).map((a) => a.name) });
    } catch (error) {
      out.axe.push({ mode, error: String(error.message) });
    }
  }
  out.axeTags = globalThis.__axeTags;
}
out.attachments = attachments;
process.stdout.write(JSON.stringify(out));
