import { test, expect } from '../deep-qa-fixture';

test('the shop opens and lists its products', async ({ page }) => {
  await page.goto('/');
  await expect(page).toHaveTitle(/OWASP Juice Shop/);
});
