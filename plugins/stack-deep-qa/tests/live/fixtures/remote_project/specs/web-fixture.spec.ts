import { test, expect } from '../deep-qa-fixture';

test('the fixture shop opens and says what it sells', async ({ page }) => {
  await page.goto('/');
  await expect(page).toHaveTitle(/Acme Fixture Shop/);
  await expect(page.locator('h1')).toHaveText('Acme Fixture Shop');
});
