import { test, expect } from '../deep-qa-fixture';

test('an API request from the spec is denied by the fixture', async ({ page }) => {
  await page.goto('/');
  let outcome = 'sent';
  try {
    await page.request.get('/rest/admin/application-version');
  } catch (error) {
    outcome = String((error as Error).message);
  }
  expect(outcome).toContain('API requests');
});
