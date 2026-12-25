import { test, expect } from '../deep-qa-fixture';

test('a host outside the scope is blocked, and so is the hop of a redirect to it', async ({ page }) => {
  const base = new URL(process.env.DEEP_QA_BASE_URL ?? '');
  const redirect = process.env.DQ_LIVE_REDIRECT_URL ?? '';
  const outside = 'http://localhost:' + base.port + '/';
  // a request that the route handler of the fixture sees
  const direct = await page.goto(outside).then(
    () => 'loaded',
    (error: Error) => String(error.message),
  );
  expect(direct).toContain('ERR_BLOCKED_BY_CLIENT');
  // the hop of a redirect that the allowed host answers with: only Chromium's host-resolver rule sees it
  const hop = await page.goto(redirect + '/go?to=' + encodeURIComponent(outside)).then(
    () => 'loaded',
    (error: Error) => String(error.message),
  );
  expect(hop).toContain('ERR_NAME_NOT_RESOLVED');
});
